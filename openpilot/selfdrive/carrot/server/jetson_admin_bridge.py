#!/usr/bin/env python3
"""Jetson telemetry, SSH key/setup.json generator, SSH probe, and :7011 deployer for GRT Config.

Security notes:
- Private keys are stored strictly at `<state_dir>/jetson_ssh/id_jetson` (0600) and
  are NEVER returned over HTTP or logged.
- Only single-line OpenSSH public keys (no options/newlines) are accepted for setup.json.
- SSH targets are restricted to private, link-local, or Tailscale CGNAT IP addresses.
- Protected Jetson images require placing `setup.json` onto `CARROTSETUP` once manually;
  this module does NOT attempt to bypass that boundary over USB.
"""

from __future__ import annotations

import base64
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.request

_THIS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _THIS_DIR.parents[3]
_JETLINK_DIR = _REPO_ROOT / "tools" / "jetlink"
_ADMIN_DIR = _JETLINK_DIR / "admin"

_JETLINK_STATUS_PATH = Path(os.environ.get("CARROT_JETLINK_STATUS_PATH", "/dev/shm/carrot-jetlink.json"))
_SSH_DIR = Path(os.environ.get("CARROT_DATA_DIR", "/data/carrot")) / "state" / "jetson_ssh"
_JETSON_USER = "jetlink"
_JETSON_ADMIN_PORT = 7011

_ALLOWED_KEY_TYPES = (
  "ssh-ed25519",
  "ecdsa-sha2-nistp256",
  "ecdsa-sha2-nistp384",
  "ecdsa-sha2-nistp521",
  "ssh-rsa",
)
_HOSTNAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9-]{0,62}$")
_ALLOWED_IP_NETS = (
  ipaddress.ip_network("192.168.0.0/16"),
  ipaddress.ip_network("172.16.0.0/12"),
  ipaddress.ip_network("10.0.0.0/8"),
  ipaddress.ip_network("100.64.0.0/10"),
  ipaddress.ip_network("fe80::/10"),
)
_DEPLOY_FILES = (
  ("admin/admin_server.py", _ADMIN_DIR / "admin_server.py"),
  ("admin/admin.html", _ADMIN_DIR / "admin.html"),
  ("admin/install_admin.sh", _ADMIN_DIR / "install_admin.sh"),
  ("configure_fast_boot.py", _JETLINK_DIR / "configure_fast_boot.py"),
  ("configure_utmp_delay.py", _JETLINK_DIR / "configure_utmp_delay.py"),
  ("power_setup.py", _JETLINK_DIR / "power_setup.py"),
  ("reality_view_aux.py", _JETLINK_DIR / "reality_view_aux.py"),
)


def _key_path() -> Path:
  return _SSH_DIR / "id_jetson"


def _pub_path() -> Path:
  return _SSH_DIR / "id_jetson.pub"


def _custom_pub_path() -> Path:
  return _SSH_DIR / "custom_public_key.pub"


def _known_hosts_path() -> Path:
  return _SSH_DIR / "known_hosts"


def _auto_deploy_config_path() -> Path:
  return _SSH_DIR / "auto_deploy.json"


_AUTO_LOCK = threading.Lock()
_SSH_OP_LOCK = threading.Lock()
_AUTO_STOP = threading.Event()
_AUTO_WAKE = threading.Event()
_AUTO_THREAD: threading.Thread | None = None
_AUTO_STATE: dict = {
  "phase": "idle",
  "last_check_at": 0.0,
  "last_deploy_at": 0.0,
  "last_ip": "",
  "last_error": "",
  "last_notice": "",
  "fail_count": 0,
  "next_retry_mono": 0.0,
  "last_ip_seen": "",
  "last_jetlink_state": "",
  "force_next": False,
}


def _load_auto_config() -> dict:
  p = _auto_deploy_config_path()
  if not p.is_file():
    return {"enabled": True, "last_mac": "", "last_ip": ""}
  try:
    data = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(data, dict):
      return {
        "enabled": bool(data.get("enabled", True)),
        "last_mac": str(data.get("last_mac") or "").strip().lower(),
        "last_ip": str(data.get("last_ip") or "").strip(),
      }
  except (OSError, ValueError):
    pass
  return {"enabled": True, "last_mac": "", "last_ip": ""}


def _save_auto_config(
  *,
  enabled: bool | None = None,
  last_mac: str | None = None,
  last_ip: str | None = None,
) -> dict:
  cur = _load_auto_config()
  if enabled is not None:
    cur["enabled"] = bool(enabled)
  if last_mac is not None:
    mac_clean = last_mac.strip().lower()
    if re.fullmatch(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}", mac_clean):
      cur["last_mac"] = mac_clean
  if last_ip is not None:
    try:
      cur["last_ip"] = validate_jetson_ip(last_ip)
    except ValueError:
      pass
  _SSH_DIR.mkdir(parents=True, exist_ok=True)
  try:
    os.chmod(str(_SSH_DIR), 0o700)
  except OSError:
    pass
  p = _auto_deploy_config_path()
  tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}")
  tmp.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")
  os.chmod(str(tmp), 0o600)
  os.replace(str(tmp), str(p))
  return cur


def is_auto_deploy_enabled() -> bool:
  return bool(_load_auto_config()["enabled"])


def _write_auto_deploy_enabled(enabled: bool) -> None:
  _save_auto_config(enabled=bool(enabled))


_NEIGH_BAD_STATES = frozenset({"FAILED", "INCOMPLETE"})
_MAC_RE = re.compile(r"^[0-9a-f]{2}(?::[0-9a-f]{2}){5}$")


def _read_ip_neigh() -> list[dict]:
  try:
    res = _run(["ip", "neigh"], timeout=2.0)
  except (OSError, subprocess.SubprocessError):
    return []
  if res.returncode != 0:
    return []
  entries: list[dict] = []
  text = (res.stdout or b"").decode("utf-8", "replace")
  for line in text.splitlines():
    parts = line.split()
    if len(parts) < 3:
      continue
    raw_ip = parts[0]
    try:
      ip = validate_jetson_ip(raw_ip)
    except ValueError:
      continue
    if ":" in ip:
      continue  # Prefer IPv4 endpoints for HTTP/SSH probes
    iface = ""
    mac = ""
    state = parts[-1].upper()
    if state in _NEIGH_BAD_STATES:
      continue
    for i in range(1, len(parts) - 1):
      if parts[i] == "dev":
        iface = parts[i + 1]
      elif parts[i] == "lladdr":
        cand_mac = parts[i + 1].lower()
        if _MAC_RE.match(cand_mac):
          mac = cand_mac
    entries.append({"ip": ip, "iface": iface, "mac": mac, "state": state})
  return entries


def discover_jetson_candidates(summary: dict | None = None) -> list[dict]:
  """Discover reachable Jetson IPv4 endpoints without hardcoding any network.

  Priority:
  1) `carrot_health.addresses` from USB telemetry
  2) `ip neigh` LAN entries matching Jetson's MAC (from `wljetson0`, telemetry, or persisted `last_mac`)
  3) `ip neigh` entries on `wljetson0` (comma direct AP, works on any external Wi-Fi)
  4) Persisted `last_ip` fallback (only when nothing else is visible)
  """
  if summary is None:
    summary = read_jetlink_summary()
  cfg = _load_auto_config()
  neigh = _read_ip_neigh()
  ip_to_mac = {e["ip"]: e["mac"] for e in neigh if e.get("mac")}

  known_macs: set[str] = set()
  if cfg.get("last_mac"):
    known_macs.add(cfg["last_mac"])
  for e in neigh:
    if e.get("iface") == "wljetson0" and e.get("mac"):
      known_macs.add(e["mac"])

  candidates: list[dict] = []
  seen_ips: set[str] = set()

  def _add(ip: str, source: str, iface: str = "", mac: str = "") -> None:
    try:
      clean_ip = validate_jetson_ip(ip)
    except ValueError:
      return
    if clean_ip in seen_ips:
      return
    seen_ips.add(clean_ip)
    resolved_mac = (mac or ip_to_mac.get(clean_ip) or "").lower()
    if resolved_mac and _MAC_RE.match(resolved_mac):
      known_macs.add(resolved_mac)
    candidates.append({
      "ip": clean_ip,
      "source": source,
      "iface": iface,
      "mac": resolved_mac,
    })

  # 1) USB telemetry addresses
  for item in summary.get("addresses") or []:
    _add(str(item.get("address") or ""), "telemetry", str(item.get("interface") or ""))

  # 2) LAN neighbors matching Jetson MAC (PC-reachable ahead of wljetson0)
  for e in neigh:
    if e.get("iface") != "wljetson0" and e.get("mac") and e["mac"] in known_macs:
      _add(e["ip"], "neigh_mac", e.get("iface") or "", e["mac"])

  # 3) Direct Jetson AP interface neighbors
  for e in neigh:
    if e.get("iface") == "wljetson0":
      _add(e["ip"], "wljetson0", "wljetson0", e.get("mac") or "")

  # 4) Persisted last known IP only as final fallback
  if not candidates and cfg.get("last_ip"):
    _add(cfg["last_ip"], "last_ip", "", cfg.get("last_mac") or "")

  return candidates


def get_auto_deploy_state() -> dict:
  enabled = is_auto_deploy_enabled()
  with _AUTO_LOCK:
    phase = _AUTO_STATE["phase"] if enabled else "disabled"
    return {
      "enabled": enabled,
      "phase": phase,
      "last_check_at": round(float(_AUTO_STATE["last_check_at"]), 1),
      "last_deploy_at": round(float(_AUTO_STATE["last_deploy_at"]), 1),
      "last_ip": str(_AUTO_STATE["last_ip"]),
      "last_error": str(_AUTO_STATE["last_error"]),
      "last_notice": str(_AUTO_STATE["last_notice"]),
      "fail_count": int(_AUTO_STATE["fail_count"]),
    }


def trigger_auto_deploy_now() -> dict:
  with _AUTO_LOCK:
    _AUTO_STATE["fail_count"] = 0
    _AUTO_STATE["next_retry_mono"] = 0.0
    _AUTO_STATE["force_next"] = True
  _AUTO_WAKE.set()
  return get_auto_deploy_state()


def set_auto_deploy_enabled(enabled: bool) -> tuple[int, dict]:
  try:
    _write_auto_deploy_enabled(bool(enabled))
  except OSError as exc:
    return 500, {"ok": False, "error": f"자동 배포 설정 저장 실패: {exc}"}
  with _AUTO_LOCK:
    if enabled:
      _AUTO_STATE["fail_count"] = 0
      _AUTO_STATE["next_retry_mono"] = 0.0
      _AUTO_STATE["force_next"] = True
      _AUTO_STATE["last_notice"] = "자동 감지/설치 대기 중"
      if _AUTO_STATE["phase"] == "disabled":
        _AUTO_STATE["phase"] = "idle"
    else:
      _AUTO_STATE["phase"] = "disabled"
      _AUTO_STATE["last_notice"] = "자동 감지/설치 꺼짐"
  _AUTO_WAKE.set()
  return 200, {"ok": True, "auto_deploy": get_auto_deploy_state()}


def _run(
  cmd: list[str],
  *,
  stdin_bytes: bytes | None = None,
  timeout: float = 10.0,
) -> subprocess.CompletedProcess[bytes]:
  return subprocess.run(
    cmd,
    input=stdin_bytes if stdin_bytes is not None else b"",
    capture_output=True,
    timeout=timeout,
    check=False,
  )


def validate_public_key(raw: str) -> str:
  text = (raw or "").strip()
  if not text or "\n" in text or "\r" in text or "\x00" in text:
    raise ValueError("공개키는 옵션 없는 단일 줄 OpenSSH 형식이어야 합니다.")
  parts = text.split()
  if len(parts) < 2 or parts[0] not in _ALLOWED_KEY_TYPES:
    raise ValueError("지원하지 않는 SSH 공개키 형식입니다 (ssh-ed25519 권장).")
  try:
    decoded = base64.b64decode(parts[1].encode("ascii"), validate=True)
  except Exception as exc:
    raise ValueError("공개키 본문(base64)이 올바르지 않습니다.") from exc
  if len(decoded) < 16 or len(text) > 4096:
    raise ValueError("공개키 길이가 올바르지 않습니다.")
  if len(parts) > 3:
    comment = " ".join(parts[2:])
    return f"{parts[0]} {parts[1]} {comment}"
  return text


def validate_jetson_ip(raw: str) -> str:
  text = (raw or "").strip()
  if not text or text.startswith("-"):
    raise ValueError("유효한 Jetson 내부망 IP를 입력해 주세요.")
  try:
    ip = ipaddress.ip_address(text)
  except ValueError as exc:
    raise ValueError("유효한 IP 주소 형식이 아닙니다.") from exc
  if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
    ip = ip.ipv4_mapped
  if not any(ip in net for net in _ALLOWED_IP_NETS):
    raise ValueError("로컬망/USB/Tailscale IP만 허용됩니다.")
  return str(ip)


def validate_hostname(raw: str) -> str:
  text = (raw or "").strip()
  if not text:
    return ""
  if not _HOSTNAME_RE.match(text):
    raise ValueError("호스트명은 영문/숫자/하이픈(최대 63자)만 가능합니다.")
  return text


def _fingerprint(path: Path) -> str:
  if not path.is_file():
    return ""
  try:
    res = _run(["ssh-keygen", "-lf", str(path)], timeout=4.0)
    if res.returncode == 0:
      return (res.stdout or b"").decode("utf-8", "replace").strip().splitlines()[0][:180]
  except (OSError, subprocess.SubprocessError, IndexError):
    pass
  return ""


def get_ssh_key_info() -> dict:
  gen_exists = _key_path().is_file() and _pub_path().is_file()
  gen_pub = ""
  if gen_exists:
    try:
      gen_pub = _pub_path().read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
      gen_exists = False
  custom_pub = ""
  if _custom_pub_path().is_file():
    try:
      custom_pub = _custom_pub_path().read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
      custom_pub = ""
  return {
    "generated": {
      "exists": bool(gen_exists and gen_pub),
      "public_key": gen_pub,
      "fingerprint": _fingerprint(_pub_path()) if gen_exists else "",
    },
    "custom": {
      "exists": bool(custom_pub),
      "public_key": custom_pub,
      "fingerprint": _fingerprint(_custom_pub_path()) if custom_pub else "",
    },
    "key_dir": str(_SSH_DIR),
    "user": _JETSON_USER,
  }


def generate_ssh_key(overwrite: bool = False) -> tuple[int, dict]:
  _SSH_DIR.mkdir(parents=True, exist_ok=True)
  try:
    os.chmod(str(_SSH_DIR), 0o700)
  except OSError:
    pass
  kp = _key_path()
  pp = _pub_path()
  if kp.exists() or pp.exists():
    if not overwrite:
      return 200, {"ok": True, "created": False, "notice": "이미 발급된 Jetson SSH 키를 유지했습니다.", **get_ssh_key_info()}
    kp.unlink(missing_ok=True)
    pp.unlink(missing_ok=True)
  try:
    res = _run([
      "ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "carrot-grt-jetson", "-f", str(kp),
    ], timeout=10.0)
  except (OSError, subprocess.SubprocessError) as exc:
    return 500, {"ok": False, "error": f"ssh-keygen 실행 실패: {exc}"}
  if res.returncode != 0 or not pp.is_file():
    err = (res.stderr or res.stdout or b"").decode("utf-8", "replace").strip()
    return 500, {"ok": False, "error": err or "SSH 키 생성에 실패했습니다."}
  try:
    os.chmod(str(kp), 0o600)
    os.chmod(str(pp), 0o644)
  except OSError:
    pass
  trigger_auto_deploy_now()
  return 200, {"ok": True, "created": True, "notice": "새 Jetson SSH 키를 발급했습니다.", **get_ssh_key_info()}


def save_custom_public_key(raw: str) -> tuple[int, dict]:
  if not (raw or "").strip():
    _custom_pub_path().unlink(missing_ok=True)
    return 200, {"ok": True, "notice": "외부 공개키를 지웠습니다.", **get_ssh_key_info()}
  try:
    clean = validate_public_key(raw)
  except ValueError as exc:
    return 400, {"ok": False, "error": str(exc)}
  _SSH_DIR.mkdir(parents=True, exist_ok=True)
  try:
    os.chmod(str(_SSH_DIR), 0o700)
  except OSError:
    pass
  tmp = _custom_pub_path().with_name(f"{_custom_pub_path().name}.tmp.{os.getpid()}")
  tmp.write_text(clean + "\n", encoding="utf-8")
  os.chmod(str(tmp), 0o644)
  os.replace(str(tmp), str(_custom_pub_path()))
  return 200, {"ok": True, "notice": "외부 공개키를 저장했습니다.", **get_ssh_key_info()}


def build_setup_json_bytes(source: str = "generated", hostname: str = "") -> tuple[int, bytes | dict]:
  if source == "custom":
    p = _custom_pub_path()
  elif source == "generated":
    p = _pub_path()
  else:
    return 400, {"ok": False, "error": "source는 generated 또는 custom이어야 합니다."}
  if not p.is_file():
    return 404, {"ok": False, "error": "선택한 공개키가 없습니다. 먼저 키를 발급하거나 등록해 주세요."}
  try:
    pub = validate_public_key(p.read_text(encoding="utf-8", errors="replace"))
    clean_host = validate_hostname(hostname)
  except (OSError, ValueError) as exc:
    return 400, {"ok": False, "error": str(exc)}
  payload: dict[str, object] = {"ssh_public_keys": [pub]}
  if clean_host:
    payload["hostname"] = clean_host
  return 200, (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _probe_admin_http(ip: str, timeout_s: float = 1.2) -> dict:
  url = f"http://{ip}:{_JETSON_ADMIN_PORT}/api/health"
  req = urllib.request.Request(url, method="GET")
  try:
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
      body = json.loads(resp.read().decode("utf-8", errors="replace"))
      return {
        "reachable": 200 <= resp.status < 300 and bool(body.get("ok")),
        "http_status": int(resp.status),
        "url": f"http://{ip}:{_JETSON_ADMIN_PORT}/",
      }
  except urllib.error.HTTPError as exc:
    return {"reachable": False, "http_status": int(exc.code), "url": f"http://{ip}:{_JETSON_ADMIN_PORT}/"}
  except Exception as exc:
    return {"reachable": False, "http_status": 0, "url": f"http://{ip}:{_JETSON_ADMIN_PORT}/", "error": type(exc).__name__}


def read_jetlink_summary() -> dict:
  try:
    raw = json.loads(_JETLINK_STATUS_PATH.read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return {"present": False, "state": "unavailable", "addresses": []}
  peer = raw.get("peer") or {}
  telem = peer.get("telemetry") or {}
  health = telem.get("carrot_health") or {}
  perf = health.get("performance") or {}
  power_setup = perf.get("power_setup") or {}
  addrs = health.get("addresses")
  if not isinstance(addrs, list):
    addrs = []
  clean_addrs = [
    {"interface": str(a.get("interface", "")), "address": str(a.get("address", ""))}
    for a in addrs
    if isinstance(a, dict) and a.get("address")
  ]
  return {
    "present": True,
    "state": raw.get("state") or "unknown",
    "configured_transport": raw.get("configured_transport") or "",
    "transport": raw.get("transport") or "",
    "protocol": peer.get("protocol"),
    "model": raw.get("model") or "",
    "engine_state": peer.get("engine_state") or "",
    "temp_c": health.get("temp_c") if health.get("temp_c") is not None else telem.get("temp_c"),
    "power_w": telem.get("power_w"),
    "gpu_clock_mhz": telem.get("gpu_clock_mhz"),
    "storage_mode": health.get("storage_mode") or "",
    "power_setup_state": power_setup.get("state") or "",
    "power_setup_updated_s": round(float(power_setup["updated"]), 2) if isinstance(power_setup.get("updated"), (int, float)) else None,
    "addresses": clean_addrs,
    "updated_mono": round(float(raw["updated"]), 2) if isinstance(raw.get("updated"), (int, float)) else None,
  }


def _pick_primary_ip(summary: dict, candidates: list[dict] | None = None) -> str:
  cands = discover_jetson_candidates(summary) if candidates is None else candidates
  return cands[0]["ip"] if cands else ""


def get_status(check_admin: bool = True) -> dict:
  summary = read_jetlink_summary()
  ssh_info = get_ssh_key_info()
  candidates = discover_jetson_candidates(summary)
  primary_ip = _pick_primary_ip(summary, candidates)
  admin_info = {
    "reachable": False,
    "http_status": 0,
    "url": f"http://{primary_ip}:{_JETSON_ADMIN_PORT}/" if primary_ip else "",
  }
  if check_admin and candidates:
    for cand in candidates[:3]:
      probe = _probe_admin_http(cand["ip"], timeout_s=0.9)
      if probe.get("reachable"):
        admin_info = probe
        primary_ip = cand["ip"]
        break
      if cand["ip"] == primary_ip:
        admin_info = probe
  return {
    "ok": True,
    "jetlink": summary,
    "ssh": ssh_info,
    "primary_ip": primary_ip,
    "candidates": candidates,
    "admin": admin_info,
    "admin_port": _JETSON_ADMIN_PORT,
    "auto_deploy": get_auto_deploy_state(),
    "fan_control_excluded": True,
  }


def _ssh_base_args(ip: str, timeout_s: int = 5) -> list[str]:
  _SSH_DIR.mkdir(parents=True, exist_ok=True)
  return [
    "ssh",
    "-i", str(_key_path()),
    "-o", "BatchMode=yes",
    "-o", "IdentitiesOnly=yes",
    "-o", f"ConnectTimeout={int(timeout_s)}",
    "-o", "StrictHostKeyChecking=accept-new",
    "-o", f"UserKnownHostsFile={_known_hosts_path()}",
    f"{_JETSON_USER}@{ip}",
  ]


def _test_ssh_connection_unlocked(raw_ip: str) -> tuple[int, dict]:
  try:
    ip = validate_jetson_ip(raw_ip)
  except ValueError as exc:
    return 400, {"ok": False, "error": str(exc)}
  if not _key_path().is_file():
    return 400, {"ok": False, "error": "먼저 GRT Config에서 Jetson SSH 키를 발급해 주세요."}
  probe_cmd = "echo HOST=$(hostname); echo L4T=$(head -n1 /etc/nv_tegra_release 2>/dev/null || echo unknown); echo UPTIME=$(cut -d' ' -f1 /proc/uptime 2>/dev/null || echo 0)"
  try:
    res = _run([*_ssh_base_args(ip, 4), probe_cmd], timeout=10.0)
  except (OSError, subprocess.SubprocessError) as exc:
    return 500, {"ok": False, "error": f"SSH 실행 오류: {exc}"}
  stdout = (res.stdout or b"").decode("utf-8", "replace").strip()
  stderr = (res.stderr or b"").decode("utf-8", "replace").strip()
  if res.returncode != 0:
    return 200, {
      "ok": False,
      "connected": False,
      "ip": ip,
      "error": stderr[:300] or "SSH 접속 실패 (setup.json 공개키 등록 및 Jetson 재부팅 여부를 확인해 주세요.)",
    }
  kv: dict[str, str] = {}
  for line in stdout.splitlines():
    if "=" in line:
      k, v = line.split("=", 1)
      kv[k.strip()] = v.strip()
  return 200, {
    "ok": True,
    "connected": True,
    "ip": ip,
    "info": kv,
    "admin": _probe_admin_http(ip),
  }


def test_ssh_connection(raw_ip: str) -> tuple[int, dict]:
  with _SSH_OP_LOCK:
    return _test_ssh_connection_unlocked(raw_ip)


def _build_deploy_tar() -> bytes:
  buf = io.BytesIO()
  with tarfile.open(fileobj=buf, mode="w") as tf:
    for arcname, src in _DEPLOY_FILES:
      if not src.is_file():
        raise FileNotFoundError(f"배포 파일 없음: {src}")
      data = src.read_bytes()
      info = tarfile.TarInfo(name=arcname)
      info.size = len(data)
      info.mode = 0o755 if arcname.endswith(".sh") or arcname.endswith("admin_server.py") else 0o644
      tf.addfile(info, io.BytesIO(data))
  return buf.getvalue()


def _deploy_admin_to_jetson_unlocked(raw_ip: str) -> tuple[int, dict]:
  try:
    ip = validate_jetson_ip(raw_ip)
  except ValueError as exc:
    return 400, {"ok": False, "error": str(exc)}
  if not _key_path().is_file():
    return 400, {"ok": False, "error": "먼저 GRT Config에서 Jetson SSH 키를 발급해 주세요."}
  try:
    payload = _build_deploy_tar()
  except (OSError, FileNotFoundError) as exc:
    return 500, {"ok": False, "error": str(exc)}
  remote_cmd = (
    "set -e; rm -rf /tmp/carrot-admin-install; mkdir -p /tmp/carrot-admin-install; "
    "tar -xf - -C /tmp/carrot-admin-install; "
    f"JETSON_ADMIN_PORT={_JETSON_ADMIN_PORT} sudo -n bash /tmp/carrot-admin-install/admin/install_admin.sh; "
    "rm -rf /tmp/carrot-admin-install"
  )
  try:
    res = _run([*_ssh_base_args(ip, 5), remote_cmd], stdin_bytes=payload, timeout=40.0)
  except (OSError, subprocess.SubprocessError) as exc:
    return 500, {"ok": False, "error": f"배포 실행 오류: {exc}"}
  stdout = (res.stdout or b"").decode("utf-8", "replace").strip()
  stderr = (res.stderr or b"").decode("utf-8", "replace").strip()
  if res.returncode != 0:
    return 500, {
      "ok": False,
      "error": (stderr or stdout or "원격 설치 실패")[-400:],
      "stdout": stdout[-400:],
    }
  admin = _probe_admin_http(ip, timeout_s=1.0)
  for _ in range(5):
    if admin.get("reachable"):
      break
    time.sleep(0.5)
    admin = _probe_admin_http(ip, timeout_s=1.0)
  return 200, {
    "ok": True,
    "ip": ip,
    "stdout": stdout[-500:],
    "admin": admin,
    "notice": "Jetson :7011 관리 페이지 설치 완료" if admin.get("reachable") else "설치 명령은 완료되었으나 :7011 응답 확인이 필요합니다.",
  }


def deploy_admin_to_jetson(raw_ip: str) -> tuple[int, dict]:
  with _SSH_OP_LOCK:
    result = _deploy_admin_to_jetson_unlocked(raw_ip)
    status, payload = result
    if status == 200 and payload.get("ok") and (payload.get("admin") or {}).get("reachable"):
      with _AUTO_LOCK:
        _AUTO_STATE["phase"] = "running"
        _AUTO_STATE["last_deploy_at"] = time.time()
        _AUTO_STATE["last_ip"] = str(payload.get("ip") or "")
        _AUTO_STATE["last_error"] = ""
        _AUTO_STATE["last_notice"] = str(payload.get("notice") or "")
        _AUTO_STATE["fail_count"] = 0
        _AUTO_STATE["next_retry_mono"] = 0.0
    return result


def auto_deploy_step(now_mono: float | None = None, now_wall: float | None = None) -> dict:
  """Run one non-blocking tick of the Jetson :7011 auto-deploy watcher.

  Uses only the comma-generated key (`_key_path()`) and a validated IP reported
  by jetlink telemetry. When `:7011` is already healthy, skips SSH completely.
  """
  t_mono = time.monotonic() if now_mono is None else float(now_mono)
  t_wall = time.time() if now_wall is None else float(now_wall)
  if not is_auto_deploy_enabled():
    with _AUTO_LOCK:
      _AUTO_STATE["phase"] = "disabled"
    return get_auto_deploy_state()

  if not _key_path().is_file():
    with _AUTO_LOCK:
      _AUTO_STATE["phase"] = "waiting_key"
      _AUTO_STATE["last_check_at"] = t_wall
      _AUTO_STATE["last_error"] = ""
      _AUTO_STATE["last_notice"] = "발급된 SSH 키 없음 (1단계 키 발급 필요)"
    return get_auto_deploy_state()

  summary = read_jetlink_summary()
  candidates = discover_jetson_candidates(summary)
  primary_ip = _pick_primary_ip(summary, candidates)
  jl_state = str(summary.get("state") or "")
  if not candidates:
    with _AUTO_LOCK:
      _AUTO_STATE["phase"] = "waiting_ip"
      _AUTO_STATE["last_check_at"] = t_wall
      _AUTO_STATE["last_ip"] = ""
      _AUTO_STATE["last_ip_seen"] = ""
      _AUTO_STATE["last_jetlink_state"] = jl_state
      _AUTO_STATE["last_notice"] = "Jetson IP 감지 대기 중 (telemetry/wljetson0/MAC)"
    return get_auto_deploy_state()

  # Persist observed Jetson MAC so future Wi-Fi network changes stay discoverable.
  learned_mac = next((c["mac"] for c in candidates if c.get("mac")), "")
  if learned_mac:
    try:
      _save_auto_config(last_mac=learned_mac)
    except OSError:
      pass

  with _AUTO_LOCK:
    cand_key = ",".join(c["ip"] for c in candidates[:3])
    reconnected = (
      cand_key != _AUTO_STATE["last_ip_seen"]
      or (_AUTO_STATE["last_jetlink_state"] != "ready" and jl_state == "ready")
    )
    if reconnected:
      _AUTO_STATE["fail_count"] = 0
      _AUTO_STATE["next_retry_mono"] = 0.0
    _AUTO_STATE["last_ip_seen"] = cand_key
    _AUTO_STATE["last_jetlink_state"] = jl_state
    _AUTO_STATE["last_ip"] = primary_ip
    _AUTO_STATE["last_check_at"] = t_wall

  for cand in candidates[:3]:
    admin = _probe_admin_http(cand["ip"], timeout_s=0.9)
    if admin.get("reachable"):
      try:
        _save_auto_config(last_ip=cand["ip"], last_mac=cand.get("mac") or None)
      except OSError:
        pass
      with _AUTO_LOCK:
        _AUTO_STATE["phase"] = "running"
        _AUTO_STATE["last_ip"] = cand["ip"]
        _AUTO_STATE["last_error"] = ""
        _AUTO_STATE["last_notice"] = f"{cand['ip']}:{_JETSON_ADMIN_PORT} 실행 중 ({cand['source']})"
        _AUTO_STATE["fail_count"] = 0
        _AUTO_STATE["next_retry_mono"] = 0.0
        _AUTO_STATE["force_next"] = False
      return get_auto_deploy_state()

  with _AUTO_LOCK:
    forced = bool(_AUTO_STATE["force_next"])
    next_retry = float(_AUTO_STATE["next_retry_mono"])
    in_backoff = not forced and t_mono < next_retry
    if not in_backoff:
      _AUTO_STATE["force_next"] = False
  if in_backoff:
    return get_auto_deploy_state()

  if not _SSH_OP_LOCK.acquire(blocking=False):
    return get_auto_deploy_state()
  try:
    chosen = None
    last_raw_err = ""
    for cand in candidates[:3]:
      t_code, t_payload = _test_ssh_connection_unlocked(cand["ip"])
      if t_code == 200 and t_payload.get("connected"):
        chosen = cand
        break
      last_raw_err = str(t_payload.get("error") or last_raw_err)
    if chosen is None:
      with _AUTO_LOCK:
        fails = int(_AUTO_STATE["fail_count"]) + 1
        backoff = min(120.0, 15.0 * (2 ** min(fails - 1, 3)))
        _AUTO_STATE["fail_count"] = fails
        _AUTO_STATE["next_retry_mono"] = t_mono + backoff
        _AUTO_STATE["phase"] = "waiting_ssh"
        if "Permission denied" in last_raw_err:
          _AUTO_STATE["last_error"] = "SSH 공개키 미등록 (setup.json 복사 후 Jetson 재부팅 대기)"
        else:
          _AUTO_STATE["last_error"] = last_raw_err[:200] or "SSH 연결 대기 중"
        _AUTO_STATE["last_notice"] = f"{int(backoff)}초 후 재확인"
      return get_auto_deploy_state()

    target_ip = chosen["ip"]
    try:
      _save_auto_config(last_ip=target_ip, last_mac=chosen.get("mac") or None)
    except OSError:
      pass
    with _AUTO_LOCK:
      _AUTO_STATE["phase"] = "deploying"
      _AUTO_STATE["last_ip"] = target_ip
      _AUTO_STATE["last_error"] = ""
      _AUTO_STATE["last_notice"] = f"{target_ip} ({chosen['source']}) SSH 감지 — :{_JETSON_ADMIN_PORT} 자동 설치 중..."

    d_code, d_payload = _deploy_admin_to_jetson_unlocked(target_ip)
    d_admin = d_payload.get("admin") or {}
    if d_code == 200 and d_payload.get("ok") and d_admin.get("reachable"):
      with _AUTO_LOCK:
        _AUTO_STATE["phase"] = "running"
        _AUTO_STATE["last_deploy_at"] = t_wall
        _AUTO_STATE["last_ip"] = target_ip
        _AUTO_STATE["last_error"] = ""
        _AUTO_STATE["last_notice"] = f"{target_ip}:{_JETSON_ADMIN_PORT} 자동 설치/시작 완료 ({chosen['source']})"
        _AUTO_STATE["fail_count"] = 0
        _AUTO_STATE["next_retry_mono"] = 0.0
      print(f"[jetson_auto_deploy] deployed :{ _JETSON_ADMIN_PORT } on {target_ip} ({chosen['source']})", flush=True)
    else:
      err_msg = str(d_payload.get("error") or d_payload.get("notice") or "자동 설치 실패")
      with _AUTO_LOCK:
        fails = int(_AUTO_STATE["fail_count"]) + 1
        backoff = min(120.0, 30.0 * (2 ** min(fails - 1, 2)))
        _AUTO_STATE["fail_count"] = fails
        _AUTO_STATE["next_retry_mono"] = t_mono + backoff
        _AUTO_STATE["phase"] = "error"
        _AUTO_STATE["last_error"] = err_msg[:220]
        _AUTO_STATE["last_notice"] = f"{int(backoff)}초 후 재시도"
      print(f"[jetson_auto_deploy] failed on {target_ip}: {err_msg[:160]}", flush=True)
  finally:
    _SSH_OP_LOCK.release()
  return get_auto_deploy_state()


_PROXY_GET_PATHS = frozenset({
  "/",
  "/admin",
  "/index.html",
  "/api/health",
  "/api/status",
  "/api/optimizations",
  "/api/logs",
  "/api/token",
})
_PROXY_POST_PATHS = frozenset({
  "/api/optimizations/apply",
  "/api/optimizations/restore",
  "/api/baseline/save",
  "/api/token/rotate",
})


def proxy_jetson_admin(
  method: str,
  subpath: str,
  query: str = "",
  body: bytes | None = None,
  *,
  is_direct_lan: bool = False,
) -> tuple[int, str, bytes]:
  """Reverse-proxy allowed Jetson :7011 paths via comma (works across wljetson0 & any Wi-Fi)."""
  norm = subpath if subpath.startswith("/") else f"/{subpath}"
  m = method.upper()
  allowed = _PROXY_GET_PATHS if m == "GET" else (_PROXY_POST_PATHS if m == "POST" else frozenset())
  if norm not in allowed:
    return 404, "application/json; charset=utf-8", json.dumps({"ok": False, "error": "not found"}).encode("utf-8")
  if norm.startswith("/api/token") and not is_direct_lan:
    return 403, "application/json; charset=utf-8", json.dumps({"ok": False, "error": "direct LAN access required"}).encode("utf-8")

  candidates = discover_jetson_candidates()
  if not candidates:
    return 503, "application/json; charset=utf-8", json.dumps({
      "ok": False, "error": "Jetson IP 미감지 (잠시 후 새로고침해 주세요.)",
    }, ensure_ascii=False).encode("utf-8")

  suffix = f"{norm}?{query}" if query else norm
  last_err = "URLError"
  for cand in candidates[:3]:
    url = f"http://{cand['ip']}:{_JETSON_ADMIN_PORT}{suffix}"
    hdrs = {}
    if m == "POST" and body is not None:
      hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body if m == "POST" else None, headers=hdrs, method=m)
    try:
      with urllib.request.urlopen(req, timeout=8.0) as resp:
        ctype = resp.headers.get("Content-Type") or "application/octet-stream"
        return int(resp.status), ctype, resp.read()
    except urllib.error.HTTPError as exc:
      ctype = exc.headers.get("Content-Type") if exc.headers else "application/json; charset=utf-8"
      return int(exc.code), ctype or "application/json; charset=utf-8", exc.read()
    except Exception as exc:
      last_err = type(exc).__name__
      continue
  return 502, "application/json; charset=utf-8", json.dumps({
    "ok": False, "error": f"Jetson :{_JETSON_ADMIN_PORT} 응답 없음 ({last_err})",
  }, ensure_ascii=False).encode("utf-8")


def _auto_deploy_loop(interval_s: float) -> None:
  while not _AUTO_STOP.is_set():
    try:
      auto_deploy_step()
    except Exception as exc:  # pragma: no cover - defensive daemon guard
      print(f"[jetson_auto_deploy] loop error: {exc}", flush=True)
    _AUTO_WAKE.wait(timeout=max(2.0, float(interval_s)))
    _AUTO_WAKE.clear()


def start_auto_deploy_watcher(interval_s: float = 12.0) -> threading.Thread:
  global _AUTO_THREAD
  if _AUTO_THREAD is not None and _AUTO_THREAD.is_alive():
    return _AUTO_THREAD
  _AUTO_STOP.clear()
  _AUTO_WAKE.clear()
  t = threading.Thread(
    target=_auto_deploy_loop,
    args=(interval_s,),
    name="jetson-auto-deploy",
    daemon=True,
  )
  _AUTO_THREAD = t
  t.start()
  return t


def stop_auto_deploy_watcher(timeout_s: float = 1.5) -> None:
  global _AUTO_THREAD
  _AUTO_STOP.set()
  _AUTO_WAKE.set()
  t = _AUTO_THREAD
  if t is not None and t.is_alive():
    t.join(timeout=timeout_s)
  _AUTO_THREAD = None
