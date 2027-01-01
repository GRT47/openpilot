"""BlueZ pairing manager and live status bridge for Bluetooth gamepad testing (:7001)."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import os
import subprocess
import tempfile
import threading
import time
import uuid

from openpilot.tools.joystick import bt_gamepad

AGENT_PATH = "/org/carrot/JoystickBluetoothAgent"
DEVICE_IFACE = "org.bluez.Device1"
ADAPTER_IFACE = "org.bluez.Adapter1"
ALLOWED_SERVICE_PREFIXES = (
  "00001124-",  # HID
  "00001812-",  # HOGP (BLE HID)
  "00001200-",  # PnP Information
  "0000180f-",  # Battery Service
  "00001800-",  # Generic Access
  "00001801-",  # Generic Attribute
  "0000180a-",  # Device Information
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
  try:
    subprocess.run(["sudo", "-n", "mkdir", "-p", "/data/bluetooth"], check=False, timeout=3, capture_output=True)
    subprocess.run(["sudo", "-n", "touch", "/data/bluetooth/ENABLED"], check=False, timeout=3, capture_output=True)
    subprocess.run(["sudo", "-n", "systemctl", "start", "carrot-bluetooth-radio"], check=False, timeout=8, capture_output=True)
  except Exception:
    pass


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
    self.pair_state: dict = {"state": "idle"}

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
    msg = new_method_call(DBusAddress(path, bus_name="org.bluez", interface=iface), method, sig, body)
    return unwrap_msg(await asyncio.wait_for(self._router.send_and_get_reply(msg), timeout))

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
          if sender != self._owner or iface != "org.bluez.Agent1":
            reply = new_error(message, "org.bluez.Error.Rejected")
          elif method in ("Cancel", "Release"):
            reply = new_method_return(message)
          elif not self._target_path or not message.body or message.body[0] != self._target_path:
            reply = new_error(message, "org.bluez.Error.Rejected")
          elif method in ("RequestAuthorization", "RequestConfirmation"):
            reply = new_method_return(message)
          elif method == "AuthorizeService":
            svc_uuid = str(message.body[1]).lower() if len(message.body) > 1 else ""
            if any(svc_uuid.startswith(p) for p in ALLOWED_SERVICE_PREFIXES):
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

  async def snapshot(self) -> dict:
    reserved = bt_gamepad.read_reserved_carrot_bt_macs()
    adapters = []
    devices = []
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
        name = str(p.get("Name") or p.get("Alias") or mac)
        uuids = list(p.get("UUIDs", []) or [])
        icon = str(p.get("Icon", "") or "")
        battery = _props(ifaces.get("org.bluez.Battery1", {})).get("Percentage")
        devices.append({
          "address": mac,
          "name": name,
          "paired": bool(p.get("Paired", False)),
          "connected": bool(p.get("Connected", False)),
          "trusted": bool(p.get("Trusted", False)),
          "rssi": p.get("RSSI"),
          "battery": int(battery) if isinstance(battery, (int, float)) else None,
          "is_gamepad": _is_gamepad_device(name, uuids, icon),
          "is_carrot_remote": mac in reserved,
        })
    devices.sort(key=lambda d: (
      not d["connected"],
      not d["paired"],
      not d["is_gamepad"],
      d["is_carrot_remote"],
      -(d["rssi"] if isinstance(d["rssi"], (int, float)) else -999),
      d["name"].lower(),
    ))
    return {"adapters": adapters, "devices": devices, "pair": dict(self.pair_state)}

  async def start_scan(self, duration_s: float = 20.0) -> None:
    _ensure_radio_powered()
    objects = await self._objects()
    adapters = [p for p, ifaces in objects.items() if ADAPTER_IFACE in ifaces]
    if not adapters:
      raise RuntimeError("블루투스 어댑터를 찾을 수 없습니다.")
    adapter_path = adapters[0]
    with suppress(Exception):
      await self._call(adapter_path, "org.freedesktop.DBus.Properties", "Set", "ssv", (ADAPTER_IFACE, "Powered", ("b", True)))
    if self._scan_task and not self._scan_task.done():
      return
    with suppress(Exception):
      await self._call(adapter_path, ADAPTER_IFACE, "StartDiscovery")

    async def _stop_later():
      try:
        await asyncio.sleep(duration_s)
      finally:
        with suppress(Exception):
          await self._call(adapter_path, ADAPTER_IFACE, "StopDiscovery")

    self._scan_task = asyncio.create_task(_stop_later())

  async def pair_and_connect(self, mac: str) -> dict:
    from jeepney import DBusAddress, new_method_call
    from jeepney.wrappers import unwrap_msg
    norm = bt_gamepad.normalize_mac(mac)
    if not norm:
      raise ValueError("유효하지 않은 MAC 주소입니다.")
    if self._pair_task and not self._pair_task.done():
      raise RuntimeError("이미 다른 기기와 페어링이 진행 중입니다.")
    path = await self._locate(norm)
    if not self._agent_registered:
      owner_msg = new_method_call(
        DBusAddress("/org/freedesktop/DBus", bus_name="org.freedesktop.DBus", interface="org.freedesktop.DBus"),
        "GetNameOwner", "s", ("org.bluez",),
      )
      self._owner = unwrap_msg(await asyncio.wait_for(self._router.send_and_get_reply(owner_msg), 5))[0]
      await self._call("/org/bluez", "org.bluez.AgentManager1", "RegisterAgent", "os", (AGENT_PATH, "NoInputNoOutput"))
      self._agent_registered = True

    self._target_path = path
    self.pair_state = {"state": "pairing", "address": norm}

    async def _run_pair():
      try:
        await self._call(path, DEVICE_IFACE, "Pair", timeout=45.0)
        await self._call(path, "org.freedesktop.DBus.Properties", "Set", "ssv", (DEVICE_IFACE, "Trusted", ("b", True)))
        self.pair_state = {"state": "connecting", "address": norm}
        await self._call(path, DEVICE_IFACE, "Connect", timeout=20.0)
        self.pair_state = {"state": "connected", "address": norm}
      except Exception as exc:
        self.pair_state = {"state": "error", "address": norm, "error": str(exc)}
      finally:
        self._target_path = None

    self._pair_task = asyncio.create_task(_run_pair())
    return dict(self.pair_state)

  async def device_action(self, mac: str, action: str) -> None:
    if action not in ("connect", "disconnect", "forget"):
      raise ValueError("지원하지 않는 동작입니다.")
    path = await self._locate(mac)
    if action == "forget":
      adapter_path = path.rsplit("/", 1)[0]
      await self._call(adapter_path, ADAPTER_IFACE, "RemoveDevice", "o", (path,))
    elif action == "connect":
      with suppress(Exception):
        await self._call(path, "org.freedesktop.DBus.Properties", "Set", "ssv", (DEVICE_IFACE, "Trusted", ("b", True)))
      await self._call(path, DEVICE_IFACE, "Connect", timeout=20.0)
    else:
      await self._call(path, DEVICE_IFACE, "Disconnect", timeout=15.0)


class BtJoystickManager:
  """Thread-safe facade consumed by creep_fix_web.py (:7001)."""

  def __init__(self) -> None:
    self._lock = threading.Lock()
    self._loop: asyncio.AbstractEventLoop | None = None
    self._thread: threading.Thread | None = None
    self._client = _AsyncBluezClient()
    self._bluez_cache: dict = {"adapters": [], "devices": [], "pair": {"state": "idle"}, "ts": 0.0, "error": ""}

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
