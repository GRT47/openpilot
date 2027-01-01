#!/usr/bin/env python3
"""Zero-dependency Jetson maintenance & optimization web server (default port 7011).

Designed to coexist with Carrot Jetson's signed runtime updates and `protected`
read-only root layout:
- Never remounts a read-only root filesystem writable.
- Never modifies `/opt/carrot-jetlink/current` or cooling fan settings.
- Exposes read-only boot/power/service telemetry, whitelisted optimization
  checks/actions (excluding fan controls), release-drift detection, and logs.
"""

from __future__ import annotations

import argparse
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse

_THIS_DIR = Path(__file__).resolve().parent
_JETLINK_DIR = _THIS_DIR.parent
_HTML_PATH = _THIS_DIR / "admin.html"

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 7011
_MIN_TOKEN_LEN = 24
_MAX_BODY_BYTES = 16 * 1024

_DATA_ROOT = Path(os.environ.get("JETSON_ADMIN_STATE_DIR", "/run/carrot-data/carrot-admin/state"))
_ROOT_FS = Path(os.environ.get("JETSON_ADMIN_SYSROOT", "/"))
_LAN_BYPASS_NETS = (
  ipaddress.ip_network("192.168.0.0/16"),
  ipaddress.ip_network("172.16.0.0/12"),
  ipaddress.ip_network("fe80::/10"),
)
_PROXY_HEADERS = (
  "Tailscale-Funnel-Request",
  "X-Forwarded-For",
  "Forwarded",
  "X-Real-Ip",
  "X-Forwarded-Host",
  "X-Forwarded-Proto",
)
_SERVICE_NAMES = (
  "carrot-jetlink.service",
  "carrot-jetlink-boot-display.service",
  "carrot-jetlink-performance-observer.service",
  "carrot-jetlink-update-apply.service",
  "carrot-jetlink-update-stage.timer",
  "nvpmodel.service",
)
_TOKEN_LOCK = threading.Lock()
_LOG_LOCK = threading.Lock()
_BLAME_RE = re.compile(r"^\s*([0-9.]+)(ms|s|min)(?:\s+([0-9.]+)(ms|s))?\s+(\S.*)$")


def _state_dir() -> Path:
  return _DATA_ROOT


def _token_path() -> Path:
  return _state_dir() / "admin_api_token"


def _baseline_path() -> Path:
  return _state_dir() / "baseline.json"


def _audit_log_path() -> Path:
  return _state_dir() / "maintenance_log.jsonl"


def _mask_token(tok: str) -> str:
  if not tok:
    return "-"
  if len(tok) < 12:
    return "*" * len(tok)
  return f"{tok[:4]}••••{tok[-4:]}"


def _atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
  fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
      f.write(text)
      f.flush()
      os.fsync(f.fileno())
    os.replace(str(tmp), str(path))
  except Exception:
    try:
      tmp.unlink(missing_ok=True)
    except OSError:
      pass
    raise
  try:
    os.chmod(str(path), mode)
  except OSError:
    pass


def _ensure_api_token() -> str:
  with _TOKEN_LOCK:
    p = _token_path()
    try:
      existing = p.read_text(encoding="utf-8").strip()
      if len(existing) >= _MIN_TOKEN_LEN:
        return existing
    except OSError:
      pass
    tok = secrets.token_urlsafe(32)
    _atomic_write_text(p, tok + "\n", 0o600)
    return tok


def _rotate_api_token() -> str:
  with _TOKEN_LOCK:
    tok = secrets.token_urlsafe(32)
    _atomic_write_text(_token_path(), tok + "\n", 0o600)
    return tok


def _append_audit(event: str, detail: dict) -> None:
  record = {
    "ts": int(time.time()),
    "event": event,
    "detail": detail,
  }
  line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
  with _LOG_LOCK:
    p = _audit_log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
      f.write(line)
      f.flush()


def _read_audit(limit: int = 40) -> list[dict]:
  p = _audit_log_path()
  if not p.is_file():
    return []
  try:
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
  except OSError:
    return []
  out = []
  for raw in reversed(lines[-max(1, min(limit, 200)):]):
    try:
      out.append(json.loads(raw))
    except ValueError:
      continue
  return out


def _run(cmd: list[str], timeout: float = 5.0) -> subprocess.CompletedProcess[str] | None:
  try:
    return subprocess.run(
      cmd,
      stdin=subprocess.DEVNULL,
      capture_output=True,
      text=True,
      timeout=timeout,
      check=False,
    )
  except (OSError, subprocess.SubprocessError):
    return None


def _read_text(path: Path, max_chars: int = 512) -> str:
  try:
    return path.read_text(encoding="utf-8", errors="replace").replace("\x00", "").strip()[:max_chars]
  except OSError:
    return ""


def _read_json(path: Path) -> dict | None:
  try:
    val = json.loads(path.read_text(encoding="utf-8"))
    return val if isinstance(val, dict) else None
  except (OSError, ValueError):
    return None


def _is_root_read_only(root: Path | None = None) -> bool:
  base = _ROOT_FS if root is None else root
  mounts = base / "proc" / "mounts"
  if mounts.is_file():
    try:
      for line in mounts.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[1] == "/":
          opts = set(parts[3].split(","))
          return "ro" in opts
    except OSError:
      pass
  try:
    st = os.statvfs(str(base))
    return bool(st.f_flag & getattr(os, "ST_RDONLY", 1))
  except OSError:
    return True


def _storage_info(root: Path | None = None) -> dict:
  base = _ROOT_FS if root is None else root
  marker = base / "etc" / "carrot-jetlink-protected.json"
  status = base / "run" / "carrot-storage.json"
  ro = _is_root_read_only(base)
  marker_data = _read_json(marker)
  status_data = _read_json(status)
  if marker_data is None:
    mode = "legacy-writable" if not ro else "read-only"
  else:
    mode = str((status_data or {}).get("state") or "protected")
  return {
    "storage_mode": mode,
    "root_read_only": ro,
    "protected_marker": marker_data,
    "storage_status": status_data,
    "state_dir": str(_state_dir()),
  }


def _parse_blame_ms(num: str, unit: str) -> float:
  val = float(num)
  if unit == "ms":
    return val
  if unit == "s":
    return val * 1000.0
  if unit == "min":
    return val * 60_000.0
  return val


def _boot_analysis() -> dict:
  summary = ""
  res = _run(["systemd-analyze", "time"], timeout=4.0)
  if res is not None and res.returncode == 0:
    summary = (res.stdout or "").strip().splitlines()[0][:200] if res.stdout.strip() else ""
  blame: list[dict] = []
  res_b = _run(["systemd-analyze", "blame", "--no-pager"], timeout=5.0)
  if res_b is not None and res_b.returncode == 0:
    for line in (res_b.stdout or "").splitlines()[:15]:
      m = _BLAME_RE.match(line)
      if not m:
        continue
      ms = _parse_blame_ms(m.group(1), m.group(2))
      if m.group(3) and m.group(4):
        ms += _parse_blame_ms(m.group(3), m.group(4))
      blame.append({"unit": m.group(5).strip(), "duration_ms": round(ms, 1), "raw": line.strip()[:120]})
  return {"summary": summary or "systemd-analyze unavailable", "blame": blame}


def _read_services() -> list[dict]:
  out = []
  for name in _SERVICE_NAMES:
    res = _run(["systemctl", "is-active", name], timeout=2.0)
    state = (res.stdout or "").strip() if res is not None else "unavailable"
    if not state:
      state = "unknown"
    out.append({"name": name, "state": state})
  return out


def _read_release_info(root: Path | None = None) -> dict:
  base = _ROOT_FS if root is None else root
  current = base / "opt" / "carrot-jetlink" / "current"
  target = ""
  try:
    if current.is_symlink():
      target = os.readlink(str(current))
    elif current.exists():
      target = str(current)
  except OSError:
    target = ""
  release_meta = {}
  for rel in ("release.json", "manifest.json", "host_release.json"):
    d = _read_json(current / rel)
    if d is not None:
      release_meta = {
        k: d.get(k) for k in ("source_commit", "version", "release_id", "format")
        if k in d
      }
      break
  return {
    "current_target": target,
    "meta": release_meta,
    "release_key": release_meta.get("source_commit") or release_meta.get("release_id") or target or "unknown",
  }


def _read_hardware_metrics(root: Path | None = None) -> dict:
  base = _ROOT_FS if root is None else root
  board = _read_text(base / "proc" / "device-tree" / "model", 140)
  l4t_full = _read_text(base / "etc" / "nv_tegra_release", 200)
  l4t = l4t_full.splitlines()[0] if l4t_full else ""
  uptime_s = None
  up_txt = _read_text(base / "proc" / "uptime", 64)
  if up_txt:
    try:
      uptime_s = round(float(up_txt.split()[0]), 1)
    except ValueError:
      pass

  gpu = []
  devfreq = base / "sys" / "class" / "devfreq"
  if devfreq.is_dir():
    for d in sorted(devfreq.iterdir()):
      if any(k in d.name for k in ("gpu", "ga10b", "gv11b")):
        try:
          cur_raw = (d / "cur_freq").read_bytes()
          max_raw = (d / "max_freq").read_bytes()
          if not cur_raw or not max_raw:
            continue
          cur = int(cur_raw.decode("ascii", "ignore").strip()) / 1e6
          mx = int(max_raw.decode("ascii", "ignore").strip()) / 1e6
          gpu.append({"device": d.name, "clock_mhz": round(cur, 1), "max_mhz": round(mx, 1)})
        except (OSError, ValueError, TypeError):
          continue

  thermals = []
  tdir = base / "sys" / "class" / "thermal"
  if tdir.is_dir():
    for z in sorted(tdir.glob("thermal_zone*")):
      try:
        type_raw = (z / "type").read_bytes()
        temp_raw = (z / "temp").read_bytes()
        if not type_raw or not temp_raw:
          continue
        ztype = type_raw.decode("utf-8", "replace").strip()
        temp_s = temp_raw.decode("ascii", "ignore").strip()
        if not temp_s:
          continue
        temp_c = int(temp_s) / 1000.0
        if -20 <= temp_c <= 150:
          thermals.append({"name": ztype, "temp_c": round(temp_c, 1)})
      except (OSError, ValueError, TypeError):
        continue

  mem = {}
  mi = _read_text(base / "proc" / "meminfo", 4096)
  for line in mi.splitlines():
    parts = line.split()
    if len(parts) >= 2 and parts[0] in ("MemTotal:", "MemAvailable:", "SwapTotal:", "SwapFree:"):
      try:
        mem[parts[0][:-1]] = int(parts[1])
      except ValueError:
        pass

  power_setup = _read_json(base / "run" / "carrot-jetlink-power.json") or {}
  return {
    "board": board or "unknown",
    "l4t": l4t or "unknown",
    "uptime_s": uptime_s,
    "gpu": gpu,
    "thermals": thermals,
    "memory_kb": mem,
    "power_setup": power_setup,
  }


def _inspect_utmp_delay(root: Path | None = None) -> dict:
  base = _ROOT_FS if root is None else root
  target = base / "etc" / "systemd" / "system" / "systemd-update-utmp.service.d" / "zz-carrot-no-timestamp-delay.conf"
  expected = "[Service]\nExecStartPre=\n"
  exists = target.is_file()
  applied = exists and _read_text(target, 256).strip() == expected.strip()
  ro = _is_root_read_only(base)
  return {
    "id": "utmp_delay",
    "title": "utmp 고정 2초 지연 제거",
    "description": "NVIDIA 기본 systemd-update-utmp.service의 ExecStartPre=/bin/sleep 2를 제거해 부팅을 약 2초 단축합니다.",
    "state": "applied" if applied else ("custom" if exists else "not_applied"),
    "can_apply": (not ro) and (base / "etc" / "nv_tegra_release").is_file() and (_JETLINK_DIR / "configure_utmp_delay.py").is_file(),
    "can_restore": (not ro) and applied and (_JETLINK_DIR / "configure_utmp_delay.py").is_file(),
    "blocked_reason": "읽기 전용(protected) 루트 파일시스템입니다." if ro else "",
    "path": str(target),
    "script": "tools/jetlink/configure_utmp_delay.py",
  }


def _inspect_fast_boot(root: Path | None = None) -> dict:
  base = _ROOT_FS if root is None else root
  extlinux = base / "boot" / "extlinux" / "extlinux.conf"
  xorg = base / "etc" / "systemd" / "system" / "carrot-jetlink-xorg.service.d" / "boot-order.conf"
  power = base / "etc" / "systemd" / "system" / "carrot-jetlink-performance.service.d" / "boot-order.conf"
  ext_txt = _read_text(extlinux, 8192)
  timeout_ok = bool(re.search(r"^TIMEOUT\s+10$", ext_txt, flags=re.MULTILINE))
  quiet_ok = any(l.lstrip().startswith("APPEND ") and "quiet" in l.split() for l in ext_txt.splitlines())
  xorg_ok = xorg.is_file()
  power_ok = power.is_file()
  ro = _is_root_read_only(base)
  all_ok = timeout_ok and quiet_ok and xorg_ok and power_ok
  some_ok = any((timeout_ok, quiet_ok, xorg_ok, power_ok))
  return {
    "id": "fast_boot",
    "title": "Fast Boot & 서비스 순서 최적화",
    "description": "extlinux 메뉴 대기 1초(TIMEOUT 10) + quiet 부팅, nvpmodel → performance → xorg 기동 순서를 적용합니다.",
    "state": "applied" if all_ok else ("partial" if some_ok else "not_applied"),
    "checks": {
      "extlinux_timeout_10": timeout_ok,
      "extlinux_quiet": quiet_ok,
      "xorg_boot_order": xorg_ok,
      "power_boot_order": power_ok,
    },
    "can_apply": (not ro) and extlinux.is_file() and (_JETLINK_DIR / "configure_fast_boot.py").is_file(),
    "can_restore": (not ro) and (base / "var" / "lib" / "carrot-jetlink" / "boot-config-before.json").is_file() and (_JETLINK_DIR / "configure_fast_boot.py").is_file(),
    "blocked_reason": "읽기 전용(protected) 루트 파일시스템입니다." if ro else "",
    "path": str(extlinux),
    "script": "tools/jetlink/configure_fast_boot.py",
  }


def _inspect_power_setup(root: Path | None = None) -> dict:
  base = _ROOT_FS if root is None else root
  ps = _read_json(base / "run" / "carrot-jetlink-power.json") or {}
  st = ps.get("state")
  return {
    "id": "power_setup",
    "title": "MAXN_SUPER 전력 프로필 (조회 전용)",
    "description": "부팅 시 MAXN_SUPER / jetson_clocks 적용 상태와 완료 시각을 확인합니다. (쿨링팬 제어 제외)",
    "state": "applied" if st == "ready" else (str(st) if st else "unknown"),
    "updated_s": round(float(ps["updated"]), 2) if isinstance(ps.get("updated"), (int, float)) else None,
    "selected": ps.get("selected"),
    "can_apply": False,
    "can_restore": False,
    "blocked_reason": "부팅 런타임(power_setup.py)이 자동 관리하는 항목입니다.",
    "path": "/run/carrot-jetlink-power.json",
    "script": "tools/jetlink/power_setup.py",
  }


def _collect_optimizations(root: Path | None = None) -> list[dict]:
  # Intentionally excludes all cooling fan / pwm-fan / nvfancontrol items.
  return [
    _inspect_utmp_delay(root),
    _inspect_fast_boot(root),
    _inspect_power_setup(root),
  ]


def _compute_drift(release: dict, opts: list[dict]) -> dict:
  baseline = _read_json(_baseline_path())
  if baseline is None:
    return {
      "has_baseline": False,
      "release_changed": False,
      "drifted_items": [],
      "baseline": None,
    }
  base_rel = baseline.get("release_key")
  cur_rel = release.get("release_key")
  base_states = baseline.get("optimizations") or {}
  drifted = []
  for item in opts:
    oid = item["id"]
    if oid in base_states and base_states[oid] != item["state"]:
      drifted.append({"id": oid, "expected": base_states[oid], "actual": item["state"]})
  return {
    "has_baseline": True,
    "release_changed": bool(base_rel and cur_rel and base_rel != cur_rel),
    "baseline_release": base_rel,
    "current_release": cur_rel,
    "drifted_items": drifted,
    "saved_at": baseline.get("saved_at"),
  }


def _save_baseline(root: Path | None = None) -> dict:
  rel = _read_release_info(root)
  opts = _collect_optimizations(root)
  payload = {
    "saved_at": int(time.time()),
    "release_key": rel["release_key"],
    "release_meta": rel["meta"],
    "optimizations": {item["id"]: item["state"] for item in opts},
  }
  _atomic_write_text(_baseline_path(), json.dumps(payload, ensure_ascii=False, indent=2) + "\n", 0o600)
  _append_audit("baseline_saved", {"release_key": rel["release_key"], "optimizations": payload["optimizations"]})
  return payload


def _run_opt_action(opt_id: str, restore: bool = False) -> tuple[int, dict]:
  script_map = {
    "utmp_delay": _JETLINK_DIR / "configure_utmp_delay.py",
    "fast_boot": _JETLINK_DIR / "configure_fast_boot.py",
  }
  if opt_id not in script_map:
    return 400, {"ok": False, "error": f"unsupported optimization id: {opt_id}"}
  if _is_root_read_only():
    msg = "읽기 전용(protected) 루트 파일시스템이므로 런타임에서 직접 수정할 수 없습니다."
    _append_audit("opt_blocked_ro", {"id": opt_id, "restore": restore})
    return 409, {"ok": False, "code": "blocked_read_only", "error": msg}
  script = script_map[opt_id]
  if not script.is_file():
    return 404, {"ok": False, "error": f"script not found: {script.name}"}
  cmd = [sys.executable, str(script)]
  if restore:
    cmd.append("--restore")
  if hasattr(os, "geteuid") and os.geteuid() != 0:
    cmd = ["sudo", "-n", *cmd]
  res = _run(cmd, timeout=20.0)
  if res is None:
    return 500, {"ok": False, "error": "failed executing optimization script"}
  ok = res.returncode == 0
  detail = {
    "id": opt_id,
    "restore": restore,
    "ok": ok,
    "returncode": res.returncode,
    "stdout": (res.stdout or "")[-400:],
    "stderr": (res.stderr or "")[-400:],
  }
  _append_audit("opt_restore" if restore else "opt_apply", detail)
  return (200 if ok else 500), {**detail, "optimizations": _collect_optimizations()}


def _read_service_logs(lines: int = 80) -> str:
  n = max(10, min(int(lines), 300))
  res = _run([
    "journalctl", "--no-pager", "-n", str(n),
    "-u", "carrot-jetlink.service",
    "-u", "carrot-jetlink-update-apply.service",
    "-u", "carrot-jetlink-update-stage.service",
    "-u", "carrot-jetlink-performance-observer.service",
  ], timeout=5.0)
  if res is None or res.returncode != 0:
    return "journalctl unavailable"
  return (res.stdout or "")[-32_000:]


def _read_reality_view_aux_status() -> dict:
  data = _read_json(_state_dir() / "reality_view_aux_status.json")
  if not isinstance(data, dict):
    return {"state": "not_running"}
  return data


def build_status_payload() -> dict:
  storage = _storage_info()
  release = _read_release_info()
  opts = _collect_optimizations()
  return {
    "ok": True,
    "port": DEFAULT_PORT,
    "fan_control_enabled": False,
    "storage": storage,
    "hardware": _read_hardware_metrics(),
    "boot": _boot_analysis(),
    "services": _read_services(),
    "release": release,
    "optimizations": opts,
    "drift": _compute_drift(release, opts),
    "reality_view_aux": _read_reality_view_aux_status(),
  }


class JetsonAdminHandler(BaseHTTPRequestHandler):
  server_version = "JetsonAdmin/1.0"

  def log_message(self, _format: str, *_args) -> None:
    return

  def _send_json(self, payload: dict, status: int = 200, extra_headers: dict[str, str] | None = None) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    self.send_response(status)
    self.send_header("Content-Type", "application/json; charset=utf-8")
    self.send_header("Content-Length", str(len(body)))
    self.send_header("Cache-Control", "no-store")
    if extra_headers:
      for k, v in extra_headers.items():
        self.send_header(k, v)
    self.end_headers()
    self.wfile.write(body)

  def _send_html(self) -> None:
    if not _HTML_PATH.is_file():
      self.send_error(404, "admin.html not found")
      return
    body = _HTML_PATH.read_bytes()
    self.send_response(200)
    self.send_header("Content-Type", "text/html; charset=utf-8")
    self.send_header("Content-Length", str(len(body)))
    self.send_header("Cache-Control", "no-store")
    self.end_headers()
    self.wfile.write(body)

  def _is_direct_lan_request(self) -> bool:
    for hdr in _PROXY_HEADERS:
      if self.headers.get(hdr):
        return False
    host_hdr = (self.headers.get("Host") or "").strip().lower()
    host_only = host_hdr[1:].split("]", 1)[0] if host_hdr.startswith("[") else host_hdr.split(":", 1)[0]
    if host_only.endswith(".ts.net"):
      return False
    origin_hdr = (self.headers.get("Origin") or "").strip()
    if origin_hdr and urllib.parse.urlsplit(origin_hdr).netloc.lower() != host_hdr:
      return False
    raw_ip = self.client_address[0] if self.client_address else ""
    try:
      ip = ipaddress.ip_address(raw_ip)
    except ValueError:
      return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
      ip = ip.ipv4_mapped
    return any(ip in net for net in _LAN_BYPASS_NETS)

  def _require_auth(self, lan_only: bool = False) -> bool:
    is_lan = self._is_direct_lan_request()
    if is_lan:
      return True
    if lan_only:
      self._send_json({"ok": False, "error": "direct LAN access required"}, status=403)
      return False
    expected = _ensure_api_token()
    auth = self.headers.get("Authorization", "")
    parts = auth.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
      self._send_json({"ok": False, "error": "unauthorized"}, status=401, extra_headers={"WWW-Authenticate": "Bearer"})
      return False
    provided = parts[1].strip()
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
      self._send_json({"ok": False, "error": "unauthorized"}, status=401, extra_headers={"WWW-Authenticate": "Bearer"})
      return False
    return True

  def _read_json_body(self) -> dict | None:
    try:
      length = int(self.headers.get("Content-Length", "0"))
    except ValueError:
      self._send_json({"ok": False, "error": "invalid Content-Length"}, status=400)
      return None
    if length < 0 or length > _MAX_BODY_BYTES:
      self._send_json({"ok": False, "error": "request body too large"}, status=413)
      return None
    if length == 0:
      return {}
    try:
      data = json.loads(self.rfile.read(length).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
      self._send_json({"ok": False, "error": "invalid JSON"}, status=400)
      return None
    if not isinstance(data, dict):
      self._send_json({"ok": False, "error": "JSON object required"}, status=400)
      return None
    return data

  def do_GET(self) -> None:
    parsed = urllib.parse.urlsplit(self.path)
    path = parsed.path
    if path in ("/", "/admin", "/index.html"):
      self._send_html()
      return
    if path == "/api/health":
      self._send_json({"ok": True, "service": "jetson-admin", "port": DEFAULT_PORT})
      return
    if path == "/api/token":
      if not self._require_auth(lan_only=True):
        return
      tok = _ensure_api_token()
      self._send_json({"ok": True, "token": tok, "masked": _mask_token(tok), "path": str(_token_path())})
      return
    if not path.startswith("/api/"):
      self.send_error(404)
      return
    if not self._require_auth():
      return
    if path == "/api/status":
      self._send_json(build_status_payload())
      return
    if path == "/api/optimizations":
      rel = _read_release_info()
      opts = _collect_optimizations()
      self._send_json({"ok": True, "optimizations": opts, "drift": _compute_drift(rel, opts)})
      return
    if path == "/api/logs":
      qs = urllib.parse.parse_qs(parsed.query)
      try:
        n = int(qs.get("lines", ["80"])[0])
      except ValueError:
        n = 80
      self._send_json({"ok": True, "journal": _read_service_logs(n), "audit": _read_audit(60)})
      return
    self._send_json({"ok": False, "error": "not found"}, status=404)

  def do_POST(self) -> None:
    path = urllib.parse.urlsplit(self.path).path
    if path == "/api/token/rotate":
      if not self._require_auth(lan_only=True):
        return
      tok = _rotate_api_token()
      _append_audit("token_rotated", {"masked": _mask_token(tok)})
      self._send_json({"ok": True, "token": tok, "masked": _mask_token(tok)})
      return
    if not path.startswith("/api/"):
      self.send_error(404)
      return
    if not self._require_auth():
      return
    body = self._read_json_body()
    if body is None:
      return
    if path == "/api/optimizations/apply":
      opt_id = str(body.get("id") or "").strip()
      code, payload = _run_opt_action(opt_id, restore=False)
      self._send_json(payload, status=code)
      return
    if path == "/api/optimizations/restore":
      opt_id = str(body.get("id") or "").strip()
      code, payload = _run_opt_action(opt_id, restore=True)
      self._send_json(payload, status=code)
      return
    if path == "/api/baseline/save":
      self._send_json({"ok": True, "baseline": _save_baseline()})
      return
    self._send_json({"ok": False, "error": "not found"}, status=404)


def main() -> None:
  parser = argparse.ArgumentParser(description="Jetson :7011 maintenance & optimization server")
  parser.add_argument("--host", default=os.environ.get("JETSON_ADMIN_HOST", DEFAULT_HOST))
  parser.add_argument("--port", type=int, default=int(os.environ.get("JETSON_ADMIN_PORT", str(DEFAULT_PORT))))
  args = parser.parse_args()
  _ensure_api_token()
  server = ThreadingHTTPServer((args.host, args.port), JetsonAdminHandler)
  print(f"[jetson-admin] listening on http://{args.host}:{args.port} (state={_state_dir()}, fan_control=excluded)", flush=True)
  try:
    server.serve_forever()
  except KeyboardInterrupt:
    pass
  finally:
    server.server_close()


if __name__ == "__main__":
  main()
