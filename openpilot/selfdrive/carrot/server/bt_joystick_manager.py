"""BlueZ pairing manager and live status bridge for Bluetooth gamepad testing (:7001)."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager, suppress
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from openpilot.tools.joystick import bt_gamepad
from openpilot.tools.joystick import bt_uhid_bridge
from openpilot.tools.joystick import lan_joystick

AGENT_PATH = "/org/carrot/JoystickBluetoothAgent"
DEVICE_IFACE = "org.bluez.Device1"
ADAPTER_IFACE = "org.bluez.Adapter1"
HID_PROFILE_UUID = "00001124-0000-1000-8000-00805f9b34fb"
INPUT_CONF_PATH = "/etc/bluetooth/input.conf"
INPUT_CONF_RUNTIME_PATH = "/run/carrot-bluetooth-input.conf"
B1_DISCOVERY_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "b1-discovery.json",
)
PAIRING_LOCK_PATH = "/dev/shm/carrot-bluetooth/joystick-pairing.lock"
_RUNTIME_INPUT_CONF_BODY = (
  "[General]\n"
  "IdleTimeout=0\n"
  "ClassicBondedOnly=false\n"
  "LEAutoSecurity=true\n"
)
_UNKNOWN_HANDLE_RE = re.compile(
  r"\[\s*(\d+(?:\.\d+)?)\]\s+Bluetooth:.*unknown connection handle\s+(\d+)",
  re.IGNORECASE,
)
ALLOWED_SERVICE_PREFIXES = (
  "00001124-",  # HID
  "00001812-",  # HOGP (BLE HID)
  "00001200-",  # PnP Information
  "0000180f-",  # Battery Service
  "00001800-",  # Generic Access
  "00001801-",  # Generic Attribute
  "0000180a-",  # Device Information
  "0000110e-",  # A/V Remote Control
  "0000110c-",  # A/V Remote Control Target
)
_SEEN_CACHE_TTL_S = 300.0
_AUTH_TIMEOUT_GUIDE = (
  "인증 시간 초과: 컨트롤러가 일반 재연결 상태이거나 페어링 모드가 해제되었을 수 있습니다. "
  "상단 SYNC(페어링) 버튼을 LED가 좌우로 빠르게 흐를 때까지 3초 이상 길게 누른 상태에서 "
  "다시 [페어링·연결]을 눌러주세요."
)
_GAMEPAD_NAME_HINTS = (
  "xbox", "wireless controller", "dualsense", "dualshock", "pro controller",
  "joy-con", "8bitdo", "gamepad", "joystick", "controller", "gamesir", "flydigi",
  "stadia", "luna", "mfi", "nimbus", "stratus", "razer kishi", "backbone",
)


def _props(values: dict) -> dict:
  return {k: v[1] for k, v in values.items()}


def _is_gamepad_device(name: str, uuids: list[str], icon: str = "") -> bool:
  if icon and "gaming" in icon.lower():
    return True
  low_uuids = [str(u).lower() for u in (uuids or [])]
  if any(u.startswith("00001124-") or u.startswith("00001812-") for u in low_uuids):
    return True
  low_name = str(name or "").lower()
  return any(h in low_name for h in _GAMEPAD_NAME_HINTS)


def _ensure_radio_powered() -> None:
  if os.path.exists("/sys/class/bluetooth/hci0"):
    return
  for args, to in (
    (["sudo", "-n", "timeout", "3", "mkdir", "-p", "/data/bluetooth"], 4),
    (["sudo", "-n", "timeout", "3", "touch", "/data/bluetooth/ENABLED"], 4),
    (["sudo", "-n", "timeout", "8", "systemctl", "start", "carrot-bluetooth-radio"], 9),
  ):
    try:
      subprocess.run(args, check=False, timeout=to, stdin=subprocess.DEVNULL, capture_output=True)
    except Exception:
      pass


def _input_conf_allows_unbonded(text: str) -> bool:
  for line in str(text or "").splitlines():
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
      continue
    if stripped.replace(" ", "").lower() == "classicbondedonly=false":
      return True
  return False


def _ensure_classic_hid_input_conf() -> bool:
  """Bind-mount ClassicBondedOnly=false onto /etc/bluetooth/input.conf if needed.

  Returns True if bluetooth.service was restarted (callers must reset D-Bus).
  """
  if not os.path.exists(INPUT_CONF_PATH):
    return False
  try:
    with open(INPUT_CONF_PATH, "r", encoding="utf-8", errors="ignore") as f:
      if _input_conf_allows_unbonded(f.read()):
        return False
  except OSError:
    return False

  tmp_path = None
  try:
    fd, tmp_path = tempfile.mkstemp(prefix="carrot_bt_input_", suffix=".conf", dir="/tmp")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
      f.write(_RUNTIME_INPUT_CONF_BODY)
      f.flush()
      os.fsync(f.fileno())
    cp_res = subprocess.run(
      ["sudo", "-n", "timeout", "3", "cp", tmp_path, INPUT_CONF_RUNTIME_PATH],
      check=False, timeout=4, stdin=subprocess.DEVNULL, capture_output=True,
    )
    if cp_res.returncode != 0:
      return False
    subprocess.run(
      ["sudo", "-n", "timeout", "3", "chmod", "644", INPUT_CONF_RUNTIME_PATH],
      check=False, timeout=4, stdin=subprocess.DEVNULL, capture_output=True,
    )
    mount_res = subprocess.run(
      ["sudo", "-n", "timeout", "5", "mount", "--bind", INPUT_CONF_RUNTIME_PATH, INPUT_CONF_PATH],
      check=False, timeout=6, stdin=subprocess.DEVNULL, capture_output=True,
    )
    if mount_res.returncode != 0:
      return False
    restart_res = subprocess.run(
      ["sudo", "-n", "timeout", "10", "systemctl", "restart", "bluetooth.service"],
      check=False, timeout=11, stdin=subprocess.DEVNULL, capture_output=True,
    )
    if restart_res.returncode != 0:
      subprocess.run(
        ["sudo", "-n", "timeout", "5", "umount", INPUT_CONF_PATH],
        check=False, timeout=6, stdin=subprocess.DEVNULL, capture_output=True,
      )
      return False
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
      chk = subprocess.run(
        ["busctl", "--system", "status", "org.bluez"],
        check=False, timeout=2, stdin=subprocess.DEVNULL, capture_output=True,
      )
      if chk.returncode == 0:
        break
      time.sleep(0.15)
    return True
  except Exception:
    return False
  finally:
    if tmp_path and os.path.exists(tmp_path):
      with suppress(OSError):
        os.unlink(tmp_path)


def _extract_recent_unknown_handles(dmesg_text: str, uptime_s: float, max_age_s: float = 120.0, limit: int = 4) -> list[int]:
  handles: list[int] = []
  seen: set[int] = set()
  bt_lines = [ln for ln in str(dmesg_text or "").splitlines() if "bluetooth" in ln.lower()][-40:]
  for line in reversed(bt_lines):
    m = _UNKNOWN_HANDLE_RE.search(line)
    if not m:
      continue
    try:
      ts = float(m.group(1))
      handle = int(m.group(2))
    except ValueError:
      continue
    if handle < 0 or handle > 0x0FFF:
      continue
    if uptime_s > 0.0 and (uptime_s - ts) > max_age_s:
      continue
    if handle not in seen:
      seen.add(handle)
      handles.append(handle)
      if len(handles) >= limit:
        break
  return handles


def _format_hci_disconnect_bytes(handle: int) -> tuple[str, str]:
  h = int(handle) & 0x0FFF
  return f"{h & 0xFF:02x}", f"{(h >> 8) & 0xFF:02x}"


def _read_uptime_s() -> float:
  try:
    with open("/proc/uptime", "r", encoding="utf-8") as f:
      return float(f.read().split()[0])
  except Exception:
    return 0.0


def _prepare_hci_radio() -> None:
  if not os.path.exists("/sys/class/bluetooth/hci0"):
    return
  try:
    uptime_s = _read_uptime_s()
    res = subprocess.run(
      ["dmesg"], check=False, timeout=3, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="ignore",
    )
    if res.returncode == 0 and res.stdout:
      for handle in _extract_recent_unknown_handles(res.stdout, uptime_s):
        lo_hex, hi_hex = _format_hci_disconnect_bytes(handle)
        subprocess.run(
          ["sudo", "-n", "timeout", "3", "hcitool", "cmd", "0x01", "0x0006", lo_hex, hi_hex, "13"],
          check=False, timeout=4, stdin=subprocess.DEVNULL, capture_output=True,
        )
  except Exception:
    pass
  with suppress(Exception):
    subprocess.run(
      ["sudo", "-n", "timeout", "3", "hciconfig", "hci0", "pageto", "24000"],
      check=False, timeout=4, stdin=subprocess.DEVNULL, capture_output=True,
    )
  with suppress(Exception):
    subprocess.run(
      ["sudo", "-n", "timeout", "3", "hciconfig", "hci0", "class", "0x000104"],
      check=False, timeout=4, stdin=subprocess.DEVNULL, capture_output=True,
    )


def _parse_hci_ssp_enabled(text: str) -> bool | None:
  for line in str(text or "").splitlines():
    low = line.strip().lower()
    if "simple pairing mode:" in low:
      if "enabled" in low:
        return True
      if "disabled" in low:
        return False
  return None


def _read_hci_ssp_enabled() -> bool | None:
  try:
    res = subprocess.run(
      ["hciconfig", "hci0", "sspmode"],
      check=False, timeout=3, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="ignore",
    )
    if res.returncode == 0:
      return _parse_hci_ssp_enabled(res.stdout)
  except Exception:
    pass
  return None


_MGMT_TOGGLE_SCRIPT = (
  "import ctypes, select, socket, struct, sys, time\n"
  "want_ssp = int(sys.argv[1])\n"
  "want_sc = int(sys.argv[2])\n"
  "libc = ctypes.CDLL('libc.so.6', use_errno=True)\n"
  "s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)\n"
  "addr = struct.pack('<HHH', socket.AF_BLUETOOTH, 0xFFFF, 3)\n"
  "if libc.bind(s.fileno(), addr, len(addr)) != 0:\n"
  "  raise OSError(ctypes.get_errno(), 'mgmt bind failed')\n"
  "def call(op, param=b''):\n"
  "  s.send(struct.pack('<HHH', op, 0, len(param)) + param)\n"
  "  dl = time.monotonic() + 2.0\n"
  "  while time.monotonic() < dl:\n"
  "    r, _, _ = select.select([s], [], [], 0.2)\n"
  "    if not r:\n"
  "      continue\n"
  "    data = s.recv(2048)\n"
  "    if len(data) < 9:\n"
  "      continue\n"
  "    ev, _idx, ev_len = struct.unpack_from('<HHH', data, 0)\n"
  "    body = data[6:6+ev_len]\n"
  "    if ev in (1, 2) and len(body) >= 3:\n"
  "      cop, st = struct.unpack_from('<HB', body, 0)\n"
  "      if cop == op:\n"
  "        return st, body[3:]\n"
  "  return -1, b''\n"
  "try:\n"
  "  st_off, _ = call(0x0005, b'\\x00')\n"
  "  st_ssp, _ = call(0x000B, bytes([want_ssp]))\n"
  "  st_sc = 0\n"
  "  if want_ssp:\n"
  "    st_sc, _ = call(0x002D, bytes([want_sc]))\n"
  "  st_cls, _ = call(0x000E, b'\\x01\\x04')\n"
  "  st_on, _ = call(0x0005, b'\\x01')\n"
  "  print(f'off={st_off} ssp={st_ssp} sc={st_sc} cls={st_cls} on={st_on}')\n"
  "  sys.exit(0 if (st_ssp == 0 and st_on == 0) else 1)\n"
  "finally:\n"
  "  s.close()\n"
)


_MGMT_WIN_SSP_SCRIPT = (
  "import ctypes, select, socket, struct, sys, time\n"
  "libc = ctypes.CDLL('libc.so.6', use_errno=True)\n"
  "s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)\n"
  "addr = struct.pack('<HHH', socket.AF_BLUETOOTH, 0xFFFF, 3)\n"
  "if libc.bind(s.fileno(), addr, len(addr)) != 0:\n"
  "  raise OSError(ctypes.get_errno(), 'mgmt bind failed')\n"
  "def call(op, param=b''):\n"
  "  s.send(struct.pack('<HHH', op, 0, len(param)) + param)\n"
  "  dl = time.monotonic() + 2.0\n"
  "  while time.monotonic() < dl:\n"
  "    r, _, _ = select.select([s], [], [], 0.2)\n"
  "    if not r:\n"
  "      continue\n"
  "    data = s.recv(2048)\n"
  "    if len(data) < 9:\n"
  "      continue\n"
  "    ev, _idx, ev_len = struct.unpack_from('<HHH', data, 0)\n"
  "    body = data[6:6+ev_len]\n"
  "    if ev in (1, 2) and len(body) >= 3:\n"
  "      cop, st = struct.unpack_from('<HB', body, 0)\n"
  "      if cop == op:\n"
  "        return st, body[3:]\n"
  "  return -1, b''\n"
  "try:\n"
  "  st_i, body = call(0x0004)\n"
  "  cur = struct.unpack_from('<II', body, 9)[1] if (st_i == 0 and len(body) >= 20) else 0\n"
  "  cycled = False\n"
  "  if (cur & 0x0001) and (cur & 0x0040) and not (cur & 0x0800):\n"
  "    st_b, _ = call(0x0009, b'\\x01')\n"
  "    st_c, _ = call(0x0007, b'\\x01')\n"
  "    st_d, _ = call(0x000E, b'\\x01\\x04')\n"
  "    ok = (st_b == 0 and st_c == 0 and st_d == 0)\n"
  "    cur2 = cur\n"
  "    st_i2, body2 = call(0x0004)\n"
  "    if st_i2 == 0 and len(body2) >= 20:\n"
  "      cur2 = struct.unpack_from('<II', body2, 9)[1]\n"
  "    print(f'inplace cycled=0 cur=0x{cur2:08x} bond={st_b} conn={st_c} cls={st_d}')\n"
  "    sys.exit(0 if ok else 1)\n"
  "  cycled = True\n"
  "  st_off, _ = call(0x0005, b'\\x00')\n"
  "  st_ssp, _ = call(0x000B, b'\\x01')\n"
  "  st_sc, _ = call(0x002D, b'\\x00')\n"
  "  st_b, _ = call(0x0009, b'\\x01')\n"
  "  st_on, _ = call(0x0005, b'\\x01')\n"
  "  st_c, _ = call(0x0007, b'\\x01')\n"
  "  st_d, _ = call(0x000E, b'\\x01\\x04')\n"
  "  cur2 = 0\n"
  "  st_i2, body2 = call(0x0004)\n"
  "  if st_i2 == 0 and len(body2) >= 20:\n"
  "    cur2 = struct.unpack_from('<II', body2, 9)[1]\n"
  "  print(f'cycle cycled=1 cur=0x{cur2:08x} off={st_off} ssp={st_ssp} sc={st_sc} bond={st_b} on={st_on} conn={st_c} cls={st_d}')\n"
  "  ok = (st_ssp == 0 and st_on == 0 and bool(cur2 & 0x0001) and bool(cur2 & 0x0040) and not (cur2 & 0x0800))\n"
  "  sys.exit(0 if ok else 1)\n"
  "finally:\n"
  "  s.close()\n"
)


def _ensure_hci_windows_compat_ssp() -> bool:
  """Configure Windows-PC-compatible SSP (SSP=1, SC=0, Bondable=1, Connectable=1, Class=0x000104)."""
  if not os.path.exists("/sys/class/bluetooth/hci0"):
    return False
  try:
    res = subprocess.run(
      ["sudo", "-n", "timeout", "8", "python3", "-c", _MGMT_WIN_SSP_SCRIPT],
      check=False, timeout=9, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="ignore",
    )
    _prepare_hci_radio()
    return res.returncode == 0
  except Exception:
    return False


def _set_hci_ssp_mode(enabled: bool, disable_sc: bool = False) -> tuple[bool, bool]:
  """Toggle hci0 SSP mode (and SC when enabling). Returns (ok, used_power_cycle)."""
  if not os.path.exists("/sys/class/bluetooth/hci0"):
    return False, False
  want = bool(enabled)
  want_sc = 0 if disable_sc else 1
  if not (want and disable_sc):
    with suppress(Exception):
      subprocess.run(
        ["sudo", "-n", "timeout", "3", "hciconfig", "hci0", "sspmode", "1" if want else "0"],
        check=False, timeout=4, stdin=subprocess.DEVNULL, capture_output=True,
      )
    if _read_hci_ssp_enabled() is want:
      return True, False

  try:
    res = subprocess.run(
      ["sudo", "-n", "timeout", "8", "python3", "-c", _MGMT_TOGGLE_SCRIPT, "1" if want else "0", str(want_sc)],
      check=False, timeout=9, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="ignore",
    )
    ok = (res.returncode == 0) and (_read_hci_ssp_enabled() is want)
    _prepare_hci_radio()
    return ok, True
  except Exception:
    return False, True


def _acquire_b1_discovery_pause(lock_path: str = PAIRING_LOCK_PATH, discovery_path: str = B1_DISCOVERY_PATH) -> dict:
  """Create pairing lock and temporarily disable b1_monitor background discovery."""
  state = {
    "lock_path": lock_path,
    "discovery_path": discovery_path,
    "created_temp": False,
    "backup_data": None,
  }
  with suppress(OSError):
    os.makedirs(os.path.dirname(lock_path), mode=0o700, exist_ok=True)
    with open(lock_path, "w", encoding="utf-8") as f:
      f.write(f"{os.getpid()} {time.time():.3f}\n")

  try:
    if os.path.exists(discovery_path):
      with open(discovery_path, "r", encoding="utf-8") as f:
        existing = json.load(f)
      if isinstance(existing, dict) and not existing.get("disabled"):
        state["backup_data"] = dict(existing)
        patched = dict(existing)
        patched["disabled"] = True
        _write_json_atomic(discovery_path, patched)
    else:
      _write_json_atomic(discovery_path, {"disabled": True, "_temp_joystick_pair": True})
      state["created_temp"] = True
  except Exception:
    pass
  return state


def _release_b1_discovery_pause(state: dict | None) -> None:
  if not state:
    return
  discovery_path = state.get("discovery_path", B1_DISCOVERY_PATH)
  lock_path = state.get("lock_path", PAIRING_LOCK_PATH)
  try:
    if state.get("backup_data") is not None:
      _write_json_atomic(discovery_path, state["backup_data"])
    elif state.get("created_temp") and os.path.exists(discovery_path):
      with open(discovery_path, "r", encoding="utf-8") as f:
        current = json.load(f)
      if isinstance(current, dict) and current.get("_temp_joystick_pair") is True:
        os.unlink(discovery_path)
  except Exception:
    pass
  with suppress(OSError):
    if os.path.exists(lock_path):
      os.unlink(lock_path)


@contextmanager
def _pause_b1_discovery(lock_path: str = PAIRING_LOCK_PATH, discovery_path: str = B1_DISCOVERY_PATH):
  state = _acquire_b1_discovery_pause(lock_path=lock_path, discovery_path=discovery_path)
  try:
    yield state
  finally:
    _release_b1_discovery_pause(state)


def _format_pair_error(exc: Exception) -> str:
  text = str(exc)
  if "AuthenticationTimeout" in text or "PageTimeout" in text or "ConnectionAttemptFailed" in text:
    return f"{_AUTH_TIMEOUT_GUIDE} ({text})"
  return text


def _is_dbus_reconnect_error(exc: Exception) -> bool:
  if isinstance(exc, (EOFError, BrokenPipeError, ConnectionResetError)):
    return True
  text = str(exc)
  return any(tok in text for tok in ("ServiceUnknown", "NameHasNoOwner", "org.bluez", "Router closed")) and any(
    tok in text for tok in ("ServiceUnknown", "NameHasNoOwner", "closed", "disconnected", "broken")
  )


_KNOWN_SWITCH_OUIS = (
  "98:B6:E9", "DC:68:EB", "04:03:D6", "7C:BB:8A",
  "58:2F:40", "B8:8A:EC", "E0:E7:51", "94:58:CB",
)


def _set_le_passive_scan(enabled: bool) -> None:
  """Pause or resume kernel passive LE background scan during BR/EDR pairing."""
  if not os.path.exists("/sys/class/bluetooth/hci0"):
    return
  args = (
    ["sudo", "-n", "timeout", "2", "hcitool", "cmd", "0x08", "0x000c", "01", "01"]
    if enabled
    else ["sudo", "-n", "timeout", "2", "hcitool", "cmd", "0x08", "0x000c", "00", "00"]
  )
  with suppress(Exception):
    subprocess.run(args, check=False, timeout=3, stdin=subprocess.DEVNULL, capture_output=True)


def _read_uhid_status() -> dict | None:
  return bt_uhid_bridge.read_status(max_age_s=2.5)


def _stop_uhid_bridge(mac: str | None = None) -> None:
  if mac:
    st = bt_uhid_bridge.read_status(max_age_s=60.0)
    if st and bt_gamepad.normalize_mac(st.get("address", "")) != bt_gamepad.normalize_mac(mac):
      return
  with suppress(Exception):
    bt_uhid_bridge.stop_existing_bridge()


def _start_uhid_bridge(mac: str, name: str, sec_mode: str = "auto", switch_pro: bool = False) -> subprocess.Popen:
  _stop_uhid_bridge()
  log_file = open("/tmp/carrot_bt_uhid.log", "w", encoding="utf-8")
  try:
    env = dict(os.environ)
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    if "PYTHONPATH" not in env or repo_root not in env["PYTHONPATH"]:
      env["PYTHONPATH"] = f"{repo_root}:{env.get('PYTHONPATH', '')}".strip(":")
    cmd = [
      sys.executable, "-m", "openpilot.tools.joystick.bt_uhid_bridge",
      "--mac", mac, "--name", name or "Pro Controller",
      "--sec-mode", str(sec_mode or "auto"),
    ]
    if switch_pro:
      cmd.append("--switch-pro")
    return subprocess.Popen(
      cmd,
      stdin=subprocess.DEVNULL,
      stdout=log_file,
      stderr=subprocess.STDOUT,
      start_new_session=True,
      env=env,
    )
  finally:
    log_file.close()


def _is_hid_profile_connected(props: dict, call_succeeded: bool, live_sample: dict | None = None) -> bool:
  """Verify true HID connection; reject dying bare HCI ACL links with empty UUIDs."""
  if isinstance(live_sample, dict) and live_sample.get("connected"):
    return True
  if not call_succeeded or not bool((props or {}).get("Connected", False)):
    return False
  uuids = [str(u).lower() for u in ((props or {}).get("UUIDs") or [])]
  return any(u.startswith("00001124-") or u.startswith("00001812-") for u in uuids)


def _is_switch_pro_device(props: dict, mac: str = "", name: str = "") -> bool:
  norm = bt_gamepad.normalize_mac(mac or (props or {}).get("Address", ""))
  if norm and norm[:8] in _KNOWN_SWITCH_OUIS:
    return True
  low_name = str(name or (props or {}).get("Name") or (props or {}).get("Alias") or "").lower()
  return "pro controller" in low_name or "joy-con" in low_name


def _extract_ini_section(text: str, header: str) -> str:
  lines = str(text or "").splitlines()
  out: list[str] = []
  in_sec = False
  target = f"[{header}]"
  for line in lines:
    stripped = line.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
      if in_sec:
        break
      in_sec = (stripped == target)
      if in_sec:
        out.append(line)
    elif in_sec:
      out.append(line)
  return "\n".join(out).strip()


def _ensure_switch_pro_sdp_seeded(adapter_mac: str, target_mac: str, name: str = "Pro Controller") -> bool:
  """Pre-seed BlueZ info/cache SDP records so bluetoothd never queries UUID=0x0100.

  Zhuhai Jieli (0x05D6) Switch Pro controllers crash their baseband CPU at SDP
  continuation offset 0x0140 (tid 5) when BlueZ sends multi-record L2CAP SDP searches.
  Returns True if bluetooth.service was restarted to load the seeded records.
  """
  ad_mac = bt_gamepad.normalize_mac(adapter_mac)
  tg_mac = bt_gamepad.normalize_mac(target_mac)
  if not ad_mac or not tg_mac or not os.path.isdir("/var/lib/bluetooth"):
    return False

  dev_dir = f"/var/lib/bluetooth/{ad_mac}/{tg_mac}"
  info_path = f"{dev_dir}/info"
  cache_dir = f"/var/lib/bluetooth/{ad_mac}/cache"
  cache_path = f"{cache_dir}/{tg_mac}"

  existing_info = ""
  existing_cache = ""
  with suppress(Exception):
    r1 = subprocess.run(
      ["sudo", "-n", "timeout", "3", "cat", info_path],
      check=False, timeout=4, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="ignore",
    )
    if r1.returncode == 0:
      existing_info = r1.stdout or ""
  with suppress(Exception):
    r2 = subprocess.run(
      ["sudo", "-n", "timeout", "3", "cat", cache_path],
      check=False, timeout=4, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="ignore",
    )
    if r2.returncode == 0:
      existing_cache = r2.stdout or ""

  if (
    "00001124-0000-1000-8000-00805f9b34fb" in existing_info.lower()
    and "0x00010000=" in existing_cache
    and "0x00010001=" in existing_cache
  ):
    return False

  safe_name = str(name or "Pro Controller").replace("\r", " ").replace("\n", " ").strip() or "Pro Controller"
  link_key_sec = _extract_ini_section(existing_info, "LinkKey")
  info_body = (
    "[General]\n"
    f"Name={safe_name}\n"
    "Class=0x002508\n"
    "SupportedTechnologies=BR/EDR;\n"
    "Trusted=true\n"
    "Blocked=false\n"
    "Services=00001124-0000-1000-8000-00805f9b34fb;00001200-0000-1000-8000-00805f9b34fb;\n"
    "\n"
    "[DeviceID]\n"
    "Source=2\n"
    "Vendor=1406\n"
    "Product=8201\n"
    "Version=1\n"
  )
  if link_key_sec:
    info_body += "\n" + link_key_sec + "\n"

  cache_body = (
    "[General]\n"
    f"Name={safe_name}\n"
    "\n"
    "[ServiceRecords]\n"
    f"0x00010000={bt_uhid_bridge.SWITCH_PRO_SDP_RECORD_00010000}\n"
    f"0x00010001={bt_uhid_bridge.SWITCH_PRO_SDP_RECORD_00010001}\n"
  )

  tmp_info = None
  tmp_cache = None
  try:
    fd_i, tmp_info = tempfile.mkstemp(prefix="carrot_bt_info_", dir="/tmp")
    with os.fdopen(fd_i, "w", encoding="utf-8", newline="\n") as f:
      f.write(info_body)
      f.flush()
      os.fsync(f.fileno())
    fd_c, tmp_cache = tempfile.mkstemp(prefix="carrot_bt_cache_", dir="/tmp")
    with os.fdopen(fd_c, "w", encoding="utf-8", newline="\n") as f:
      f.write(cache_body)
      f.flush()
      os.fsync(f.fileno())

    for args in (
      ["sudo", "-n", "timeout", "3", "mkdir", "-p", dev_dir, cache_dir],
      ["sudo", "-n", "timeout", "3", "cp", tmp_info, info_path],
      ["sudo", "-n", "timeout", "3", "cp", tmp_cache, cache_path],
      ["sudo", "-n", "timeout", "3", "chmod", "700", dev_dir, cache_dir],
      ["sudo", "-n", "timeout", "3", "chmod", "600", info_path, cache_path],
    ):
      res = subprocess.run(args, check=False, timeout=4, stdin=subprocess.DEVNULL, capture_output=True)
      if res.returncode != 0:
        return False

    restart_res = subprocess.run(
      ["sudo", "-n", "timeout", "10", "systemctl", "restart", "bluetooth.service"],
      check=False, timeout=11, stdin=subprocess.DEVNULL, capture_output=True,
    )
    if restart_res.returncode != 0:
      return False

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
      chk = subprocess.run(
        ["busctl", "--system", "status", "org.bluez"],
        check=False, timeout=2, stdin=subprocess.DEVNULL, capture_output=True,
      )
      if chk.returncode == 0:
        break
      time.sleep(0.15)
    return True
  except Exception:
    return False
  finally:
    for p in (tmp_info, tmp_cache):
      if p and os.path.exists(p):
        with suppress(OSError):
          os.unlink(p)


def _is_known_bredr(props: dict, mac: str = "") -> bool:
  techs = [str(t).upper() for t in (props.get("SupportedTechnologies") or [])]
  if "BR/EDR" in techs:
    return True
  cls = props.get("Class")
  if isinstance(cls, int) and ((cls & 0x0500) == 0x0500 or cls == 0x002508):
    return True
  norm = bt_gamepad.normalize_mac(mac or props.get("Address", ""))
  if norm and norm[:8] in _KNOWN_SWITCH_OUIS:
    return True
  icon = str(props.get("Icon", "") or "").lower()
  addr_type = str(props.get("AddressType", "") or "").lower()
  if "gaming" in icon and not (techs == ["LE"] or addr_type == "random"):
    return True
  return False


def _write_json_atomic(path: str, data: dict) -> float:
  parent = os.path.dirname(path)
  os.makedirs(parent, exist_ok=True)
  payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
  fd, tmp_path = tempfile.mkstemp(prefix=".bt_joy_", suffix=".tmp", dir=parent)
  try:
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
      f.write(payload)
      f.flush()
      os.fsync(f.fileno())
    os.replace(tmp_path, path)
  finally:
    if os.path.exists(tmp_path):
      try:
        os.unlink(tmp_path)
      except OSError:
        pass
  return round(os.stat(path).st_mtime, 3)


def _read_param_bool(key: str) -> bool:
  try:
    with open(f"/data/params/d/{key}", "r", encoding="utf-8") as f:
      return f.read().strip() == "1"
  except OSError:
    return False


def _write_param_bool(key: str, value: bool) -> None:
  try:
    from openpilot.common.params import Params
    Params().put_bool(key, bool(value))
    return
  except Exception:
    pass
  path = f"/data/params/d/{key}"
  os.makedirs(os.path.dirname(path), exist_ok=True)
  fd, tmp_path = tempfile.mkstemp(prefix=f".{key}_", dir=os.path.dirname(path))
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
      f.write("1" if value else "0")
      f.flush()
      os.fsync(f.fileno())
    os.replace(tmp_path, path)
  finally:
    if os.path.exists(tmp_path):
      try:
        os.unlink(tmp_path)
      except OSError:
        pass


def _read_vehicle_safety_state() -> tuple[bool, float, bool]:
  """Return (is_onroad, v_ego_ms, selfdrive_enabled)."""
  is_onroad = _read_param_bool("IsOnroad")
  if not is_onroad:
    return False, 0.0, False
  try:
    from openpilot.cereal import messaging
    sm = messaging.SubMaster(["carState", "selfdriveState"])
    for _ in range(4):
      sm.update(50)
      if sm.seen["carState"] and sm.seen["selfdriveState"]:
        break
    v_ego = abs(float(sm["carState"].vEgo)) if sm.seen["carState"] else 0.0
    enabled = bool(sm["selfdriveState"].enabled) if sm.seen["selfdriveState"] else False
    return True, v_ego, enabled
  except Exception:
    return True, 0.0, False


def _read_live_shm_status() -> dict | None:
  try:
    with open(bt_gamepad.LIVE_STATUS_PATH, "r", encoding="utf-8") as f:
      data = json.load(f)
    if not isinstance(data, dict):
      return None
    ts = float(data.get("monotonic", 0.0))
    if 0.0 <= (time.monotonic() - ts) < 0.5:
      return data
  except Exception:
    pass
  return None


class _AsyncBluezClient:
  def __init__(self) -> None:
    self._router = None
    self._ctx = None
    self._agent_task = None
    self._scan_task = None
    self._pair_task = None
    self._agent_registered = False
    self._owner = None
    self._target_path = None
    self._pairing_active = False
    self._seen_devices: dict[str, tuple[float, dict]] = {}
    self.pair_state: dict = {"state": "idle"}

  async def _reset_router(self) -> None:
    if self._agent_task and not self._agent_task.done():
      self._agent_task.cancel()
      with suppress(asyncio.CancelledError, Exception):
        await self._agent_task
    self._agent_task = None
    if self._ctx is not None:
      with suppress(Exception):
        await self._ctx.__aexit__(None, None, None)
    self._ctx = None
    self._router = None
    self._agent_registered = False
    self._owner = None

  async def _ensure(self) -> None:
    if self._router is not None:
      return
    from jeepney.io.asyncio import open_dbus_router
    self._ctx = open_dbus_router("SYSTEM")
    self._router = await self._ctx.__aenter__()
    self._agent_task = asyncio.create_task(self._serve_agent())

  async def _call(self, path: str, iface: str, method: str, sig=None, body=(), timeout: float = 10.0):
    from jeepney import DBusAddress, new_method_call
    from jeepney.wrappers import unwrap_msg
    await self._ensure()
    msg = new_method_call(DBusAddress(path, bus_name="org.bluez", interface=iface), method, sig, body)
    try:
      return unwrap_msg(await asyncio.wait_for(self._router.send_and_get_reply(msg), timeout))
    except Exception as exc:
      if _is_dbus_reconnect_error(exc):
        await self._reset_router()
        await self._ensure()
        msg_retry = new_method_call(DBusAddress(path, bus_name="org.bluez", interface=iface), method, sig, body)
        return unwrap_msg(await asyncio.wait_for(self._router.send_and_get_reply(msg_retry), timeout))
      raise

  async def _objects(self) -> dict:
    await self._ensure()
    return (await self._call("/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects"))[0]

  async def _locate(self, mac: str) -> str:
    norm = bt_gamepad.normalize_mac(mac)
    if not norm:
      raise ValueError("유효하지 않은 MAC 주소입니다.")
    for path, ifaces in (await self._objects()).items():
      if DEVICE_IFACE in ifaces and _props(ifaces[DEVICE_IFACE]).get("Address", "").upper() == norm:
        return path
    raise ValueError("기기를 찾을 수 없습니다. 주변 검색을 다시 실행해 주세요.")

  async def _serve_agent(self) -> None:
    from jeepney import HeaderFields, MatchRule, new_error, new_method_return
    try:
      with self._router.filter(MatchRule(type="method_call", path=AGENT_PATH), bufsize=16) as queue:
        while True:
          message = await queue.get()
          method = message.header.fields.get(HeaderFields.member)
          sender = message.header.fields.get(HeaderFields.sender)
          iface = message.header.fields.get(HeaderFields.interface)
          dev_path = message.body[0] if message.body else None
          target_ok = bool(self._target_path and dev_path == self._target_path)
          if sender != self._owner or iface != "org.bluez.Agent1":
            reply = new_error(message, "org.bluez.Error.Rejected")
          elif method in ("Cancel", "Release"):
            reply = new_method_return(message)
          elif not (target_ok or (self._pairing_active and dev_path)):
            reply = new_error(message, "org.bluez.Error.Rejected")
          elif method in ("RequestAuthorization", "RequestConfirmation", "DisplayPinCode", "DisplayPasskey"):
            reply = new_method_return(message)
          elif method == "RequestPinCode":
            reply = new_method_return(message, "s", ("0000",))
          elif method == "RequestPasskey":
            reply = new_method_return(message, "u", (0,))
          elif method == "AuthorizeService":
            svc_uuid = str(message.body[1]).lower() if len(message.body) > 1 else ""
            if target_ok or any(svc_uuid.startswith(p) for p in ALLOWED_SERVICE_PREFIXES):
              reply = new_method_return(message)
            else:
              reply = new_error(message, "org.bluez.Error.Rejected")
          else:
            reply = new_error(message, "org.bluez.Error.Rejected")
          with suppress(Exception):
            await self._router.send(reply)
    except asyncio.CancelledError:
      raise
    except Exception:
      pass

  async def _ensure_agent(self, force_refresh: bool = False) -> None:
    from jeepney import DBusAddress, new_method_call
    from jeepney.wrappers import unwrap_msg
    if self._agent_registered and not force_refresh:
      return
    if force_refresh and self._agent_registered:
      with suppress(Exception):
        await self._call("/org/bluez", "org.bluez.AgentManager1", "UnregisterAgent", "o", (AGENT_PATH,))
      self._agent_registered = False
    owner_msg = new_method_call(
      DBusAddress("/org/freedesktop/DBus", bus_name="org.freedesktop.DBus", interface="org.freedesktop.DBus"),
      "GetNameOwner", "s", ("org.bluez",),
    )
    self._owner = unwrap_msg(await asyncio.wait_for(self._router.send_and_get_reply(owner_msg), 5))[0]
    try:
      await self._call("/org/bluez", "org.bluez.AgentManager1", "RegisterAgent", "os", (AGENT_PATH, "DisplayYesNo"))
    except Exception as exc:
      if "AlreadyExists" not in str(exc):
        raise
    with suppress(Exception):
      await self._call("/org/bluez", "org.bluez.AgentManager1", "RequestDefaultAgent", "o", (AGENT_PATH,))
    self._agent_registered = True

  async def _set_adapter_pairable(self, adapter_path: str, discoverable: bool = False) -> None:
    with suppress(Exception):
      await self._call(adapter_path, "org.freedesktop.DBus.Properties", "Set", "ssv", (ADAPTER_IFACE, "Powered", ("b", True)))
    with suppress(Exception):
      await self._call(adapter_path, "org.freedesktop.DBus.Properties", "Set", "ssv", (ADAPTER_IFACE, "Pairable", ("b", True)))
    with suppress(Exception):
      await self._call(adapter_path, "org.freedesktop.DBus.Properties", "Set", "ssv", (ADAPTER_IFACE, "PairableTimeout", ("u", 0)))
    with suppress(Exception):
      await self._call(adapter_path, "org.freedesktop.DBus.Properties", "Set", "ssv", (ADAPTER_IFACE, "DiscoverableTimeout", ("u", 180)))
    with suppress(Exception):
      await self._call(adapter_path, "org.freedesktop.DBus.Properties", "Set", "ssv", (ADAPTER_IFACE, "Discoverable", ("b", bool(discoverable))))

  async def stop_scan(self, drain_s: float = 0.25, clear_filter: bool = True) -> None:
    if self._scan_task and not self._scan_task.done():
      self._scan_task.cancel()
      with suppress(asyncio.CancelledError, Exception):
        await self._scan_task
    self._scan_task = None
    objects = await self._objects()
    adapters = [p for p, ifaces in objects.items() if ADAPTER_IFACE in ifaces]
    for adapter_path in adapters:
      discovering = bool(_props(objects[adapter_path][ADAPTER_IFACE]).get("Discovering", False))
      if discovering:
        with suppress(Exception):
          await self._call(adapter_path, ADAPTER_IFACE, "StopDiscovery")
      if clear_filter:
        with suppress(Exception):
          await self._call(adapter_path, ADAPTER_IFACE, "SetDiscoveryFilter", "a{sv}", ({},))
    # Drain QCA 115200/3M UART inquiry traffic before ACL paging while clock_offset stays fresh.
    if drain_s > 0.0:
      await asyncio.sleep(drain_s)

  async def _device_props(self, path: str) -> dict:
    try:
      objects = await self._objects()
      if path in objects and DEVICE_IFACE in objects[path]:
        return _props(objects[path][DEVICE_IFACE])
    except Exception:
      pass
    return {}

  async def snapshot(self) -> dict:
    reserved = bt_gamepad.read_reserved_carrot_bt_macs()
    uhid_st = _read_uhid_status()
    uhid_mac = bt_gamepad.normalize_mac(uhid_st.get("address", "")) if (uhid_st and uhid_st.get("connected")) else ""
    now = time.monotonic()
    adapters = []
    devices = []
    live_macs: set[str] = set()
    for _path, ifaces in (await self._objects()).items():
      if ADAPTER_IFACE in ifaces:
        p = _props(ifaces[ADAPTER_IFACE])
        adapters.append({
          "address": p.get("Address", ""),
          "powered": bool(p.get("Powered", False)),
          "discovering": bool(p.get("Discovering", False)),
        })
      if DEVICE_IFACE in ifaces:
        p = _props(ifaces[DEVICE_IFACE])
        mac = bt_gamepad.normalize_mac(p.get("Address", ""))
        if not mac:
          continue
        live_macs.add(mac)
        name = str(p.get("Name") or p.get("Alias") or mac)
        uuids = list(p.get("UUIDs", []) or [])
        icon = str(p.get("Icon", "") or "")
        battery = _props(ifaces.get("org.bluez.Battery1", {})).get("Percentage")
        is_conn = bool(p.get("Connected", False)) or (bool(uhid_mac) and mac == uhid_mac)
        entry = {
          "address": mac,
          "name": name,
          "paired": bool(p.get("Paired", False)),
          "connected": is_conn,
          "trusted": bool(p.get("Trusted", False)),
          "rssi": p.get("RSSI"),
          "battery": int(battery) if isinstance(battery, (int, float)) else None,
          "is_gamepad": _is_gamepad_device(name, uuids, icon),
          "is_bredr": _is_known_bredr(p, mac),
          "is_carrot_remote": mac in reserved,
          "present": True,
        }
        devices.append(entry)
        if (not entry["paired"]) and (entry["is_gamepad"] or (p.get("Name") and entry["name"] != mac)):
          self._seen_devices[mac] = (now, dict(entry))

    # Keep recently discovered unbonded gamepads/named devices visible for 5 min after BlueZ prunes them.
    stale_macs = []
    for mac, (seen_t, cached) in self._seen_devices.items():
      if now - seen_t > _SEEN_CACHE_TTL_S and mac != uhid_mac:
        stale_macs.append(mac)
        continue
      if mac not in live_macs:
        ghost = dict(cached)
        is_uhid = bool(uhid_mac) and mac == uhid_mac
        ghost.update({
          "paired": False,
          "connected": is_uhid,
          "present": is_uhid,
          "is_carrot_remote": mac in reserved,
        })
        devices.append(ghost)
    for mac in stale_macs:
      self._seen_devices.pop(mac, None)

    devices.sort(key=lambda d: (
      not d["connected"],
      not d["paired"],
      not d["is_gamepad"],
      d["is_carrot_remote"],
      not d.get("present", True),
      -(d["rssi"] if isinstance(d["rssi"], (int, float)) else -999),
      d["name"].lower(),
    ))
    return {"adapters": adapters, "devices": devices, "pair": dict(self.pair_state)}

  async def start_scan(self, duration_s: float = 20.0) -> None:
    _ensure_radio_powered()
    restarted = _ensure_classic_hid_input_conf()
    if restarted:
      await self._reset_router()
    objects = await self._objects()
    adapters = [p for p, ifaces in objects.items() if ADAPTER_IFACE in ifaces]
    if not adapters:
      raise RuntimeError("블루투스 어댑터를 찾을 수 없습니다.")
    adapter_path = adapters[0]
    await self._set_adapter_pairable(adapter_path, discoverable=False)
    _prepare_hci_radio()
    if self._scan_task and not self._scan_task.done():
      return
    pause_state = _acquire_b1_discovery_pause()
    with suppress(Exception):
      await self._call(adapter_path, ADAPTER_IFACE, "StartDiscovery")

    async def _stop_later():
      try:
        await asyncio.sleep(duration_s)
      finally:
        with suppress(Exception):
          await self._call(adapter_path, ADAPTER_IFACE, "StopDiscovery")
        _release_b1_discovery_pause(pause_state)

    self._scan_task = asyncio.create_task(_stop_later())

  async def pair_and_connect(self, mac: str) -> dict:
    norm = bt_gamepad.normalize_mac(mac)
    if not norm:
      raise ValueError("유효하지 않은 MAC 주소입니다.")
    if self._pair_task and not self._pair_task.done():
      raise RuntimeError("이미 다른 기기와 페어링이 진행 중입니다.")
    self.pair_state = {"state": "preparing", "address": norm, "message": "블루투스 무선 상태 점검 및 준비 중..."}

    async def _run_pair():
      self._pairing_active = True
      adapter_path = None
      le_scan_paused = False
      ssp_disabled = False
      used_power_cycle = False
      hid_connected = False
      bridge_used = False
      btmon_proc = None
      try:
        with suppress(Exception):
          with open("/tmp/bt_pair_last.log", "w", encoding="utf-8") as btmon_log:
            btmon_proc = subprocess.Popen(
              ["sudo", "-n", "timeout", "28", "btmon", "-T"],
              stdin=subprocess.DEVNULL,
              stdout=btmon_log,
              stderr=subprocess.STDOUT,
            )
        _stop_uhid_bridge(norm)
        with _pause_b1_discovery():
          _ensure_radio_powered()
          restarted = _ensure_classic_hid_input_conf()
          if restarted:
            await self._reset_router()
          await self._ensure()
          await self._ensure_agent()

          objects = await self._objects()
          adapters = [p for p, ifaces in objects.items() if ADAPTER_IFACE in ifaces]
          if not adapters:
            raise RuntimeError("블루투스 어댑터를 찾을 수 없습니다.")
          adapter_path = adapters[0]
          adapter_mac = str(_props(objects[adapter_path][ADAPTER_IFACE]).get("Address", ""))
          await self._set_adapter_pairable(adapter_path, discoverable=False)
          _prepare_hci_radio()

          # Stop any active discovery from our own scan task before inspecting/removing stale cache.
          if self._scan_task and not self._scan_task.done():
            self._scan_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
              await self._scan_task
          self._scan_task = None

          path = None
          props = {}
          with suppress(ValueError):
            path = await self._locate(norm)
            props = await self._device_props(path)

          cached_entry = self._seen_devices.get(norm)
          dev_name_hint = str(
            props.get("Name") or props.get("Alias")
            or (cached_entry[1].get("name") if cached_entry else "")
            or "Pro Controller"
          )
          is_switch_pro = _is_switch_pro_device(props, norm, dev_name_hint)

          # Pre-seed SDP records for Switch Pro BEFORE any connection attempt so bluetoothd
          # never sends multi-record SDP_SVC_SEARCH_ATTR_REQ (UUID=0x0100).
          if is_switch_pro and adapter_mac:
            self.pair_state = {"state": "preparing", "address": norm, "message": "Switch Pro SDP 캐시 사전 등록 중..."}
            seeded_restarted = _ensure_switch_pro_sdp_seeded(adapter_mac, norm, dev_name_hint)
            if seeded_restarted:
              await self._reset_router()
              await self._ensure()
              await self._ensure_agent()
              objects = await self._objects()
              adapters = [p for p, ifaces in objects.items() if ADAPTER_IFACE in ifaces]
              if not adapters:
                raise RuntimeError("블루투스 어댑터를 찾을 수 없습니다.")
              adapter_path = adapters[0]
              await self._set_adapter_pairable(adapter_path, discoverable=False)
              _prepare_hci_radio()
              path = None
              props = {}
              with suppress(ValueError):
                path = await self._locate(norm)
                props = await self._device_props(path)

          paired = bool(props.get("Paired", False))
          connected = bool(props.get("Connected", False))
          last_rssi = props.get("RSSI")
          cfg, _ = bt_gamepad.read_config_file(bt_gamepad.CONFIG_PATH)

          if path and _is_hid_profile_connected(props, connected, bt_gamepad.sample_once(cfg)):
            self._target_path = path
            with suppress(Exception):
              await self._call(path, "org.freedesktop.DBus.Properties", "Set", "ssv", (DEVICE_IFACE, "Trusted", ("b", True)))
          else:
            known_bredr = is_switch_pro or _is_known_bredr(props, norm)
            if not known_bredr and cached_entry and (cached_entry[1].get("is_bredr") or cached_entry[1].get("is_gamepad")):
              known_bredr = True

            has_hid_uuid = any(
              str(u).lower().startswith("00001124-") for u in (props.get("UUIDs") or [])
            )
            preserve_seeded = bool(path and (is_switch_pro or has_hid_uuid))

            # Only remove stale unbonded entries for non-Switch devices (never wipe pre-seeded SDP!).
            if path and not paired and not preserve_seeded:
              with suppress(Exception):
                await self._call(adapter_path, ADAPTER_IFACE, "RemoveDevice", "o", (path,))
              path = None
              props = {}
              await asyncio.sleep(0.2)

            if preserve_seeded and not connected:
              # Configure Windows-PC-exact SSP BEFORE Inquiry so any MGMT power-cycle never flushes Clock offset.
              if is_switch_pro:
                self.pair_state = {
                  "state": "preparing",
                  "address": norm,
                  "message": "Switch Pro 호환 SSP(General Bonding) 설정 중...",
                }
                _ensure_hci_windows_compat_ssp()
                await self._set_adapter_pairable(adapter_path, discoverable=False)
                _prepare_hci_radio()
                await self._ensure_agent(force_refresh=True)

              # Confirm fresh live Inquiry Response (hot clock_offset) without wiping seeded SDP.
              self.pair_state = {
                "state": "preparing",
                "address": norm,
                "message": "컨트롤러 신호 탐색 중... 상단 SYNC 버튼을 LED가 좌우로 흐를 때까지 길게 눌러주세요.",
              }
              await self.stop_scan(drain_s=0.15, clear_filter=True)
              await self._set_adapter_pairable(adapter_path, discoverable=False)
              # Call StartDiscovery WITHOUT SetDiscoveryFilter to avoid BlueZ's 1ms Inquiry cache wipe.
              with suppress(Exception):
                await self._call(adapter_path, ADAPTER_IFACE, "StartDiscovery")

              found_fresh = False
              deadline = time.monotonic() + 20.0
              while time.monotonic() < deadline:
                cur_props = await self._device_props(path)
                if cur_props.get("RSSI") is not None:
                  last_rssi = cur_props.get("RSSI")
                  found_fresh = True
                  break
                await asyncio.sleep(0.2)

              with suppress(Exception):
                await self._call(adapter_path, ADAPTER_IFACE, "StopDiscovery")
              await asyncio.sleep(0.08)
              if not found_fresh:
                raise RuntimeError(
                  "컨트롤러 신호가 감지되지 않습니다. 컨트롤러 상단 SYNC(페어링) 버튼을 "
                  "LED가 좌우로 빠르게 흐를 때까지 길게 누른 뒤 다시 시도해 주세요."
                )
              path = await self._locate(norm)
            elif not paired:
              self.pair_state = {
                "state": "preparing",
                "address": norm,
                "message": "컨트롤러 신호 탐색 중... 상단 SYNC 버튼을 LED가 좌우로 흐를 때까지 길게 눌러주세요.",
              }
              await self._set_adapter_pairable(adapter_path, discoverable=False)
              with suppress(Exception):
                await self._call(adapter_path, ADAPTER_IFACE, "StopDiscovery")
              await asyncio.sleep(0.15)
              transport = "bredr" if known_bredr else "auto"
              with suppress(Exception):
                await self._call(
                  adapter_path,
                  ADAPTER_IFACE,
                  "SetDiscoveryFilter",
                  "a{sv}",
                  ({"Transport": ("s", transport), "DuplicateData": ("b", True)},),
                )
              with suppress(Exception):
                await self._call(adapter_path, ADAPTER_IFACE, "StartDiscovery")

              widened = (transport == "auto")
              deadline = time.monotonic() + 20.0
              widen_at = time.monotonic() + 8.0
              while time.monotonic() < deadline:
                if not widened and time.monotonic() >= widen_at:
                  widened = True
                  with suppress(Exception):
                    await self._call(adapter_path, ADAPTER_IFACE, "StopDiscovery")
                  await asyncio.sleep(0.15)
                  with suppress(Exception):
                    await self._call(
                      adapter_path,
                      ADAPTER_IFACE,
                      "SetDiscoveryFilter",
                      "a{sv}",
                      ({"Transport": ("s", "auto"), "DuplicateData": ("b", True)},),
                    )
                  with suppress(Exception):
                    await self._call(adapter_path, ADAPTER_IFACE, "StartDiscovery")
                with suppress(ValueError):
                  path = await self._locate(norm)
                  break
                await asyncio.sleep(0.25)

              # Preserve inquiry clock_offset by NOT clearing discovery filter until finally.
              await self.stop_scan(drain_s=0.15, clear_filter=False)
              await self._set_adapter_pairable(adapter_path, discoverable=False)

              if path is None:
                raise RuntimeError(
                  "컨트롤러 신호가 감지되지 않습니다. 컨트롤러 상단 SYNC(페어링) 버튼을 "
                  "LED가 좌우로 빠르게 흐를 때까지 길게 누른 뒤 다시 시도해 주세요."
                )
              path = await self._locate(norm)
            else:
              await self.stop_scan(drain_s=0.15, clear_filter=False)
              await self._set_adapter_pairable(adapter_path, discoverable=False)

            self._target_path = path
            props = await self._device_props(path)
            dev_name = str(props.get("Name") or props.get("Alias") or dev_name_hint or "Pro Controller")
            paired = bool(props.get("Paired", False))
            if props.get("RSSI") is not None:
              last_rssi = props.get("RSSI")
            known_bredr = known_bredr or _is_known_bredr(props, norm)

            # Pause kernel's 50% passive LE background scan while negotiating Classic BR/EDR HID.
            if known_bredr:
              _set_le_passive_scan(False)
              le_scan_paused = True

            # Do NOT set Trusted=True before real HID connection succeeds (avoids stale unbonded cache).
            pair_exc = None
            hid_connected = False
            bridge_used = False
            if is_switch_pro:
              # Zero-SDP, zero-0xA2-output direct L2CAP -> /dev/uhid with Windows-PC-exact SSP
              # (SSP=1, SC=0, Bondable=1, Connectable=1, Class=0x000104, DisplayYesNo, General Bonding 0x04).
              _ensure_hci_windows_compat_ssp()
              await self._set_adapter_pairable(adapter_path, discoverable=False)
              _prepare_hci_radio()
              await self._ensure_agent(force_refresh=True)

              self.pair_state = {
                "state": "pairing",
                "address": norm,
                "message": "Switch Pro 보안 페어링(SSP General Bonding) 및 HID 연결 중...",
              }
              proc = _start_uhid_bridge(norm, dev_name, sec_mode="medium", switch_pro=True)
              deadline_b = time.monotonic() + 12.0
              while time.monotonic() < deadline_b:
                if proc.poll() is not None:
                  break
                uhid_st = _read_uhid_status()
                live_s = bt_gamepad.sample_once(cfg)
                if live_s.get("connected") or (uhid_st and uhid_st.get("connected")):
                  hid_connected = True
                  bridge_used = True
                  break
                await asyncio.sleep(0.2)

              if not hid_connected:
                fail_st = bt_uhid_bridge.read_status(max_age_s=10.0) or {}
                fail_errno = int(fail_st.get("errno", 0) or 0)
                if fail_st.get("error"):
                  pair_exc = RuntimeError(f"L2CAP HID 연결 실패 (errno={fail_errno}): {fail_st.get('error')}")
            elif known_bredr and not paired:
              # Stage 1: BlueZ unbonded Connect (succeeds cleanly on compliant Classic HID pads).
              self.pair_state = {
                "state": "connecting",
                "address": norm,
                "message": "클래식 HID 직접 연결 중 (무인증 고속 모드)...",
              }
              call_ok = False
              try:
                await self._call(path, DEVICE_IFACE, "Connect", timeout=9.0)
                call_ok = True
              except Exception as exc:
                if "AlreadyConnected" in str(exc):
                  call_ok = True
                else:
                  pair_exc = exc
              props = await self._device_props(path)
              live_s = bt_gamepad.sample_once(cfg)
              hid_connected = _is_hid_profile_connected(props, call_ok, live_s)

              # Stage 2: Direct L2CAP (PSM 0x11/0x13) -> /dev/uhid bridge (bypasses BlueZ SDP EIO 5!).
              if not hid_connected:
                self.pair_state = {
                  "state": "connecting",
                  "address": norm,
                  "message": "직접 HID 채널(L2CAP→UHID) 연결 중...",
                }
                proc = _start_uhid_bridge(norm, dev_name)
                deadline_b = time.monotonic() + 9.0
                while time.monotonic() < deadline_b:
                  if proc.poll() is not None:
                    break
                  uhid_st = _read_uhid_status()
                  live_s = bt_gamepad.sample_once(cfg)
                  if live_s.get("connected") or (uhid_st and uhid_st.get("connected")):
                    hid_connected = True
                    bridge_used = True
                    break
                  await asyncio.sleep(0.25)

              # Stage 3: SSP Just Works bonding fallback for encryption-mandatory BR/EDR gamepads (e.g. Xbox).
              if not hid_connected:
                self.pair_state = {
                  "state": "pairing",
                  "address": norm,
                  "message": "컨트롤러 보안 페어링(Just Works) 시도 중...",
                }
                try:
                  await self._call(path, DEVICE_IFACE, "Pair", timeout=16.0)
                except Exception as exc:
                  if "AlreadyExists" in str(exc):
                    paired = True
                  else:
                    pair_exc = exc
                props = await self._device_props(path)
                paired = paired or bool(props.get("Paired", False))
                call_ok2 = False
                try:
                  await self._call(path, DEVICE_IFACE, "Connect", timeout=10.0)
                  call_ok2 = True
                except Exception as exc:
                  if "AlreadyConnected" in str(exc):
                    call_ok2 = True
                props = await self._device_props(path)
                hid_connected = _is_hid_profile_connected(props, call_ok2, bt_gamepad.sample_once(cfg))
                if not hid_connected:
                  proc = _start_uhid_bridge(norm, dev_name)
                  deadline_b = time.monotonic() + 8.0
                  while time.monotonic() < deadline_b:
                    if proc.poll() is not None:
                      break
                    uhid_st = _read_uhid_status()
                    if bt_gamepad.sample_once(cfg).get("connected") or (uhid_st and uhid_st.get("connected")):
                      hid_connected = True
                      bridge_used = True
                      break
                    await asyncio.sleep(0.25)
            else:
              # BLE HOGP controllers or already-paired BR/EDR controllers.
              if not paired:
                self.pair_state = {
                  "state": "pairing",
                  "address": norm,
                  "message": "컨트롤러 인증(Just Works) 진행 중...",
                }
                try:
                  await self._call(path, DEVICE_IFACE, "Pair", timeout=20.0)
                except Exception as exc:
                  if "AlreadyExists" in str(exc):
                    paired = True
                  else:
                    pair_exc = exc
                props = await self._device_props(path)
                paired = paired or bool(props.get("Paired", False))

              self.pair_state = {"state": "connecting", "address": norm, "message": "HID 입력 채널 연결 중..."}
              call_ok = False
              try:
                await self._call(path, DEVICE_IFACE, "Connect", timeout=15.0)
                call_ok = True
              except Exception as conn_exc:
                if "AlreadyConnected" in str(conn_exc):
                  call_ok = True
                else:
                  with suppress(Exception):
                    await self._call(path, DEVICE_IFACE, "ConnectProfile", "s", (HID_PROFILE_UUID,), timeout=12.0)
                    call_ok = True
              props = await self._device_props(path)
              hid_connected = _is_hid_profile_connected(props, call_ok, bt_gamepad.sample_once(cfg))

            # Final verification: hold LE scan paused across 1.5s stability window & wait for /dev/input/eventX.
            input_info = {}
            if hid_connected:
              if bridge_used:
                stab_deadline = time.monotonic() + 1.5
                while time.monotonic() < stab_deadline:
                  uhid_chk = _read_uhid_status()
                  if not (uhid_chk and uhid_chk.get("connected")):
                    hid_connected = False
                    if uhid_chk and uhid_chk.get("error"):
                      pair_exc = RuntimeError(f"연결 직후 끊어짐: {uhid_chk.get('error')}")
                    break
                  await asyncio.sleep(0.15)
              if hid_connected:
                input_deadline = time.monotonic() + 2.5
                while time.monotonic() < input_deadline:
                  input_info = bt_gamepad.sample_once(cfg)
                  if input_info.get("connected"):
                    break
                  await asyncio.sleep(0.25)

            uhid_final = _read_uhid_status()
            truly_connected = bool(
              input_info.get("connected")
              or (uhid_final and uhid_final.get("connected"))
              or _is_hid_profile_connected(await self._device_props(path), hid_connected, input_info)
            )
            if not truly_connected:
              weak_note = (
                f" (감지 신호가 매우 약함: {last_rssi} dBm — 콤마 기기 1m 이내로 가까이 이동 후 재시도 권장)"
                if isinstance(last_rssi, (int, float)) and last_rssi <= -90
                else ""
              )
              if pair_exc is not None:
                raise RuntimeError(_format_pair_error(pair_exc) + weak_note) from pair_exc
              raise RuntimeError("컨트롤러와 HID 입력 채널을 연결하지 못했습니다. SYNC 모드 상태에서 다시 시도해 주세요." + weak_note)

            with suppress(Exception):
              await self._call(path, "org.freedesktop.DBus.Properties", "Set", "ssv", (DEVICE_IFACE, "Trusted", ("b", True)))

            weak_tag = (
              f" · 약한 신호({last_rssi} dBm)"
              if isinstance(last_rssi, (int, float)) and last_rssi <= -90
              else ""
            )
            via_tag = " [UHID]" if bridge_used else ""
            if input_info.get("connected"):
              pad_name = input_info.get("name") or norm
              pad_profile = input_info.get("profile") or "evdev"
              msg = f"연결 완료{via_tag}: {pad_name} ({pad_profile}){weak_tag}"
            else:
              msg = f"HID 채널 연결 완료{via_tag} (입력 장치 등록 확인 중){weak_tag}"
            self.pair_state = {"state": "connected", "address": norm, "message": msg}
            return

          # Already-connected fast path
          input_info = bt_gamepad.sample_once(cfg)
          pad_name = input_info.get("name") or norm
          pad_profile = input_info.get("profile") or "evdev"
          self.pair_state = {"state": "connected", "address": norm, "message": f"이미 연결됨: {pad_name} ({pad_profile})"}
      except Exception as exc:
        self.pair_state = {"state": "error", "address": norm, "error": str(exc)}
      finally:
        if adapter_path:
          with suppress(Exception):
            await self._call(adapter_path, ADAPTER_IFACE, "SetDiscoveryFilter", "a{sv}", ({},))
        if ssp_disabled and (not bridge_used or not used_power_cycle):
          with suppress(Exception):
            _set_hci_ssp_mode(True, disable_sc=True)
        if le_scan_paused:
          _set_le_passive_scan(True)
        # Keep btmon running until its 28s timeout when hid_connected succeeded so post-connect frames are captured.
        if (not hid_connected) and btmon_proc is not None and btmon_proc.poll() is None:
          with suppress(Exception):
            btmon_proc.terminate()
        self._pairing_active = False
        self._target_path = None

    self._pair_task = asyncio.create_task(_run_pair())
    return dict(self.pair_state)

  async def device_action(self, mac: str, action: str) -> None:
    if action not in ("connect", "disconnect", "forget"):
      raise ValueError("지원하지 않는 동작입니다.")
    norm = bt_gamepad.normalize_mac(mac)
    if action == "forget":
      _stop_uhid_bridge(norm)
      self._seen_devices.pop(norm, None)
      path = await self._locate(norm)
      adapter_path = path.rsplit("/", 1)[0]
      await self._call(adapter_path, ADAPTER_IFACE, "RemoveDevice", "o", (path,))
      if _read_hci_ssp_enabled() is False:
        _set_hci_ssp_mode(True, disable_sc=True)
    elif action == "connect":
      with _pause_b1_discovery():
        _ensure_radio_powered()
        restarted = _ensure_classic_hid_input_conf()
        if restarted:
          await self._reset_router()
        objects = await self._objects()
        adapters = [p for p, ifaces in objects.items() if ADAPTER_IFACE in ifaces]
        for adapter_path in adapters:
          await self._set_adapter_pairable(adapter_path, discoverable=False)
        _prepare_hci_radio()
        await self.stop_scan(drain_s=0.25)
        path = await self._locate(norm)
        props = await self._device_props(path)
        dev_name = str(props.get("Name") or props.get("Alias") or "Pro Controller")
        cfg, _ = bt_gamepad.read_config_file(bt_gamepad.CONFIG_PATH)
        if _is_switch_pro_device(props, norm, dev_name):
          adapter_mac = str(_props(objects[adapters[0]][ADAPTER_IFACE]).get("Address", "")) if adapters else ""
          if adapter_mac:
            _ensure_switch_pro_sdp_seeded(adapter_mac, norm, dev_name)
          _ensure_hci_windows_compat_ssp()
          if adapters:
            await self._set_adapter_pairable(adapters[0], discoverable=False)
          _prepare_hci_radio()
          await self._ensure_agent(force_refresh=True)
          _set_le_passive_scan(False)
          connected_ok = False
          try:
            proc = _start_uhid_bridge(norm, dev_name, sec_mode="medium", switch_pro=True)
            deadline_b = time.monotonic() + 12.0
            while time.monotonic() < deadline_b:
              if proc.poll() is not None:
                break
              uhid_st = _read_uhid_status()
              if bt_gamepad.sample_once(cfg).get("connected") or (uhid_st and uhid_st.get("connected")):
                connected_ok = True
                break
              await asyncio.sleep(0.2)
            if connected_ok:
              stab_deadline = time.monotonic() + 1.5
              while time.monotonic() < stab_deadline:
                uhid_chk = _read_uhid_status()
                if not (uhid_chk and uhid_chk.get("connected")):
                  connected_ok = False
                  break
                await asyncio.sleep(0.15)
          finally:
            _set_le_passive_scan(True)
          if not connected_ok:
            raise RuntimeError("Switch Pro 컨트롤러와 HID 채널을 연결하지 못했습니다.")
        else:
          call_ok = False
          try:
            await self._call(path, DEVICE_IFACE, "Connect", timeout=12.0)
            call_ok = True
          except Exception as exc:
            if "AlreadyConnected" in str(exc):
              call_ok = True
          props = await self._device_props(path)
          if not _is_hid_profile_connected(props, call_ok, bt_gamepad.sample_once(cfg)):
            proc = _start_uhid_bridge(norm, dev_name)
            deadline_b = time.monotonic() + 8.0
            connected_ok = False
            while time.monotonic() < deadline_b:
              if proc.poll() is not None:
                break
              uhid_st = _read_uhid_status()
              if bt_gamepad.sample_once(cfg).get("connected") or (uhid_st and uhid_st.get("connected")):
                connected_ok = True
                break
              await asyncio.sleep(0.25)
            if not connected_ok:
              await self._call(path, DEVICE_IFACE, "ConnectProfile", "s", (HID_PROFILE_UUID,), timeout=12.0)
        with suppress(Exception):
          await self._call(path, "org.freedesktop.DBus.Properties", "Set", "ssv", (DEVICE_IFACE, "Trusted", ("b", True)))
    else:
      _stop_uhid_bridge(norm)
      with suppress(Exception):
        path = await self._locate(norm)
        await self._call(path, DEVICE_IFACE, "Disconnect", timeout=15.0)
      if _read_hci_ssp_enabled() is False:
        _set_hci_ssp_mode(True, disable_sc=True)


class BtJoystickManager:
  """Thread-safe facade consumed by creep_fix_web.py (:7001)."""

  def __init__(self) -> None:
    self._lock = threading.Lock()
    self._loop: asyncio.AbstractEventLoop | None = None
    self._thread: threading.Thread | None = None
    self._client = _AsyncBluezClient()
    self._lan_server = lan_joystick.LanJoystickServer()
    self._bluez_cache: dict = {"adapters": [], "devices": [], "pair": {"state": "idle"}, "ts": 0.0, "error": ""}

  def start_lan_server(self, port: int = lan_joystick.DEFAULT_UDP_PORT) -> bool:
    return self._lan_server.start(port=port)

  def stop_lan_server(self) -> None:
    self._lan_server.stop()

  def create_remote_session(self, client_ip: str, body: dict | None = None) -> dict:
    payload = body if isinstance(body, dict) else {}
    device_name = str(payload.get("device_name") or payload.get("dev") or "GRT Portal").strip()
    self._lan_server.start()
    sess = self._lan_server.create_session(client_ip=client_ip, device_name=device_name)
    cfg, _ = self.get_config()
    return {
      "ok": True,
      "sid": sess["sid"],
      "udp_port": self._lan_server.port,
      "joystick_mode": _read_param_bool("JoystickDebugMode"),
      "is_onroad": _read_param_bool("IsOnroad"),
      "config": cfg,
      "specs": self._serialize_specs(),
    }

  def handle_remote_input(self, client_ip: str, body: dict | None = None) -> tuple[int, dict]:
    return self._lan_server.process_packet(body if isinstance(body, dict) else {}, client_ip)

  def serve_camera(self, handler, body: dict) -> None:
    from openpilot.selfdrive.carrot.server.joystick_camera import serve_preview
    peer = str(handler.client_address[0])
    serve_preview(handler, body, lambda sid: self._lan_server.camera_session_active(sid, peer) and _read_param_bool("IsOnroad"),
                  lambda: _read_param_bool("CarrotVisionEnabled"))

  def _ensure_loop(self) -> asyncio.AbstractEventLoop:
    with self._lock:
      if self._loop is None or not self._loop.is_running():
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _runner():
          asyncio.set_event_loop(loop)
          ready.set()
          loop.run_forever()

        t = threading.Thread(target=_runner, daemon=True, name="bt_joystick_bluez")
        t.start()
        ready.wait(2.0)
        self._loop = loop
        self._thread = t
      return self._loop

  def _run(self, coro, timeout: float = 12.0):
    loop = self._ensure_loop()
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    return fut.result(timeout=timeout)

  def _serialize_specs(self) -> list[dict]:
    return [
      {
        "key": key,
        "min": lo,
        "max": hi,
        "step": step,
        "unit": unit,
        "scale": scale,
        "label": label,
      }
      for key, lo, hi, step, unit, scale, label in bt_gamepad.CONFIG_SPECS
    ]

  def get_config(self) -> tuple[dict, float | None]:
    return bt_gamepad.read_config_file(bt_gamepad.CONFIG_PATH)

  def save_config(self, raw: dict) -> tuple[dict, float]:
    cfg = bt_gamepad.normalize_config(raw)
    mtime = _write_json_atomic(bt_gamepad.CONFIG_PATH, cfg)
    return cfg, mtime

  def reset_config(self) -> tuple[dict, float]:
    cfg = dict(bt_gamepad.DEFAULT_CONFIG)
    mtime = _write_json_atomic(bt_gamepad.CONFIG_PATH, cfg)
    return cfg, mtime

  def set_joystick_mode(self, enabled: bool) -> dict:
    want = bool(enabled)
    is_onroad, v_ego, sd_enabled = _read_vehicle_safety_state()
    if is_onroad and (v_ego > 0.3 or sd_enabled):
      raise RuntimeError("주행 중이거나 크루즈 활성 상태에서는 조이스틱 시험 모드를 전환할 수 없습니다. 정차·해제 후 시도하세요.")
    _write_param_bool("JoystickDebugMode", want)
    if want:
      _write_param_bool("LongitudinalManeuverMode", False)
    return {
      "joystick_mode": _read_param_bool("JoystickDebugMode"),
      "is_onroad": is_onroad,
      "notice": (
        "조이스틱 시험 모드를 켰습니다. 온로드 전환 시 활성화되며 시동을 끄면 자동 해제됩니다."
        if want else "조이스틱 시험 모드를 껐습니다."
      ),
    }

  def get_status(self) -> dict:
    cfg, mtime = self.get_config()
    now = time.monotonic()
    # Refresh BlueZ snapshot at most once per 1.0s so 250ms live input polling stays lightweight.
    if now - float(self._bluez_cache.get("ts", 0.0)) >= 1.0:
      try:
        snap = self._run(self._client.snapshot(), timeout=3.0)
        self._bluez_cache = {**snap, "ts": now, "error": ""}
      except Exception as exc:
        self._bluez_cache = {
          "adapters": self._bluez_cache.get("adapters", []),
          "devices": self._bluez_cache.get("devices", []),
          "pair": dict(self._client.pair_state),
          "ts": now,
          "error": str(exc),
        }

    live = _read_live_shm_status()
    if live is None:
      live = bt_gamepad.sample_once(cfg)
      live["source"] = "preview"
    else:
      live["source"] = "onroad"

    # Clear stale "connected" pair_state if the controller dropped after pairing.
    if (not self._client._pairing_active) and self._client.pair_state.get("state") == "connected":
      pair_addr = bt_gamepad.normalize_mac(self._client.pair_state.get("address", ""))
      devices_now = self._bluez_cache.get("devices", []) or []
      dev_connected = any(
        bt_gamepad.normalize_mac(d.get("address", "")) == pair_addr and bool(d.get("connected"))
        for d in devices_now
      ) if pair_addr else False
      if not bool(live.get("connected")) and not dev_connected:
        uhid_last = bt_uhid_bridge.read_status(max_age_s=30.0)
        if uhid_last and not uhid_last.get("connected") and uhid_last.get("error"):
          self._client.pair_state = {
            "state": "idle",
            "address": pair_addr,
            "message": f"연결이 해제되었습니다 ({uhid_last.get('error')}).",
          }
        else:
          self._client.pair_state = {"state": "idle"}

    is_onroad = _read_param_bool("IsOnroad")
    return {
      "ok": True,
      "joystick_mode": _read_param_bool("JoystickDebugMode"),
      "is_onroad": is_onroad,
      "config": cfg,
      "defaults": dict(bt_gamepad.DEFAULT_CONFIG),
      "specs": self._serialize_specs(),
      "config_path": bt_gamepad.CONFIG_PATH,
      "updated_at": mtime,
      "live": live,
      "lan_remote": self._lan_server.get_client_summary(now),
      "bluez": {
        "adapters": self._bluez_cache.get("adapters", []),
        "devices": self._bluez_cache.get("devices", []),
        "pair": dict(self._client.pair_state),
        "error": self._bluez_cache.get("error", ""),
      },
      "server_ts": round(time.time(), 3),
    }

  def start_scan(self) -> dict:
    self._run(self._client.start_scan(20.0), timeout=12.0)
    self._bluez_cache["ts"] = 0.0
    return {"ok": True, "notice": "20초 동안 주변 블루투스 컨트롤러를 검색합니다."}

  def pair_and_connect(self, mac: str) -> dict:
    state = self._run(self._client.pair_and_connect(mac), timeout=8.0)
    self._bluez_cache["ts"] = 0.0
    return {"ok": True, "pair": state, "notice": f"{bt_gamepad.normalize_mac(mac)} 페어링·연결을 시작했습니다."}

  def device_action(self, mac: str, action: str) -> dict:
    self._run(self._client.device_action(mac, action), timeout=25.0)
    self._bluez_cache["ts"] = 0.0
    labels = {"connect": "연결했습니다.", "disconnect": "연결을 해제했습니다.", "forget": "등록을 삭제했습니다."}
    return {"ok": True, "notice": f"{bt_gamepad.normalize_mac(mac)} {labels.get(action, '완료했습니다.')}"}
