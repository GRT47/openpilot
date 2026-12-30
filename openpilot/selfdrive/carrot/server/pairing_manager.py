#!/usr/bin/env python3
"""One-time short-lived pairing codes for GRT Portal app (on-device QR ONLY).

Pairing codes are created strictly by the comma on-device UI and stored hashed (SHA-256)
with a 5-minute TTL. The web server exposes only POST /api/pairing/exchange to atomically
consume a valid code and return the device's Bearer API key plus LAN/Tailscale endpoints.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import socket
import subprocess
import tempfile
import threading
import time

try:
  import fcntl
except ImportError:  # pragma: no cover - Windows unit tests
  fcntl = None  # type: ignore[assignment]

_DATA_DIR = os.environ.get("CARROT_DATA_DIR", "/data/carrot")
_STATE_DIR = os.path.join(_DATA_DIR, "state")
_PAIRING_PATH = os.environ.get("CARROT_PAIRING_PATH", os.path.join(_STATE_DIR, "pairing_code.json"))
_PAIRING_LOCK_PATH = _PAIRING_PATH + ".lock"
_KEY_FILE_PATH = os.environ.get("CARROT_API_TOKEN_PATH", os.path.join(_STATE_DIR, "agent_api_token"))
_DEFAULT_TTL_S = 300
_MIN_KEY_LEN = 24
_CODE_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_CODE_LEN = 8
_TS_BIN = "/data/tailscale/bin/tailscale"
_TS_SOCK = "/data/tailscale/tailscaled.sock"
_TS_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_RATE_LIMIT_MAX_FAILS = 10
_RATE_LIMIT_WINDOW_S = 60.0

_MEM_LOCK = threading.RLock()
_FAIL_HISTORY: dict[str, list[float]] = {}
_GLOBAL_FAILS: list[float] = []


def _hash_code(code: str) -> str:
  return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _normalize_pairing_code(raw: object) -> str:
  if not isinstance(raw, str):
    return ""
  return raw.strip().replace("-", "").replace(" ", "").upper()


def _ipv4_to_hex8(ip_str: str) -> str:
  try:
    addr = ipaddress.ip_address((ip_str or "").strip())
    if isinstance(addr, ipaddress.IPv4Address):
      return f"{int(addr):08X}"
  except ValueError:
    pass
  return "00000000"


def encode_compact_qr(lan_ip: str, ts_ip: str, code: str, ts_dns: str = "") -> str:
  """Encode compact pure QR Alphanumeric payload.

  When Funnel DNS (*.ts.net) is present, uses v2 (~41 chars -> QR Version 2 EC=L, 8.1px/dot)
  so standalone phones work from any network WITHOUT installing Tailscale.
  Otherwise falls back to v1 (25 chars -> QR Version 1 EC=L, 9.4px/dot).
  """
  norm_code = _normalize_pairing_code(code)
  dns_clean = (ts_dns or "").strip().lower().rstrip(".")
  if dns_clean.endswith(".ts.net"):
    short_dns = dns_clean[:-len(".ts.net")].upper()
    return f"2:{_ipv4_to_hex8(lan_ip)}:{short_dns}:{norm_code}"
  return f"1{_ipv4_to_hex8(lan_ip)}{_ipv4_to_hex8(ts_ip)}{norm_code}"


def format_display_code(code: str) -> str:
  norm = _normalize_pairing_code(code)
  if len(norm) == 8:
    return f"{norm[:4]}-{norm[4:]}"
  return norm


def _write_json_atomic(path: str, data: dict) -> None:
  parent = os.path.dirname(path)
  if parent:
    os.makedirs(parent, mode=0o700, exist_ok=True)
  fd, tmp = tempfile.mkstemp(prefix=".pairing_", dir=parent or None)
  try:
    os.chmod(tmp, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
      json.dump(data, f, ensure_ascii=True)
      f.flush()
      os.fsync(f.fileno())
    os.replace(tmp, path)
    try:
      os.chmod(path, 0o600)
    except OSError:
      pass
  except Exception:
    try:
      os.unlink(tmp)
    except OSError:
      pass
    raise


def _read_json(path: str) -> dict | None:
  try:
    with open(path, "r", encoding="utf-8") as f:
      data = json.load(f)
    return data if isinstance(data, dict) else None
  except (OSError, ValueError):
    return None


class _FileLock:
  def __init__(self, path: str):
    self._path = path
    self._fd: int | None = None

  def __enter__(self):
    parent = os.path.dirname(self._path)
    if parent:
      os.makedirs(parent, mode=0o700, exist_ok=True)
    if fcntl is not None:
      self._fd = os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600)
      fcntl.flock(self._fd, fcntl.LOCK_EX)
    return self

  def __exit__(self, exc_type, exc, tb):
    if self._fd is not None:
      try:
        if fcntl is not None:
          fcntl.flock(self._fd, fcntl.LOCK_UN)
      finally:
        os.close(self._fd)
        self._fd = None


def _ensure_device_api_key(key_path: str | None = None) -> str:
  target = key_path or _KEY_FILE_PATH
  try:
    with open(target, "r", encoding="utf-8") as f:
      existing = f.read().strip()
    if len(existing) >= _MIN_KEY_LEN:
      return existing
  except OSError:
    pass

  generated = secrets.token_urlsafe(32)
  parent = os.path.dirname(target)
  if parent:
    os.makedirs(parent, mode=0o700, exist_ok=True)
  tmp = f"{target}.tmp.{os.getpid()}"
  fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
      f.write(generated + "\n")
      f.flush()
      os.fsync(f.fileno())
    os.replace(tmp, target)
  except Exception:
    try:
      os.unlink(tmp)
    except OSError:
      pass
    raise
  return generated


def detect_lan_ipv4(params_memory=None) -> str:
  """Return primary private LAN IPv4 (excludes loopback, Tailscale 100.64/10, ppp/rmnet)."""
  if params_memory is not None:
    try:
      addr = str(params_memory.get("NetworkAddress") or "").strip()
      parsed = ipaddress.ip_address(addr)
      if isinstance(parsed, ipaddress.IPv4Address) and parsed.is_private and parsed not in _TS_CGNAT and not parsed.is_loopback:
        return parsed.compressed
    except Exception:
      pass

  try:
    proc = subprocess.run(
      ["ip", "-4", "-o", "addr", "show"],
      stdin=subprocess.DEVNULL,
      capture_output=True,
      text=True,
      timeout=2,
      check=False,
    )
    if proc.returncode == 0:
      candidates: list[str] = []
      for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 4 or "inet" not in parts:
          continue
        iface = parts[1].lower()
        if iface.startswith(("lo", "tailscale", "tun", "ppp", "rmnet", "ccmni", "docker")):
          continue
        idx = parts.index("inet")
        if idx + 1 >= len(parts):
          continue
        ip_str = parts[idx + 1].split("/", 1)[0]
        try:
          addr = ipaddress.ip_address(ip_str)
        except ValueError:
          continue
        if isinstance(addr, ipaddress.IPv4Address) and not addr.is_loopback and addr not in _TS_CGNAT:
          if addr.is_private:
            if iface.startswith(("wlan", "eth", "en")):
              return addr.compressed
            candidates.append(addr.compressed)
      if candidates:
        return candidates[0]
  except (OSError, subprocess.SubprocessError):
    pass

  try:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
      s.connect(("192.168.1.1", 80))
      candidate = s.getsockname()[0]
      addr = ipaddress.ip_address(candidate)
      if isinstance(addr, ipaddress.IPv4Address) and addr.is_private and addr not in _TS_CGNAT:
        return addr.compressed
  except (OSError, ValueError):
    pass
  return ""


def detect_tailscale_endpoints() -> tuple[str, str]:
  """Return (ts_ip, ts_dns) if tailscaled is available."""
  ts_ip = ""
  ts_dns = ""
  try:
    proc = subprocess.run(
      [_TS_BIN, f"--socket={_TS_SOCK}", "status", "--json"],
      stdin=subprocess.DEVNULL,
      capture_output=True,
      text=True,
      timeout=2.5,
      check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
      data = json.loads(proc.stdout)
      self_info = data.get("Self") or {}
      for raw_ip in self_info.get("TailscaleIPs") or []:
        try:
          addr = ipaddress.ip_address(str(raw_ip))
          if isinstance(addr, ipaddress.IPv4Address) and addr in _TS_CGNAT:
            ts_ip = addr.compressed
            break
        except ValueError:
          continue
      raw_dns = str(self_info.get("DNSName") or "").strip().rstrip(".").lower()
      if raw_dns.endswith(".ts.net"):
        ts_dns = raw_dns
  except (OSError, subprocess.SubprocessError, ValueError):
    pass

  if not ts_ip:
    try:
      import tailscale_web_proxy

      ts_ip = tailscale_web_proxy.detect_tailscale_ipv4() or ""
    except Exception:
      pass
  return ts_ip, ts_dns


def create_pairing_session(
  ttl_seconds: int = _DEFAULT_TTL_S,
  params_memory=None,
  pairing_path: str | None = None,
  key_path: str | None = None,
  lan_override: str | None = None,
  ts_override: tuple[str, str] | None = None,
  now: float | None = None,
) -> dict[str, object]:
  """Create a fresh single-use pairing code on disk and return QR payload metadata."""
  path = pairing_path or _PAIRING_PATH
  lock_path = path + ".lock"
  _ensure_device_api_key(key_path)

  ts_now = time.time() if now is None else now
  code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LEN))
  session_id = secrets.token_hex(8)
  lan_ip = lan_override if lan_override is not None else detect_lan_ipv4(params_memory)
  ts_ip, ts_dns = ts_override if ts_override is not None else detect_tailscale_endpoints()

  record = {
    "v": 1,
    "session_id": session_id,
    "code_hash": _hash_code(code),
    "created_at": ts_now,
    "expires_at": ts_now + max(30, int(ttl_seconds)),
    "used": False,
    "lan_ip": lan_ip,
    "ts_ip": ts_ip,
    "ts_dns": ts_dns,
  }
  with _FileLock(lock_path):
    _write_json_atomic(path, record)

  qr_text = encode_compact_qr(lan_ip, ts_ip, code, ts_dns=ts_dns)
  return {
    "qr_text": qr_text,
    "display_code": format_display_code(code),
    "session_id": session_id,
    "expires_at": record["expires_at"],
    "lan_ip": lan_ip,
    "ts_ip": ts_ip,
    "ts_dns": ts_dns,
  }


def get_pairing_status(
  expected_session_id: str | None = None,
  pairing_path: str | None = None,
  now: float | None = None,
) -> dict[str, object]:
  path = pairing_path or _PAIRING_PATH
  data = _read_json(path)
  if not data:
    return {"active": False, "used": False, "expired": True, "remaining": 0}
  if expected_session_id and str(data.get("session_id") or "") != expected_session_id:
    return {"active": False, "used": False, "expired": True, "remaining": 0}
  ts_now = time.time() if now is None else now
  expires_at = float(data.get("expires_at") or 0.0)
  used = bool(data.get("used"))
  remaining = max(0, int(round(expires_at - ts_now)))
  expired = ts_now > expires_at
  return {
    "active": (not used) and (not expired),
    "used": used,
    "expired": expired,
    "remaining": remaining,
    "lan_ip": str(data.get("lan_ip") or ""),
    "ts_ip": str(data.get("ts_ip") or ""),
    "ts_dns": str(data.get("ts_dns") or ""),
  }


def _check_rate_limit(client_ip: str, now: float) -> bool:
  cutoff = now - _RATE_LIMIT_WINDOW_S
  with _MEM_LOCK:
    _GLOBAL_FAILS[:] = [t for t in _GLOBAL_FAILS if t >= cutoff]
    if len(_GLOBAL_FAILS) >= _RATE_LIMIT_MAX_FAILS * 2:
      return False
    hist = [t for t in _FAIL_HISTORY.get(client_ip, []) if t >= cutoff]
    _FAIL_HISTORY[client_ip] = hist
    return len(hist) < _RATE_LIMIT_MAX_FAILS


def _record_failure(client_ip: str, now: float) -> None:
  cutoff = now - _RATE_LIMIT_WINDOW_S
  with _MEM_LOCK:
    _GLOBAL_FAILS[:] = [t for t in _GLOBAL_FAILS if t >= cutoff]
    _GLOBAL_FAILS.append(now)
    hist = [t for t in _FAIL_HISTORY.get(client_ip, []) if t >= cutoff]
    hist.append(now)
    _FAIL_HISTORY[client_ip] = hist


def reset_rate_limits() -> None:
  with _MEM_LOCK:
    _FAIL_HISTORY.clear()
    _GLOBAL_FAILS.clear()


def exchange_pairing_code(
  raw_code: object,
  client_ip: str = "unknown",
  pairing_path: str | None = None,
  key_path: str | None = None,
  now: float | None = None,
) -> tuple[int, dict[str, object]]:
  """Validate and atomically consume a one-time pairing code, returning Bearer API key."""
  ts_now = time.time() if now is None else now
  if not _check_rate_limit(client_ip, ts_now):
    return 429, {"ok": False, "error": "too many failed pairing attempts"}

  code = _normalize_pairing_code(raw_code)
  if len(code) < _CODE_LEN or len(code) > 128 or not all(ch.isalnum() or ch in "_-" for ch in code):
    _record_failure(client_ip, ts_now)
    return 401, {"ok": False, "error": "invalid pairing code"}

  path = pairing_path or _PAIRING_PATH
  lock_path = path + ".lock"
  provided_hash = _hash_code(code)

  fail_error: str | None = None
  with _FileLock(lock_path):
    data = _read_json(path)
    if not data:
      fail_error = "no active pairing session"
    else:
      stored_hash = str(data.get("code_hash") or "")
      expires_at = float(data.get("expires_at") or 0.0)
      used = bool(data.get("used"))

      if not stored_hash or not hmac.compare_digest(provided_hash, stored_hash):
        fail_error = "pairing code mismatch"
      elif used:
        fail_error = "pairing code already used"
      elif ts_now > expires_at:
        fail_error = "pairing code expired"
      else:
        # Mark consumed before returning key so replay is impossible
        data["used"] = True
        data["used_at"] = ts_now
        data["code_hash"] = ""
        _write_json_atomic(path, data)

  if fail_error is not None:
    _record_failure(client_ip, ts_now)
    return 401, {"ok": False, "error": fail_error}

  api_val = _ensure_device_api_key(key_path)
  return 200, {
    "ok": True,
    "api_key": api_val,
    "lan_ip": str(data.get("lan_ip") or detect_lan_ipv4()),
    "ts_ip": str(data.get("ts_ip") or ""),
    "ts_dns": str(data.get("ts_dns") or ""),
  }
