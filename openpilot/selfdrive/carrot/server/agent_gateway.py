#!/usr/bin/env python3
"""Bearer-protected local port discovery, HTTP proxy, TCP tunnel, and exec gateway."""

from __future__ import annotations

import http.client
import ipaddress
import os
import select
import socket
import subprocess
import time
import urllib.parse

_MAX_PROXY_BODY = 10 * 1024 * 1024
_MAX_EXEC_CMD_LEN = 16384
_MAX_EXEC_OUTPUT = 512 * 1024
_MAX_EXEC_TIMEOUT = 120
_HOP_BY_HOP_HEADERS = frozenset({
  "connection",
  "keep-alive",
  "proxy-authenticate",
  "proxy-authorization",
  "te",
  "trailer",
  "transfer-encoding",
  "upgrade",
})
_STRIP_REQ_HEADERS = _HOP_BY_HOP_HEADERS | frozenset({
  "authorization",
  "host",
  "tailscale-funnel-request",
  "x-forwarded-for",
  "x-forwarded-host",
  "x-forwarded-proto",
  "forwarded",
  "x-real-ip",
  "content-length",
})


def _decode_ipv4_hex(hex_addr: str) -> str:
  return ".".join(str(int(hex_addr[i:i + 2], 16)) for i in (6, 4, 2, 0))


def _decode_ipv6_hex(hex_addr: str) -> str:
  raw = bytearray()
  for word_idx in range(0, 32, 8):
    chunk = bytes.fromhex(hex_addr[word_idx:word_idx + 8])
    raw.extend(chunk[::-1])
  try:
    return socket.inet_ntop(socket.AF_INET6, bytes(raw))
  except OSError:
    return "::"


def _parse_proc_tcp(path: str, ipv6: bool) -> list[tuple[str, int]]:
  entries: list[tuple[str, int]] = []
  if not os.path.isfile(path):
    return entries
  try:
    with open(path, "r", encoding="utf-8") as f:
      lines = f.readlines()[1:]
  except OSError:
    return entries
  for line in lines:
    parts = line.split()
    if len(parts) < 4 or parts[3] != "0A":
      continue
    local = parts[1]
    if ":" not in local:
      continue
    host_hex, port_hex = local.split(":", 1)
    try:
      port = int(port_hex, 16)
    except ValueError:
      continue
    if ipv6 and len(host_hex) == 32:
      ip = _decode_ipv6_hex(host_hex)
    elif not ipv6 and len(host_hex) == 8:
      ip = _decode_ipv4_hex(host_hex)
    else:
      continue
    entries.append((ip, port))
  return entries


def list_listening_ports(
  self_port: int = 7001,
  proc_tcp: str = "/proc/net/tcp",
  proc_tcp6: str = "/proc/net/tcp6",
) -> list[dict[str, object]]:
  seen: set[tuple[str, int]] = set()
  out: list[dict[str, object]] = []
  for ipv6, path in ((False, proc_tcp), (True, proc_tcp6)):
    for bind_ip, port in _parse_proc_tcp(path, ipv6=ipv6):
      key = (bind_ip, port)
      if key in seen:
        continue
      seen.add(key)
      if bind_ip in ("0.0.0.0", "::", "127.0.0.1", "::1"):
        target_ip = "::1" if (ipv6 and bind_ip == "::1") else "127.0.0.1"
      else:
        target_ip = bind_ip
      out.append({
        "port": port,
        "bind_ip": bind_ip,
        "target_ip": target_ip,
        "family": "ipv6" if ipv6 else "ipv4",
        "proxyable": port != self_port,
      })
  out.sort(key=lambda x: (int(x["port"]), str(x["bind_ip"])))
  return out


def resolve_local_target(
  port: int,
  self_port: int = 7001,
  proc_tcp: str = "/proc/net/tcp",
  proc_tcp6: str = "/proc/net/tcp6",
) -> tuple[str, int] | None:
  if not isinstance(port, int) or port < 1 or port > 65535 or port == self_port:
    return None
  matches = [e for e in list_listening_ports(self_port=self_port, proc_tcp=proc_tcp, proc_tcp6=proc_tcp6) if e["port"] == port]
  if not matches:
    return None
  ts_net = ipaddress.ip_network("100.64.0.0/10")

  def _is_ts(ip_str: str) -> bool:
    try:
      return ipaddress.ip_address(ip_str) in ts_net
    except ValueError:
      return False

  for entry in matches:
    if entry["bind_ip"] in ("127.0.0.1", "0.0.0.0", "::"):
      return (str(entry["target_ip"]), port)
  for entry in matches:
    if entry["family"] == "ipv4" and not _is_ts(str(entry["target_ip"])):
      return (str(entry["target_ip"]), port)
  for entry in matches:
    if entry["family"] == "ipv4":
      return (str(entry["target_ip"]), port)
  return (str(matches[0]["target_ip"]), port)


def parse_proxy_path(raw_path: str) -> tuple[int, str, str] | None:
  parsed = urllib.parse.urlsplit(raw_path)
  if not parsed.path.startswith("/proxy/"):
    return None
  rest = parsed.path[len("/proxy/"):]
  if "/" in rest:
    port_str, tail = rest.split("/", 1)
    upstream_path = "/" + tail
  else:
    port_str = rest
    upstream_path = "/"
  if not port_str.isdigit():
    return (-1, upstream_path, parsed.query)
  port = int(port_str)
  return (port, upstream_path, parsed.query)


def _rewrite_location(value: str, target_ip: str, port: int) -> str:
  parsed = urllib.parse.urlsplit(value)
  if parsed.scheme in ("http", "https") and parsed.port == port and parsed.hostname in (target_ip, "127.0.0.1", "localhost"):
    new_path = f"/proxy/{port}{parsed.path or '/'}"
    if parsed.query:
      new_path += f"?{parsed.query}"
    if parsed.fragment:
      new_path += f"#{parsed.fragment}"
    return new_path
  if value.startswith("/") and not value.startswith(f"/proxy/{port}/") and not value.startswith("//"):
    return f"/proxy/{port}{value}"
  return value


def proxy_http_request(
  handler,
  port: int,
  upstream_path: str,
  query: str,
  self_port: int = 7001,
  target_override: tuple[str, int] | None = None,
) -> None:
  if port < 1 or port > 65535 or port == self_port:
    handler._send_json({"ok": False, "error": "invalid or reserved proxy port"}, status=400)
    return
  target = target_override if target_override is not None else resolve_local_target(port, self_port=self_port)
  if target is None:
    handler._send_json({"ok": False, "error": f"port {port} is not listening locally"}, status=404)
    return
  target_ip, target_port = target

  body = b""
  cl_hdr = handler.headers.get("Content-Length")
  if cl_hdr is not None:
    try:
      length = int(cl_hdr)
    except ValueError:
      handler._send_json({"ok": False, "error": "invalid content-length"}, status=400)
      return
    if length < 0 or length > _MAX_PROXY_BODY:
      handler._send_json({"ok": False, "error": "payload too large"}, status=413)
      return
    if length > 0:
      body = handler.rfile.read(length)

  extra_hop = set()
  conn_hdr = handler.headers.get("Connection", "")
  if conn_hdr:
    for item in conn_hdr.split(","):
      token = item.strip().lower()
      if token:
        extra_hop.add(token)

  fwd_headers: dict[str, str] = {}
  for k, v in handler.headers.items():
    lk = k.lower()
    if lk in _STRIP_REQ_HEADERS or lk in extra_hop:
      continue
    fwd_headers[k] = v
  host_ip = f"[{target_ip}]" if ":" in target_ip else target_ip
  fwd_headers["Host"] = f"{host_ip}:{target_port}"
  if body:
    fwd_headers["Content-Length"] = str(len(body))

  path_with_query = f"{upstream_path}?{query}" if query else upstream_path
  conn = http.client.HTTPConnection(target_ip, target_port, timeout=30)
  try:
    conn.request(handler.command, path_with_query, body=body or None, headers=fwd_headers)
    resp = conn.getresponse()
    resp_body = b"" if handler.command == "HEAD" else resp.read()
    resp_headers = resp.getheaders()
    status = resp.status
  except Exception as exc:
    handler._send_json({"ok": False, "error": f"upstream error: {exc}"}, status=502)
    return
  finally:
    conn.close()

  resp_hop = set(_HOP_BY_HOP_HEADERS)
  for k, v in resp_headers:
    if k.lower() == "connection":
      for item in v.split(","):
        tok = item.strip().lower()
        if tok:
          resp_hop.add(tok)

  handler.send_response(status)
  has_len = False
  for k, v in resp_headers:
    lk = k.lower()
    if lk in resp_hop or lk == "content-length":
      continue
    if lk == "location":
      v = _rewrite_location(v, target_ip, target_port)
    handler.send_header(k, v)
  handler.send_header("Content-Length", str(len(resp_body)))
  if not any(k.lower() == "cache-control" for k, _ in resp_headers):
    handler.send_header("Cache-Control", "no-store")
  handler.end_headers()
  if handler.command != "HEAD" and resp_body:
    handler.wfile.write(resp_body)


def tunnel_tcp_socket(
  handler,
  port: int,
  self_port: int = 7001,
  target_override: tuple[str, int] | None = None,
) -> None:
  if port < 1 or port > 65535 or port == self_port:
    handler._send_json({"ok": False, "error": "invalid or reserved tunnel port"}, status=400)
    return
  upgrade = (handler.headers.get("Upgrade") or "").strip().lower()
  if upgrade != "grt-tcp":
    handler._send_json({"ok": False, "error": "Upgrade: grt-tcp header required"}, status=426)
    return
  target = target_override if target_override is not None else resolve_local_target(port, self_port=self_port)
  if target is None:
    handler._send_json({"ok": False, "error": f"port {port} is not listening locally"}, status=404)
    return
  target_ip, target_port = target
  try:
    upstream = socket.create_connection((target_ip, target_port), timeout=10)
  except OSError as exc:
    handler._send_json({"ok": False, "error": f"upstream connect failed: {exc}"}, status=502)
    return

  client = handler.connection
  try:
    client.sendall(
      b"HTTP/1.1 101 Switching Protocols\r\n"
      b"Upgrade: grt-tcp\r\n"
      b"Connection: Upgrade\r\n\r\n"
    )
    client.setblocking(False)
    upstream.setblocking(False)
    sockets = [client, upstream]
    while True:
      readable, _, exceptional = select.select(sockets, [], sockets, 60.0)
      if exceptional:
        break
      if not readable:
        continue
      for sock in readable:
        try:
          data = sock.recv(16384)
        except BlockingIOError:
          continue
        except OSError:
          return
        if not data:
          return
        peer = upstream if sock is client else client
        peer.setblocking(True)
        try:
          peer.sendall(data)
        except OSError:
          return
        finally:
          peer.setblocking(False)
  finally:
    try:
      upstream.close()
    except OSError:
      pass
    handler.close_connection = True


def _truncate_utf8(raw: bytes, limit: int) -> tuple[str, bool]:
  if len(raw) <= limit:
    return raw.decode("utf-8", errors="replace"), False
  return raw[:limit].decode("utf-8", errors="replace"), True


def exec_command(body: dict) -> tuple[int, dict[str, object]]:
  cmd = body.get("cmd")
  if not isinstance(cmd, str) or not cmd.strip():
    return 400, {"ok": False, "error": "cmd string required"}
  if len(cmd) > _MAX_EXEC_CMD_LEN:
    return 400, {"ok": False, "error": "cmd too long"}

  raw_timeout = body.get("timeout", 30)
  try:
    timeout = float(raw_timeout)
  except (TypeError, ValueError):
    return 400, {"ok": False, "error": "invalid timeout"}
  if timeout < 1 or timeout > _MAX_EXEC_TIMEOUT:
    return 400, {"ok": False, "error": f"timeout must be between 1 and {_MAX_EXEC_TIMEOUT}"}

  default_cwd = "/data/openpilot" if os.path.isdir("/data/openpilot") else os.getcwd()
  raw_cwd = body.get("cwd")
  if raw_cwd is None or raw_cwd == "":
    cwd = default_cwd
  elif isinstance(raw_cwd, str) and os.path.isdir(raw_cwd):
    cwd = raw_cwd
  else:
    return 400, {"ok": False, "error": "cwd directory does not exist"}

  shell_bin = "/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh"
  t0 = time.monotonic()
  timed_out = False
  rc: int | None = None
  out_b = b""
  err_b = b""
  try:
    proc = subprocess.run(
      [shell_bin, "-lc", cmd],
      cwd=cwd,
      stdin=subprocess.DEVNULL,
      capture_output=True,
      timeout=timeout,
      check=False,
    )
    rc = proc.returncode
    out_b = proc.stdout or b""
    err_b = proc.stderr or b""
  except subprocess.TimeoutExpired as exc:
    timed_out = True
    out_b = exc.stdout or b""
    err_b = exc.stderr or b""
  except OSError as exc:
    return 500, {"ok": False, "error": str(exc)}

  duration_ms = int((time.monotonic() - t0) * 1000)
  stdout_txt, stdout_trunc = _truncate_utf8(out_b, _MAX_EXEC_OUTPUT)
  stderr_txt, stderr_trunc = _truncate_utf8(err_b, _MAX_EXEC_OUTPUT)
  print(f"[grt_gateway] exec len={len(cmd)} rc={rc} timeout={timed_out} ms={duration_ms}", flush=True)
  return 200, {
    "ok": True,
    "returncode": rc,
    "timed_out": timed_out,
    "duration_ms": duration_ms,
    "cwd": cwd,
    "stdout": stdout_txt,
    "stdout_truncated": stdout_trunc,
    "stderr": stderr_txt,
    "stderr_truncated": stderr_trunc,
  }
