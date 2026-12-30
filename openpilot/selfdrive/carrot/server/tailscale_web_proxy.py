#!/usr/bin/env python3
"""Private Tailscale-only HTTP + WebSocket reverse proxy for Carrot Web (:7000).

Binds strictly to the tailscale0 IPv4 address (100.64.0.0/10), never 0.0.0.0 or Funnel,
and rewrites Host/Origin/Referer/CSP/Location headers so carrot-web's strict origin and
Content-Security-Policy checks pass seamlessly over Tailscale.
"""

from __future__ import annotations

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


def _is_tailscale_ipv4(ip_str: str) -> bool:
  try:
    addr = ipaddress.ip_address(ip_str.strip())
  except ValueError:
    return False
  return isinstance(addr, ipaddress.IPv4Address) and addr in _TAILSCALE_CGNAT


def detect_tailscale_ipv4(interface: str = "tailscale0") -> str | None:
  """Return the IPv4 address assigned to tailscale0 (within 100.64.0.0/10), or None."""
  # Fast path via SIOCGIFADDR on Linux
  if sys.platform.startswith("linux"):
    try:
      import fcntl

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

  # Fallback via `ip` CLI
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


def is_allowed_client_host(host_hdr: str, ts_ip: str) -> bool:
  host, port = _split_host_port(host_hdr)
  if not host or not _SAFE_HOST_RE.match(host):
    return False
  if port and not port.isdigit():
    return False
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
  # Allow exact port match, or omitted default port matching scheme
  eff_o_port = o_port or ("443" if parsed.scheme == "https" else "80")
  eff_c_port = c_port or eff_o_port
  return eff_o_port == eff_c_port


def rewrite_request_headers(
  headers: list[tuple[str, str]],
  upstream_host: str,
  client_host: str,
  ts_ip: str,
  is_upgrade: bool,
) -> list[tuple[str, str]]:
  """Validate Host/Origin and rewrite them to upstream_host for carrot-web."""
  if not is_allowed_client_host(client_host, ts_ip):
    raise PermissionError(f"disallowed host header: {client_host!r}")

  out: list[tuple[str, str]] = []
  has_host = False
  for name, value in headers:
    lname = name.lower()
    if lname in _STRIP_FORWARD_HEADERS:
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
) -> list[tuple[str, str]]:
  """Rewrite CSP ws://.../http://... and Location headers back to client_host."""
  up_esc = re.escape(upstream_host)
  csp_re = re.compile(rf"(wss?|https?)://{up_esc}(?=[;\s,'\"/]|$)", re.IGNORECASE)
  out: list[tuple[str, str]] = []
  for name, value in headers:
    lname = name.lower()
    if lname in ("content-security-policy", "content-security-policy-report-only"):
      def _repl(match: re.Match[str]) -> str:
        scheme = match.group(1).lower()
        new_scheme = "ws" if scheme in ("ws", "wss") else "http"
        return f"{new_scheme}://{client_host}"
      value = csp_re.sub(_repl, value)
    elif lname == "location":
      parsed = urllib.parse.urlsplit(value.strip())
      if parsed.scheme in ("http", "https") and parsed.netloc.lower() == upstream_host.lower():
        value = urllib.parse.urlunsplit(("http", client_host, parsed.path, parsed.query, parsed.fragment))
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


def _send_simple_error(sock: socket.socket, status: int, reason: str, message: str) -> None:
  body = (message + "\n").encode("utf-8")
  resp = (
    f"HTTP/1.1 {status} {reason}\r\n"
    f"Content-Type: text/plain; charset=utf-8\r\n"
    f"Content-Length: {len(body)}\r\n"
    f"Connection: close\r\n\r\n"
  ).encode("ascii") + body
  try:
    sock.sendall(resp)
  except OSError:
    pass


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
        # Drain trailing CRLF / trailers through empty line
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

  def __init__(self, server_address: tuple[str, int], target_port: int, self_port: int):
    self.ts_ip = server_address[0]
    self.target_port = target_port
    self.self_port = self_port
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
      client_host = _get_header(req_headers, "host").strip()
      if not client_host:
        client_host = f"{srv.ts_ip}:{srv.target_port}"

      upgrade_hdr = _get_header(req_headers, "upgrade").strip().lower()
      conn_hdr = _get_header(req_headers, "connection").strip().lower()
      is_ws_req = upgrade_hdr == "websocket" or ("upgrade" in conn_hdr and bool(upgrade_hdr))

      target = resolve_upstream_target(
        port=srv.target_port,
        self_port=srv.self_port,
        exclude_ips={srv.ts_ip},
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

      # Stream remaining response verbatim (bounded by Content-Length when upstream kept alive after WS rejection)
      expected_len: int | None = None
      if is_ws_req:
        cl_resp = _get_header(resp_headers, "content-length").strip()
        if cl_resp.isdigit():
          expected_len = int(cl_resp)
      sent_body = 0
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


_GLOBAL_SUPERVISOR: TailscaleWebProxySupervisor | None = None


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
