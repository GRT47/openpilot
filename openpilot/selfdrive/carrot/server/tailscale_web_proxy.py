#!/usr/bin/env python3
"""Private Tailscale-only + auth-gated Funnel HTTP/WebSocket proxies for Carrot Web (:7000).

1. Tailscale-only proxy: binds strictly to tailscale0 IPv4 (100.64.0.0/10):7000.
2. Funnel proxy: binds strictly to 127.0.0.1:7002 (exposed via `tailscale funnel --https=8443`),
   requiring either `Authorization: Bearer <agent_api_token>` or an HMAC-signed `HttpOnly; Secure`
   session cookie (`grt_cw_session`) minted via `POST /__grt_auth`.
"""

from __future__ import annotations

try:
  import fcntl
except ImportError:  # pragma: no cover - Windows unit tests
  fcntl = None  # type: ignore[assignment]
import hashlib
import hmac
import ipaddress
import os
import re
import select
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
import urllib.parse

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
if _THIS_DIR not in sys.path:
  sys.path.insert(0, _THIS_DIR)
import agent_gateway

_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_SAFE_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")
_STRIP_FORWARD_HEADERS = frozenset({
  "tailscale-funnel-request",
  "x-forwarded-for",
  "x-forwarded-host",
  "x-forwarded-proto",
  "forwarded",
  "x-real-ip",
})
_MAX_HEADER_BYTES = 64 * 1024
_MAX_REQ_BODY = 32 * 1024 * 1024
_WS_IDLE_TIMEOUT_S = 300.0
_UPSTREAM_TIMEOUT_S = 30.0
_POLL_INTERVAL_S = 5.0
_SESSION_COOKIE_NAME = "grt_cw_session"
_SESSION_TTL_S = 30 * 24 * 3600
_KEY_FILE_PATH = os.environ.get(
  "CARROT_API_TOKEN_PATH",
  os.path.join(os.environ.get("CARROT_DATA_DIR", "/data/carrot"), "state", "agent_api_token"),
)
_MIN_KEY_LEN = 24
_KEY_CACHE_LOCK = threading.Lock()
_KEY_CACHE: dict[str, object] = {"mtime": None, "size": None, "val": ""}


def _load_device_key() -> str:
  with _KEY_CACHE_LOCK:
    try:
      st = os.stat(_KEY_FILE_PATH)
    except OSError:
      _KEY_CACHE.update({"mtime": None, "size": None, "val": ""})
      return ""
    if _KEY_CACHE["mtime"] == st.st_mtime_ns and _KEY_CACHE["size"] == st.st_size:
      return str(_KEY_CACHE["val"])
    try:
      with open(_KEY_FILE_PATH, "r", encoding="utf-8") as f:
        val = f.read().strip()
    except OSError:
      return ""
    if len(val) < _MIN_KEY_LEN:
      val = ""
    _KEY_CACHE.update({"mtime": st.st_mtime_ns, "size": st.st_size, "val": val})
    return val


def _sign_session(key_val: str, exp_ts: int) -> str:
  msg = f"{_SESSION_COOKIE_NAME}:{exp_ts}".encode("utf-8")
  sig = hmac.new(key_val.encode("utf-8"), msg, hashlib.sha256).hexdigest()
  return f"{exp_ts}.{sig}"


def mint_session_cookie(key_val: str, now: float | None = None, ttl_s: int = _SESSION_TTL_S) -> str:
  ts_now = int(time.time() if now is None else now)
  exp_ts = ts_now + max(60, int(ttl_s))
  signed = _sign_session(key_val, exp_ts)
  return f"{_SESSION_COOKIE_NAME}={signed}; Path=/; Max-Age={int(ttl_s)}; HttpOnly; Secure; SameSite=Lax"


def _extract_cookie(cookie_hdr: str, target_name: str) -> str:
  if not cookie_hdr:
    return ""
  for chunk in cookie_hdr.split(";"):
    part = chunk.strip()
    if "=" not in part:
      continue
    k, v = part.split("=", 1)
    if k.strip() == target_name:
      return v.strip()
  return ""


def verify_auth(headers: list[tuple[str, str]], key_val: str, now: float | None = None) -> tuple[bool, bool]:
  """Return (authorized, bearer_matched) checking Bearer header or signed session cookie."""
  if not key_val:
    return False, False
  auth_hdr = _get_header(headers, "authorization").strip()
  if auth_hdr:
    parts = auth_hdr.split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
      provided = parts[1].strip()
      if provided and hmac.compare_digest(provided.encode("utf-8"), key_val.encode("utf-8")):
        return True, True
  cookie_val = _extract_cookie(_get_header(headers, "cookie"), _SESSION_COOKIE_NAME)
  if cookie_val and "." in cookie_val:
    exp_s, sig = cookie_val.split(".", 1)
    if exp_s.isdigit() and sig:
      ts_now = int(time.time() if now is None else now)
      exp_ts = int(exp_s)
      if exp_ts > ts_now:
        expected = _sign_session(key_val, exp_ts)
        if hmac.compare_digest(cookie_val.encode("utf-8"), expected.encode("utf-8")):
          return True, False
  return False, False


def _is_tailscale_ipv4(ip_str: str) -> bool:
  try:
    addr = ipaddress.ip_address(ip_str.strip())
  except ValueError:
    return False
  return isinstance(addr, ipaddress.IPv4Address) and addr in _TAILSCALE_CGNAT


def detect_tailscale_ipv4(interface: str = "tailscale0") -> str | None:
  """Return the IPv4 address assigned to tailscale0 (within 100.64.0.0/10), or None."""
  if sys.platform.startswith("linux") and fcntl is not None:
    try:
      s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
      try:
        ifreq = struct.pack("256s", interface[:15].encode("ascii"))
        res = fcntl.ioctl(s.fileno(), 0x8915, ifreq)  # SIOCGIFADDR
        ip_str = socket.inet_ntoa(res[20:24])
        if _is_tailscale_ipv4(ip_str):
          return ip_str
      finally:
        s.close()
    except OSError:
      pass

  try:
    proc = subprocess.run(
      ["ip", "-4", "-o", "addr", "show", "dev", interface],
      stdin=subprocess.DEVNULL,
      capture_output=True,
      text=True,
      timeout=3,
      check=False,
    )
    if proc.returncode == 0:
      for line in proc.stdout.splitlines():
        parts = line.split()
        if "inet" in parts:
          idx = parts.index("inet")
          if idx + 1 < len(parts):
            ip_str = parts[idx + 1].split("/", 1)[0]
            if _is_tailscale_ipv4(ip_str):
              return ip_str
  except (OSError, subprocess.SubprocessError):
    pass
  return None


def resolve_upstream_target(
  port: int = 7000,
  self_port: int = 7001,
  exclude_ips: set[str] | None = None,
  proc_tcp: str = "/proc/net/tcp",
  proc_tcp6: str = "/proc/net/tcp6",
) -> tuple[str, int] | None:
  """Find local carrot-web listener, strictly excluding Tailscale proxy addresses."""
  excluded = set(exclude_ips or ())
  entries = [
    e for e in agent_gateway.list_listening_ports(self_port=self_port, proc_tcp=proc_tcp, proc_tcp6=proc_tcp6)
    if int(e["port"]) == port
    and str(e["bind_ip"]) not in excluded
    and str(e["target_ip"]) not in excluded
    and not _is_tailscale_ipv4(str(e["bind_ip"]))
    and not _is_tailscale_ipv4(str(e["target_ip"]))
  ]
  if not entries:
    return None
  for entry in entries:
    if entry["bind_ip"] in ("127.0.0.1", "0.0.0.0", "::"):
      return (str(entry["target_ip"]), port)
  for entry in entries:
    if entry["family"] == "ipv4":
      return (str(entry["target_ip"]), port)
  return (str(entries[0]["target_ip"]), port)


def _split_host_port(host_hdr: str) -> tuple[str, str]:
  raw = host_hdr.strip()
  if not raw:
    return "", ""
  if raw.startswith("[") and "]" in raw:
    end = raw.index("]")
    host = raw[1:end].lower()
    rest = raw[end + 1:]
    port = rest[1:] if rest.startswith(":") else ""
    return host, port
  if ":" in raw:
    host, port = raw.rsplit(":", 1)
    return host.lower(), port
  return raw.lower(), ""


def is_allowed_client_host(host_hdr: str, ts_ip: str, allow_loopback: bool = False) -> bool:
  host, port = _split_host_port(host_hdr)
  if not host or not _SAFE_HOST_RE.match(host):
    return False
  if port and not port.isdigit():
    return False
  if allow_loopback and host in ("127.0.0.1", "localhost"):
    return True
  return host == ts_ip or host.endswith(".ts.net")


def _origin_matches_host(origin_val: str, client_host_hdr: str) -> bool:
  if not origin_val or origin_val.strip().lower() == "null":
    return False
  parsed = urllib.parse.urlsplit(origin_val.strip())
  if parsed.scheme not in ("http", "https") or not parsed.netloc:
    return False
  o_host, o_port = _split_host_port(parsed.netloc)
  c_host, c_port = _split_host_port(client_host_hdr)
  if o_host != c_host:
    return False
  eff_o_port = o_port or ("443" if parsed.scheme == "https" else "80")
  eff_c_port = c_port or eff_o_port
  return eff_o_port == eff_c_port


def _strip_session_cookie(cookie_hdr: str) -> str:
  kept = []
  for chunk in cookie_hdr.split(";"):
    part = chunk.strip()
    if not part:
      continue
    k = part.split("=", 1)[0].strip() if "=" in part else part
    if k == _SESSION_COOKIE_NAME:
      continue
    kept.append(part)
  return "; ".join(kept)


def rewrite_request_headers(
  headers: list[tuple[str, str]],
  upstream_host: str,
  client_host: str,
  ts_ip: str,
  is_upgrade: bool,
  allow_loopback: bool = False,
  strip_auth_cookie: bool = False,
) -> list[tuple[str, str]]:
  """Validate Host/Origin and rewrite them to upstream_host for carrot-web."""
  if not is_allowed_client_host(client_host, ts_ip, allow_loopback=allow_loopback):
    raise PermissionError(f"disallowed host header: {client_host!r}")

  out: list[tuple[str, str]] = []
  has_host = False
  for name, value in headers:
    lname = name.lower()
    if lname in _STRIP_FORWARD_HEADERS:
      continue
    if strip_auth_cookie and lname == "authorization":
      continue
    if strip_auth_cookie and lname == "cookie":
      cleaned = _strip_session_cookie(value)
      if cleaned:
        out.append(("Cookie", cleaned))
      continue
    if lname == "host":
      out.append(("Host", upstream_host))
      has_host = True
    elif lname == "origin":
      if not _origin_matches_host(value, client_host):
        raise PermissionError(f"disallowed origin header: {value!r}")
      out.append(("Origin", f"http://{upstream_host}"))
    elif lname == "referer":
      parsed = urllib.parse.urlsplit(value.strip())
      if parsed.netloc and _origin_matches_host(f"{parsed.scheme}://{parsed.netloc}", client_host):
        new_ref = urllib.parse.urlunsplit(("http", upstream_host, parsed.path, parsed.query, parsed.fragment))
        out.append(("Referer", new_ref))
      else:
        out.append((name, value))
    elif not is_upgrade and lname in ("connection", "keep-alive", "proxy-connection"):
      continue
    else:
      out.append((name, value))

  if not has_host:
    out.insert(0, ("Host", upstream_host))
  if not is_upgrade:
    out.append(("Connection", "close"))
  return out


def rewrite_response_headers(
  headers: list[tuple[str, str]],
  upstream_host: str,
  client_host: str,
  is_upgrade: bool,
  is_https: bool = False,
) -> list[tuple[str, str]]:
  """Rewrite CSP ws://.../http://... and Location headers back to client_host."""
  up_esc = re.escape(upstream_host)
  csp_re = re.compile(rf"(wss?|https?)://{up_esc}(?=[;\s,'\"/]|$)", re.IGNORECASE)
  ws_scheme = "wss" if is_https else "ws"
  http_scheme = "https" if is_https else "http"
  out: list[tuple[str, str]] = []
  for name, value in headers:
    lname = name.lower()
    if lname in ("content-security-policy", "content-security-policy-report-only"):
      def _repl(match: re.Match[str]) -> str:
        scheme = match.group(1).lower()
        new_scheme = ws_scheme if scheme in ("ws", "wss") else http_scheme
        return f"{new_scheme}://{client_host}"
      value = csp_re.sub(_repl, value)
    elif lname == "location":
      parsed = urllib.parse.urlsplit(value.strip())
      if parsed.scheme in ("http", "https") and parsed.netloc.lower() == upstream_host.lower():
        value = urllib.parse.urlunsplit((http_scheme, client_host, parsed.path, parsed.query, parsed.fragment))
    elif not is_upgrade and lname in ("connection", "keep-alive", "proxy-connection"):
      continue
    out.append((name, value))

  if not is_upgrade:
    out.append(("Connection", "close"))
  return out


def _read_http_head(sock: socket.socket, limit: int = _MAX_HEADER_BYTES) -> tuple[bytes, bytes] | None:
  buf = bytearray()
  while True:
    idx = buf.find(b"\r\n\r\n")
    if idx != -1:
      return bytes(buf[:idx]), bytes(buf[idx + 4:])
    if len(buf) >= limit:
      raise ValueError("HTTP header block too large")
    chunk = sock.recv(4096)
    if not chunk:
      return None
    buf.extend(chunk)


def _parse_head(head_bytes: bytes) -> tuple[str, list[tuple[str, str]]]:
  lines = head_bytes.decode("iso-8859-1").split("\r\n")
  if not lines:
    raise ValueError("empty HTTP head")
  start_line = lines[0]
  headers: list[tuple[str, str]] = []
  for line in lines[1:]:
    if ":" not in line:
      continue
    name, val = line.split(":", 1)
    headers.append((name.strip(), val.lstrip()))
  return start_line, headers


def _get_header(headers: list[tuple[str, str]], target: str) -> str:
  lt = target.lower()
  for k, v in headers:
    if k.lower() == lt:
      return v
  return ""


def _send_simple_response(
  sock: socket.socket,
  status: int,
  reason: str,
  body_bytes: bytes,
  content_type: str = "text/plain; charset=utf-8",
  extra_headers: list[tuple[str, str]] | None = None,
) -> None:
  lines = [
    f"HTTP/1.1 {status} {reason}",
    f"Content-Type: {content_type}",
    f"Content-Length: {len(body_bytes)}",
    "Cache-Control: no-store",
    "Connection: close",
  ]
  for k, v in extra_headers or ():
    lines.append(f"{k}: {v}")
  raw = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + body_bytes
  try:
    sock.sendall(raw)
  except OSError:
    pass


def _send_simple_error(sock: socket.socket, status: int, reason: str, message: str) -> None:
  extra = [("WWW-Authenticate", "Bearer")] if status == 401 else None
  _send_simple_response(sock, status, reason, (message + "\n").encode("utf-8"), extra_headers=extra)


def _relay_bidirectional(client: socket.socket, upstream: socket.socket, timeout_s: float = _WS_IDLE_TIMEOUT_S) -> None:
  sockets = [client, upstream]
  client.setblocking(False)
  upstream.setblocking(False)
  last_activity = time.monotonic()
  while True:
    remaining = timeout_s - (time.monotonic() - last_activity)
    if remaining <= 0:
      return
    readable, _, exceptional = select.select(sockets, [], sockets, min(remaining, 15.0))
    if exceptional:
      return
    if not readable:
      continue
    for sock in readable:
      try:
        data = sock.recv(65536)
      except BlockingIOError:
        continue
      except OSError:
        return
      if not data:
        return
      last_activity = time.monotonic()
      peer = upstream if sock is client else client
      peer.setblocking(True)
      try:
        peer.sendall(data)
      except OSError:
        return
      finally:
        peer.setblocking(False)


def _forward_request_body(
  client: socket.socket,
  upstream: socket.socket,
  headers: list[tuple[str, str]],
  extra: bytes,
) -> bool:
  te = _get_header(headers, "transfer-encoding").lower()
  if "chunked" in te:
    buf = bytearray(extra)
    while True:
      while b"\r\n" not in buf:
        chunk = client.recv(8192)
        if not chunk:
          return False
        buf.extend(chunk)
      line_end = buf.find(b"\r\n")
      size_part = bytes(buf[:line_end]).split(b";", 1)[0].strip()
      try:
        chunk_len = int(size_part, 16)
      except ValueError:
        return False
      need = line_end + 2 + chunk_len + 2
      while len(buf) < need:
        if chunk_len == 0:
          break
        chunk = client.recv(min(65536, max(4096, need - len(buf))))
        if not chunk:
          return False
        buf.extend(chunk)
      if chunk_len == 0:
        if buf[line_end + 2:line_end + 4] == b"\r\n":
          upstream.sendall(bytes(buf[:line_end + 4]))
          return True
        while b"\r\n\r\n" not in buf[line_end:]:
          chunk = client.recv(4096)
          if not chunk:
            break
          buf.extend(chunk)
        upstream.sendall(bytes(buf))
        return True
      upstream.sendall(bytes(buf[:need]))
      del buf[:need]

  cl_raw = _get_header(headers, "content-length").strip()
  if not cl_raw:
    if extra:
      upstream.sendall(extra)
    return True
  try:
    total = int(cl_raw)
  except ValueError:
    return False
  if total < 0 or total > _MAX_REQ_BODY:
    return False
  sent = 0
  if extra:
    chunk = extra[:total]
    upstream.sendall(chunk)
    sent += len(chunk)
  while sent < total:
    data = client.recv(min(65536, total - sent))
    if not data:
      return False
    upstream.sendall(data)
    sent += len(data)
  return True


class _TailscaleProxyServer(socketserver.ThreadingTCPServer):
  allow_reuse_address = True
  daemon_threads = True

  def __init__(
    self,
    server_address: tuple[str, int],
    target_port: int,
    self_port: int,
    require_auth: bool = False,
    force_https: bool = False,
  ):
    self.bind_ip = server_address[0]
    self.ts_ip = server_address[0]
    self.target_port = target_port
    self.self_port = self_port
    self.require_auth = require_auth
    self.force_https = force_https
    super().__init__(server_address, _TailscaleProxyHandler)


class _TailscaleProxyHandler(socketserver.BaseRequestHandler):
  def handle(self) -> None:
    srv: _TailscaleProxyServer = self.server  # type: ignore[assignment]
    client: socket.socket = self.request
    client.settimeout(_UPSTREAM_TIMEOUT_S)
    upstream: socket.socket | None = None
    try:
      res = _read_http_head(client)
      if res is None:
        return
      req_head, req_extra = res
      req_line, req_headers = _parse_head(req_head)
      parts = req_line.split(" ", 2)
      if len(parts) < 3:
        _send_simple_error(client, 400, "Bad Request", "Malformed HTTP request line")
        return
      method, path, version = parts
      req_path_only = urllib.parse.urlsplit(path).path
      client_host = _get_header(req_headers, "host").strip() or f"{srv.bind_ip}:{srv.target_port}"

      is_https = srv.force_https or _get_header(req_headers, "x-forwarded-proto").strip().lower() == "https" or bool(
        _get_header(req_headers, "tailscale-funnel-request").strip()
      )

      if srv.require_auth:
        if not is_allowed_client_host(client_host, srv.ts_ip, allow_loopback=True):
          _send_simple_error(client, 403, "Forbidden", "disallowed host header")
          return
        key_val = _load_device_key()
        if not key_val:
          _send_simple_error(client, 503, "Service Unavailable", "device auth key not configured")
          return
        ok_auth, bearer_ok = verify_auth(req_headers, key_val)
        if req_path_only == "/__grt_auth":
          if method.upper() != "POST":
            _send_simple_error(client, 405, "Method Not Allowed", "POST required")
            return
          if not bearer_ok:
            _send_simple_error(client, 401, "Unauthorized", "valid Bearer authentication required")
            return
          cookie_hdr = mint_session_cookie(key_val)
          _send_simple_response(
            client,
            200,
            "OK",
            b'{"ok":true}\n',
            content_type="application/json; charset=utf-8",
            extra_headers=[("Set-Cookie", cookie_hdr)],
          )
          return
        if not ok_auth:
          _send_simple_error(client, 401, "Unauthorized", "authentication required")
          return

      upgrade_hdr = _get_header(req_headers, "upgrade").strip().lower()
      conn_hdr = _get_header(req_headers, "connection").strip().lower()
      is_ws_req = upgrade_hdr == "websocket" or ("upgrade" in conn_hdr and bool(upgrade_hdr))

      target = resolve_upstream_target(
        port=srv.target_port,
        self_port=srv.self_port,
        exclude_ips={srv.bind_ip},
      )
      if target is None:
        _send_simple_error(client, 502, "Bad Gateway", f"Upstream :{srv.target_port} is not listening")
        return
      up_ip, up_port = target
      upstream_host = f"{up_ip}:{up_port}"

      try:
        fwd_headers = rewrite_request_headers(
          req_headers,
          upstream_host=upstream_host,
          client_host=client_host,
          ts_ip=srv.ts_ip,
          is_upgrade=is_ws_req,
          allow_loopback=srv.require_auth,
          strip_auth_cookie=srv.require_auth,
        )
      except PermissionError as exc:
        _send_simple_error(client, 403, "Forbidden", str(exc))
        return

      upstream = socket.create_connection((up_ip, up_port), timeout=10.0)
      upstream.settimeout(_UPSTREAM_TIMEOUT_S)

      req_out = [f"{method} {path} {version}"]
      for k, v in fwd_headers:
        req_out.append(f"{k}: {v}")
      upstream.sendall(("\r\n".join(req_out) + "\r\n\r\n").encode("iso-8859-1"))

      if is_ws_req:
        if req_extra:
          upstream.sendall(req_extra)
      else:
        if not _forward_request_body(client, upstream, req_headers, req_extra):
          _send_simple_error(client, 400, "Bad Request", "Invalid or incomplete request body")
          return

      resp_res = _read_http_head(upstream)
      if resp_res is None:
        _send_simple_error(client, 502, "Bad Gateway", "Upstream closed connection before response")
        return
      resp_head, resp_extra = resp_res
      status_line, resp_headers = _parse_head(resp_head)
      status_parts = status_line.split(" ", 2)
      status_code = int(status_parts[1]) if len(status_parts) >= 2 and status_parts[1].isdigit() else 502
      is_switching = status_code == 101

      rewritten_resp = rewrite_response_headers(
        resp_headers,
        upstream_host=upstream_host,
        client_host=client_host,
        is_upgrade=is_switching,
        is_https=is_https,
      )
      resp_out = [status_line]
      for k, v in rewritten_resp:
        resp_out.append(f"{k}: {v}")
      client.sendall(("\r\n".join(resp_out) + "\r\n\r\n").encode("iso-8859-1"))
      if resp_extra:
        client.sendall(resp_extra)

      if is_switching:
        _relay_bidirectional(client, upstream)
        return

      if method.upper() == "HEAD" or status_code in (204, 304):
        return

      expected_len: int | None = None
      if is_ws_req:
        cl_resp = _get_header(resp_headers, "content-length").strip()
        if cl_resp.isdigit():
          expected_len = int(cl_resp)
      if expected_len is not None:
        sent_body = len(resp_extra)
        while sent_body < expected_len:
          chunk = upstream.recv(min(65536, expected_len - sent_body))
          if not chunk:
            break
          client.sendall(chunk)
          sent_body += len(chunk)
      else:
        while True:
          chunk = upstream.recv(65536)
          if not chunk:
            break
          client.sendall(chunk)
    except (OSError, TimeoutError, ValueError):
      pass
    finally:
      if upstream is not None:
        try:
          upstream.close()
        except OSError:
          pass


class TailscaleWebProxySupervisor:
  def __init__(self, target_port: int = 7000, self_port: int = 7001, interface: str = "tailscale0"):
    self.target_port = target_port
    self.self_port = self_port
    self.interface = interface
    self._stop = threading.Event()
    self._lock = threading.Lock()
    self._server: _TailscaleProxyServer | None = None
    self._server_thread: threading.Thread | None = None
    self._bound_ip: str | None = None
    self._watch_thread: threading.Thread | None = None

  def _stop_server(self) -> None:
    with self._lock:
      srv = self._server
      thr = self._server_thread
      ip = self._bound_ip
      self._server = None
      self._server_thread = None
      self._bound_ip = None
    if srv is not None:
      try:
        srv.shutdown()
      except Exception:
        pass
      try:
        srv.server_close()
      except Exception:
        pass
      print(f"[ts_web_proxy] stopped listener on {ip}:{self.target_port}", flush=True)
    if thr is not None and thr.is_alive():
      thr.join(timeout=2.0)

  def _ensure_bound(self, ts_ip: str | None) -> None:
    if ts_ip == self._bound_ip:
      return
    self._stop_server()
    if ts_ip is None:
      return
    try:
      srv = _TailscaleProxyServer((ts_ip, self.target_port), target_port=self.target_port, self_port=self.self_port)
    except OSError as exc:
      print(f"[ts_web_proxy] WARN: failed to bind {ts_ip}:{self.target_port}: {exc}", flush=True)
      return
    thr = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True)
    thr.start()
    with self._lock:
      self._server = srv
      self._server_thread = thr
      self._bound_ip = ts_ip
    print(f"[ts_web_proxy] listening strictly on {ts_ip}:{self.target_port} -> dynamic :{self.target_port}", flush=True)

  def _loop(self) -> None:
    while not self._stop.is_set():
      ts_ip = detect_tailscale_ipv4(self.interface)
      self._ensure_bound(ts_ip)
      self._stop.wait(_POLL_INTERVAL_S)
    self._stop_server()

  def start(self) -> None:
    if self._watch_thread is not None and self._watch_thread.is_alive():
      return
    self._stop.clear()
    self._watch_thread = threading.Thread(target=self._loop, daemon=True)
    self._watch_thread.start()

  def stop(self) -> None:
    self._stop.set()
    if self._watch_thread is not None and self._watch_thread.is_alive():
      self._watch_thread.join(timeout=3.0)
    self._stop_server()


class FunnelAuthProxy:
  """Loopback-only authenticated HTTP/WS reverse proxy for Tailscale Funnel (:8443 -> :7002 -> :7000)."""

  def __init__(self, listen_host: str = "127.0.0.1", listen_port: int = 7002, target_port: int = 7000, self_port: int = 7001):
    self.listen_host = listen_host
    self.listen_port = listen_port
    self.target_port = target_port
    self.self_port = self_port
    self._server: _TailscaleProxyServer | None = None
    self._thread: threading.Thread | None = None

  def start(self) -> None:
    if self._server is not None:
      return
    srv = _TailscaleProxyServer(
      (self.listen_host, self.listen_port),
      target_port=self.target_port,
      self_port=self.self_port,
      require_auth=True,
      force_https=True,
    )
    thr = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True)
    thr.start()
    self._server = srv
    self._thread = thr
    print(f"[funnel_web_proxy] listening strictly on {self.listen_host}:{self.listen_port} (auth+cookie) -> dynamic :{self.target_port}", flush=True)

  def stop(self) -> None:
    srv = self._server
    thr = self._thread
    self._server = None
    self._thread = None
    if srv is not None:
      try:
        srv.shutdown()
      except Exception:
        pass
      try:
        srv.server_close()
      except Exception:
        pass
    if thr is not None and thr.is_alive():
      thr.join(timeout=2.0)


_GLOBAL_SUPERVISOR: TailscaleWebProxySupervisor | None = None
_GLOBAL_FUNNEL_PROXY: FunnelAuthProxy | None = None


def start_background_proxy(target_port: int = 7000, self_port: int = 7001) -> TailscaleWebProxySupervisor | None:
  global _GLOBAL_SUPERVISOR
  if os.environ.get("GRT_TS_WEB_PROXY", "1").strip().lower() in ("0", "false", "no", "off"):
    return None
  if _GLOBAL_SUPERVISOR is not None:
    return _GLOBAL_SUPERVISOR
  sup = TailscaleWebProxySupervisor(target_port=target_port, self_port=self_port)
  sup.start()
  _GLOBAL_SUPERVISOR = sup
  return sup


def start_background_funnel_proxy(listen_port: int = 7002, target_port: int = 7000, self_port: int = 7001) -> FunnelAuthProxy | None:
  global _GLOBAL_FUNNEL_PROXY
  if os.environ.get("GRT_FUNNEL_WEB_PROXY", "1").strip().lower() in ("0", "false", "no", "off"):
    return None
  if _GLOBAL_FUNNEL_PROXY is not None:
    return _GLOBAL_FUNNEL_PROXY
  proxy = FunnelAuthProxy(listen_host="127.0.0.1", listen_port=listen_port, target_port=target_port, self_port=self_port)
  try:
    proxy.start()
  except OSError as exc:
    print(f"[funnel_web_proxy] WARN: failed to bind 127.0.0.1:{listen_port}: {exc}", flush=True)
    return None
  _GLOBAL_FUNNEL_PROXY = proxy
  return proxy
