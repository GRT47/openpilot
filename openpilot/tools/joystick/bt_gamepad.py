"""Universal evdev Bluetooth/USB gamepad reader and live config for openpilot joystick testing."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import subprocess
import time
import numpy as np

CONFIG_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "state",
  "bt_joystick_config.json",
)
LIVE_STATUS_PATH = "/dev/shm/carrot-bt-joystick.json"
CARROT_BT_CONFIG_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "bluetooth.json",
)

RELOAD_INTERVAL_S = 1.0
VALID_LAYOUTS = ("racing", "twinstick", "singlestick")
VALID_STEER_MODES = ("angle", "torque")

DEFAULT_CONFIG = {
  "layout_mode": "racing",
  "steer_mode": "angle",
  "deadman_required": True,
  "steer_invert": False,
  "preferred_mac": "",
  "max_steer_angle_deg": 120,
  "max_steer_rate_deg_s": 180,
  "max_torque_pct": 75,
  "max_accel_mps2": 12,
  "max_decel_mps2": 20,
  "max_speed_kph": 25,
  "deadzone_pct": 6,
  "expo_pct": 35,
}

CONFIG_SPECS = (
  ("max_steer_angle_deg", 30, 360, 10, "°", 1.0, "최대 목표 조향각 (각도 추종 모드)"),
  ("max_steer_rate_deg_s", 60, 360, 15, "°/s", 1.0, "핸들 목표 회전 속도 상한"),
  ("max_torque_pct", 20, 100, 5, "%", 1.0, "최대 조향 토크 제한"),
  ("max_accel_mps2", 3, 20, 1, "m/s²", 0.1, "최대 가속도 (악셀 100%)"),
  ("max_decel_mps2", 5, 35, 1, "m/s²", 0.1, "최대 감속도 (브레이크 100%)"),
  ("max_speed_kph", 5, 60, 5, "km/h", 1.0, "시험 최고 제한 속도"),
  ("deadzone_pct", 2, 20, 1, "%", 1.0, "스틱 중앙 데드존"),
  ("expo_pct", 0, 80, 5, "%", 1.0, "중앙 미세 조작 곡선 (Expo)"),
)

# Linux input event constants (explicit integers so pure helpers run cleanly on PC/Windows tests).
EV_KEY = 0x01
EV_ABS = 0x03

ABS_X = 0
ABS_Y = 1
ABS_Z = 2
ABS_RX = 3
ABS_RY = 4
ABS_RZ = 5
ABS_GAS = 9
ABS_BRAKE = 10
ABS_HAT0X = 16
ABS_HAT0Y = 17

BTN_TRIGGER = 288
BTN_THUMB = 289
BTN_THUMB2 = 290
BTN_TOP = 291
BTN_TOP2 = 292
BTN_PINKIE = 293
BTN_BASE = 294
BTN_BASE2 = 295
BTN_BASE3 = 296
BTN_BASE4 = 297

BTN_SOUTH = 304
BTN_EAST = 305
BTN_C = 306
BTN_NORTH = 307
BTN_WEST = 308
BTN_Z = 309
BTN_TL = 310
BTN_TR = 311
BTN_TL2 = 312
BTN_TR2 = 313
BTN_SELECT = 314
BTN_START = 315
BTN_MODE = 316
BTN_THUMBL = 317
BTN_THUMBR = 318
BTN_TOUCH = 330

_GAMEPAD_BTN_CODES = set(range(288, 304)) | set(range(304, 319))
_MAC_RE = re.compile(r"^(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
_DIGITAL_RAMP_UP_PER_S = 2.0
_DIGITAL_RAMP_DOWN_PER_S = 4.0


def _clamp_int(val, lo: int, hi: int, default: int) -> int:
  try:
    if isinstance(val, bool):
      return default
    v = float(val)
    if not math.isfinite(v):
      return default
    n = int(round(v))
  except (TypeError, ValueError):
    return default
  return max(lo, min(hi, n))


def normalize_mac(raw) -> str:
  text = str(raw or "").strip().upper()
  return text if _MAC_RE.match(text) else ""


def normalize_config(raw) -> dict:
  src = raw if isinstance(raw, dict) else {}
  out = dict(DEFAULT_CONFIG)
  layout = str(src.get("layout_mode", out["layout_mode"])).strip().lower()
  if layout in VALID_LAYOUTS:
    out["layout_mode"] = layout
  steer_mode = str(src.get("steer_mode", out["steer_mode"])).strip().lower()
  if steer_mode in VALID_STEER_MODES:
    out["steer_mode"] = steer_mode
  out["deadman_required"] = bool(src.get("deadman_required", out["deadman_required"]))
  out["steer_invert"] = bool(src.get("steer_invert", out["steer_invert"]))
  out["preferred_mac"] = normalize_mac(src.get("preferred_mac", ""))
  for key, lo, hi, *_ in CONFIG_SPECS:
    if key in src:
      out[key] = _clamp_int(src[key], lo, hi, out[key])
  return out


def read_config_file(path: str = CONFIG_PATH) -> tuple[dict, float | None]:
  try:
    st = os.stat(path)
    with open(path, "r", encoding="utf-8") as f:
      return normalize_config(json.load(f)), round(st.st_mtime, 3)
  except Exception:
    return dict(DEFAULT_CONFIG), None


class LiveJoystickConfig:
  def __init__(self, path: str = CONFIG_PATH, reload_interval_s: float = RELOAD_INTERVAL_S) -> None:
    self.path = path
    self.reload_interval_s = float(reload_interval_s)
    self._last_check_t = -self.reload_interval_s
    self._last_mtime_ns: int | None = None
    self._cfg = dict(DEFAULT_CONFIG)

  def get(self, now: float | None = None) -> dict:
    t = time.monotonic() if now is None else float(now)
    if (t - self._last_check_t) < self.reload_interval_s and self._last_mtime_ns is not None:
      return self._cfg
    self._last_check_t = t
    try:
      mtime_ns = os.stat(self.path).st_mtime_ns
    except OSError:
      mtime_ns = -1
    if mtime_ns != self._last_mtime_ns:
      self._last_mtime_ns = mtime_ns
      if mtime_ns > 0:
        cfg, _ = read_config_file(self.path)
        self._cfg = cfg
      else:
        self._cfg = dict(DEFAULT_CONFIG)
    return self._cfg


def read_reserved_carrot_bt_macs(path: str = CARROT_BT_CONFIG_PATH) -> set[str]:
  reserved: set[str] = set()
  try:
    with open(path, "r", encoding="utf-8") as f:
      raw = json.load(f)
    devices = raw.get("devices", {}) if isinstance(raw, dict) else {}
    if isinstance(devices, dict):
      for mac, info in devices.items():
        if isinstance(info, dict) and info.get("enabled", False):
          norm = normalize_mac(mac)
          if norm:
            reserved.add(norm)
  except Exception:
    pass
  return reserved


def apply_deadzone_and_expo(norm_val: float, deadzone: float, expo: float) -> float:
  v = float(norm_val)
  if not math.isfinite(v):
    return 0.0
  v = max(-1.0, min(1.0, v))
  dz = max(0.0, min(0.5, float(deadzone)))
  ex = max(0.0, min(1.0, float(expo)))
  mag = abs(v)
  if mag <= dz:
    return 0.0
  u = (mag - dz) / max(1e-6, 1.0 - dz)
  u = max(0.0, min(1.0, u))
  shaped = ex * (u ** 3) + (1.0 - ex) * u
  return math.copysign(shaped, v)


def normalize_stick_axis(raw_val: float, min_val: float, max_val: float) -> float:
  mid = 0.5 * (float(min_val) + float(max_val))
  span = max(1.0, 0.5 * (float(max_val) - float(min_val)))
  return float(np.clip((float(raw_val) - mid) / span, -1.0, 1.0))


def normalize_trigger_axis(raw_val: float, min_val: float, max_val: float) -> float:
  span = max(1.0, float(max_val) - float(min_val))
  return float(np.clip((float(raw_val) - float(min_val)) / span, 0.0, 1.0))


def detect_axis_profile(
  vendor: int,
  product: int,
  name: str,
  abs_ranges: dict[int, tuple[int, int]],
  key_codes: set[int],
) -> dict:
  steer_x = ABS_X if ABS_X in abs_ranges else (ABS_HAT0X if ABS_HAT0X in abs_ranges else None)
  left_y = ABS_Y if ABS_Y in abs_ranges else (ABS_HAT0Y if ABS_HAT0Y in abs_ranges else None)

  name_str = str(name or "")
  name_low = name_str.lower()
  if ABS_GAS in abs_ranges and ABS_BRAKE in abs_ranges:
    kind = "gas_brake_triggers"
    gas_axis = ABS_GAS
    brake_axis = ABS_BRAKE
    right_y = ABS_RY if ABS_RY in abs_ranges else (ABS_RZ if ABS_RZ in abs_ranges else None)
  elif (
    int(vendor) == 0x054C
    and ABS_RX in abs_ranges
    and ABS_RY in abs_ranges
    and abs_ranges[ABS_RX][0] == 0
    and abs_ranges[ABS_RX][1] == 255
    and ABS_Z in abs_ranges
    and ABS_RZ in abs_ranges
    and BTN_TL2 in key_codes
    and BTN_C in key_codes
    and "Wireless Controller" in name_str
  ):
    # Legacy raw Sony DualShock/DualSense HID mapping
    kind = "sony_legacy_hid"
    gas_axis = ABS_RY
    brake_axis = ABS_RX
    right_y = ABS_RZ
  elif ABS_RZ in abs_ranges and ABS_Z in abs_ranges:
    kind = "standard_rz_z"
    gas_axis = ABS_RZ
    brake_axis = ABS_Z
    right_y = ABS_RY if ABS_RY in abs_ranges else None
  else:
    kind = "digital_triggers"
    gas_axis = None
    brake_axis = None
    right_y = ABS_RY if ABS_RY in abs_ranges else (ABS_RZ if ABS_RZ in abs_ranges else None)

  # Kernel hid-generic (no hid-nintendo / hid-sony) emits BTN_JOYSTICK (288..297).
  hid_generic_joy = (BTN_TRIGGER in key_codes) and (BTN_SOUTH not in key_codes)
  stick_scale = 1.0
  if hid_generic_joy and (int(vendor) == 0x057E or "pro controller" in name_low or "joy-con" in name_low):
    kind = "switch_pro_hid_generic"
    # Switch Pro uses digital ZL/ZR buttons; ABS_Z/ABS_RZ are the right analog stick under hid-generic.
    gas_axis = None
    brake_axis = None
    right_y = ABS_RZ if ABS_RZ in abs_ranges else right_y
    deadman_keys = (BTN_TOP2, BTN_TL)
    gas_keys = (BTN_BASE2, BTN_TR2)
    brake_keys = (BTN_BASE, BTN_TL2)
    engage_keys = (BTN_TRIGGER, BTN_BASE4, BTN_SOUTH, BTN_START)
    cancel_keys = (BTN_THUMB, BTN_EAST)
    if abs_ranges.get(ABS_X) == (0, 65535):
      stick_scale = 1.32
  elif (
    (int(vendor) == 0x057E or "pro controller" in name_low or "joy-con" in name_low)
    and BTN_SOUTH in key_codes
    and BTN_C in key_codes
    and ABS_GAS not in abs_ranges
  ):
    # Switch Pro 0x3F report descriptor declaring Usage Game Pad (05 01 09 05) under hid-generic.
    kind = "switch_pro_gamepad_hid"
    gas_axis = None
    brake_axis = None
    right_y = ABS_RY if ABS_RY in abs_ranges else right_y
    deadman_keys = (BTN_WEST,)   # L (308)
    gas_keys = (BTN_TR,)         # ZR (311)
    brake_keys = (BTN_TL,)       # ZL (310)
    engage_keys = (BTN_SOUTH, BTN_TR2, BTN_START)  # B bottom (304), Plus (313)
    cancel_keys = (BTN_EAST,)    # A right (305)
    if abs_ranges.get(ABS_X) == (0, 65535):
      stick_scale = 1.32
  elif hid_generic_joy and int(vendor) == 0x054C:
    kind = "sony_hid_generic"
    # Raw hid-generic Sony exposes right stick on ABS_Z/ABS_RZ and digital fallback buttons on 294/295 unless RX/RY exist.
    if ABS_RX in abs_ranges and ABS_RY in abs_ranges and abs_ranges[ABS_RX] == (0, 255):
      gas_axis = ABS_RY
      brake_axis = ABS_RX
      right_y = ABS_RZ if ABS_RZ in abs_ranges else right_y
    else:
      gas_axis = None
      brake_axis = None
      right_y = ABS_RZ if ABS_RZ in abs_ranges else right_y
    deadman_keys = (BTN_TOP2, BTN_TL)
    gas_keys = (BTN_BASE2, BTN_TR2)
    brake_keys = (BTN_BASE, BTN_TL2)
    engage_keys = (BTN_THUMB, BTN_BASE4, BTN_SOUTH, BTN_START)
    cancel_keys = (BTN_THUMB2, BTN_EAST)
  elif hid_generic_joy:
    kind = "dinput_hid_generic"
    deadman_keys = (BTN_TOP2, BTN_TL)
    gas_keys = (BTN_BASE2, BTN_TR2)
    brake_keys = (BTN_BASE, BTN_TL2)
    engage_keys = (BTN_TRIGGER, BTN_THUMB, BTN_BASE4, BTN_SOUTH, BTN_START)
    cancel_keys = (BTN_THUMB2, BTN_EAST)
  else:
    deadman_keys = (BTN_TL,)
    gas_keys = (BTN_TR2,)
    brake_keys = (BTN_TL2,)
    engage_keys = (BTN_SOUTH, BTN_START)
    cancel_keys = (BTN_EAST,)

  return {
    "kind": kind,
    "vendor": int(vendor),
    "product": int(product),
    "name": name_str,
    "steer_x": steer_x,
    "left_y": left_y,
    "right_y": right_y,
    "gas_axis": gas_axis,
    "brake_axis": brake_axis,
    "stick_scale": stick_scale,
    "deadman_keys": deadman_keys,
    "gas_keys": gas_keys,
    "brake_keys": brake_keys,
    "engage_keys": engage_keys,
    "cancel_keys": cancel_keys,
    "has_hat_x": ABS_HAT0X in abs_ranges,
    "has_hat_y": ABS_HAT0Y in abs_ranges,
    "has_digital_triggers": any(k in key_codes for k in (gas_keys + brake_keys)),
  }


def compute_gamepad_command(
  profile: dict,
  abs_values: dict[int, float],
  abs_ranges: dict[int, tuple[int, int]],
  active_keys: set[int],
  cfg: dict,
  digital_gas_ramp: float = 0.0,
  digital_brake_ramp: float = 0.0,
) -> dict:
  dz = float(cfg.get("deadzone_pct", 6)) * 0.01
  ex = float(cfg.get("expo_pct", 35)) * 0.01
  stick_scale = float(profile.get("stick_scale", 1.0))
  gas_keys = tuple(profile.get("gas_keys", (BTN_TR2,)))
  brake_keys = tuple(profile.get("brake_keys", (BTN_TL2,)))
  deadman_keys = tuple(profile.get("deadman_keys", (BTN_TL,)))
  engage_keys = tuple(profile.get("engage_keys", (BTN_SOUTH, BTN_START)))
  cancel_keys = tuple(profile.get("cancel_keys", (BTN_EAST,)))

  layout = str(cfg.get("layout_mode", "racing")).strip().lower()
  if layout not in VALID_LAYOUTS:
    layout = "racing"

  # Steering: Left = +1.0, Right = -1.0 (inverted when steer_invert is True).
  steer_raw_norm = 0.0
  sx = profile.get("steer_x")
  if sx is not None and sx in abs_ranges:
    lo, hi = abs_ranges[sx]
    val = abs_values.get(sx, 0.5 * (lo + hi))
    if sx == ABS_HAT0X:
      steer_raw_norm = -float(np.clip(val, -1.0, 1.0))
    else:
      steer_raw_norm = float(np.clip(-normalize_stick_axis(val, lo, hi) * stick_scale, -1.0, 1.0))
  steer_norm = apply_deadzone_and_expo(steer_raw_norm, dz, ex)
  if abs(steer_norm) < 1e-6 and profile.get("has_hat_x") and sx != ABS_HAT0X:
    hat_x = float(abs_values.get(ABS_HAT0X, 0.0))
    if abs(hat_x) > 0.5:
      steer_norm = -math.copysign(1.0, hat_x)
  if cfg.get("steer_invert", False):
    steer_norm = -steer_norm

  gas_norm = 0.0
  brake_norm = 0.0
  if layout == "racing":
    ga = profile.get("gas_axis")
    ba = profile.get("brake_axis")
    if ga is not None and ga in abs_ranges:
      lo, hi = abs_ranges[ga]
      gas_norm = normalize_trigger_axis(abs_values.get(ga, lo), lo, hi)
      gas_norm = apply_deadzone_and_expo(gas_norm, min(dz, 0.05), ex * 0.5)
    elif any(k in active_keys for k in gas_keys) or digital_gas_ramp > 0.0:
      gas_norm = float(np.clip(digital_gas_ramp, 0.0, 1.0))

    if ba is not None and ba in abs_ranges:
      lo, hi = abs_ranges[ba]
      brake_norm = normalize_trigger_axis(abs_values.get(ba, lo), lo, hi)
      brake_norm = apply_deadzone_and_expo(brake_norm, min(dz, 0.04), ex * 0.5)
    elif any(k in active_keys for k in brake_keys) or digital_brake_ramp > 0.0:
      brake_norm = float(np.clip(digital_brake_ramp, 0.0, 1.0))
  else:
    axis_code = profile.get("right_y") if layout == "twinstick" else profile.get("left_y")
    if axis_code is not None and axis_code in abs_ranges:
      lo, hi = abs_ranges[axis_code]
      val = abs_values.get(axis_code, 0.5 * (lo + hi))
      # Stick up is negative in Linux evdev -> positive gas.
      y_norm = float(np.clip(-normalize_stick_axis(val, lo, hi) * stick_scale, -1.0, 1.0))
      y_shaped = apply_deadzone_and_expo(y_norm, dz, ex)
      if y_shaped > 0.0:
        gas_norm = y_shaped
      elif y_shaped < 0.0:
        brake_norm = -y_shaped

  # Unconditional brake-over-gas priority.
  if brake_norm > 0.04:
    gb_norm = -brake_norm
    effective_gas = 0.0
  else:
    gb_norm = gas_norm
    effective_gas = gas_norm

  deadman_held = any(k in active_keys for k in deadman_keys)
  cancel_pressed = any(k in active_keys for k in cancel_keys)
  engage_pressed = (not cancel_pressed) and any(k in active_keys for k in engage_keys)

  return {
    "steer_norm": float(np.clip(steer_norm, -1.0, 1.0)),
    "gas_norm": float(np.clip(effective_gas, 0.0, 1.0)),
    "brake_norm": float(np.clip(brake_norm, 0.0, 1.0)),
    "gb_norm": float(np.clip(gb_norm, -1.0, 1.0)),
    "deadman_held": bool(deadman_held),
    "engage_pressed": bool(engage_pressed),
    "cancel_pressed": bool(cancel_pressed),
  }


def is_gamepad_capability(abs_codes: set[int], key_codes: set[int]) -> bool:
  has_axis = (ABS_X in abs_codes) or (ABS_HAT0X in abs_codes)
  has_btn = bool(key_codes & _GAMEPAD_BTN_CODES)
  if not (has_axis and has_btn):
    return False
  # Exclude touchscreens that happen to expose BTN_TOUCH without gamepad/joystick buttons.
  if BTN_TOUCH in key_codes and not (key_codes & {BTN_SOUTH, BTN_EAST, BTN_NORTH, BTN_WEST, BTN_TL, BTN_TRIGGER, BTN_TOP2}):
    return False
  return True


def _empty_snapshot(error: str = "") -> dict:
  return {
    "connected": False,
    "name": "",
    "mac": "",
    "profile": "",
    "path": "",
    "steer_norm": 0.0,
    "gas_norm": 0.0,
    "brake_norm": 0.0,
    "gb_norm": 0.0,
    "deadman_held": False,
    "engage_pressed": False,
    "cancel_pressed": False,
    "error": error,
  }


class UniversalGamepad:
  """Non-exclusive evdev reader that auto-detects Bluetooth/USB gamepads."""

  def __init__(self, reserved_macs_fn=read_reserved_carrot_bt_macs) -> None:
    self._reserved_macs_fn = reserved_macs_fn
    self._dev = None
    self._path = ""
    self._mac = ""
    self._name = ""
    self._profile: dict = {}
    self._abs_ranges: dict[int, tuple[int, int]] = {}
    self._abs_values: dict[int, float] = {}
    self._active_keys: set[int] = set()
    self._last_scan_t = -10.0
    self._last_poll_t = 0.0
    self._digital_gas_ramp = 0.0
    self._digital_brake_ramp = 0.0
    self._last_error = ""

  def close(self) -> None:
    if self._dev is not None:
      try:
        self._dev.close()
      except Exception:
        pass
    self._dev = None
    self._path = ""
    self._mac = ""
    self._name = ""
    self._profile = {}
    self._abs_ranges = {}
    self._abs_values = {}
    self._active_keys = set()
    self._digital_gas_ramp = 0.0
    self._digital_brake_ramp = 0.0

  def _ensure_readable(self, path: str) -> None:
    if os.access(path, os.R_OK):
      return
    node = Path(path)
    if node.parent != Path("/dev/input") or not node.name.startswith("event") or not node.is_char_device():
      return
    subprocess.run(["sudo", "-n", "chgrp", "gpio", str(node)], check=False, timeout=3, capture_output=True)
    subprocess.run(["sudo", "-n", "chmod", "g+rw", str(node)], check=False, timeout=3, capture_output=True)

  def _scan_candidates(self, preferred_mac: str = "") -> list[tuple[int, str, str, str]]:
    reserved = self._reserved_macs_fn()
    candidates: list[tuple[int, str, str, str]] = []
    input_dir = Path("/sys/class/input")
    if not input_dir.exists():
      return candidates
    pref = normalize_mac(preferred_mac)
    for node in sorted(input_dir.glob("event*")):
      dev_path = str(Path("/dev/input") / node.name)
      try:
        mac = normalize_mac((node / "device/uniq").read_text(encoding="utf-8").strip())
      except OSError:
        mac = ""
      try:
        name = (node / "device/name").read_text(encoding="utf-8").strip()
      except OSError:
        name = node.name
      if mac and mac in reserved:
        continue
      try:
        bustype = (node / "device/id/bustype").read_text(encoding="utf-8").strip().lower()
      except OSError:
        bustype = ""
      score = 0
      if pref and mac == pref:
        score += 100
      if bustype == "0005":  # Bluetooth
        score += 20
      elif bustype == "0003":  # USB
        score += 10
      candidates.append((score, dev_path, mac, name))
    candidates.sort(key=lambda item: (-item[0], item[1]))
    return candidates

  def _try_connect(self, preferred_mac: str = "", now: float | None = None) -> bool:
    t = time.monotonic() if now is None else float(now)
    if (t - self._last_scan_t) < 0.5:
      return False
    self._last_scan_t = t
    try:
      import evdev
    except Exception as exc:
      self._last_error = f"evdev unavailable: {exc}"
      return False

    self._last_error = ""
    for _score, dev_path, mac, sys_name in self._scan_candidates(preferred_mac):
      dev = None
      try:
        self._ensure_readable(dev_path)
        dev = evdev.InputDevice(dev_path)
        caps = dev.capabilities()
        raw_abs = caps.get(EV_ABS, [])
        key_codes = set(caps.get(EV_KEY, []))
        abs_ranges: dict[int, tuple[int, int]] = {}
        abs_values: dict[int, float] = {}
        for entry in raw_abs:
          if isinstance(entry, tuple) and len(entry) == 2:
            code, info = entry
            lo, hi = int(info.min), int(info.max)
            abs_ranges[int(code)] = (lo, hi)
            cur = dev.absinfo(int(code))
            abs_values[int(code)] = float(cur.value) if cur is not None else 0.5 * (lo + hi)
          elif isinstance(entry, int):
            abs_ranges[entry] = (0, 255)
            abs_values[entry] = 128.0
        if not is_gamepad_capability(set(abs_ranges), key_codes):
          dev.close()
          continue
        info = dev.info
        vendor = int(getattr(info, "vendor", 0))
        product = int(getattr(info, "product", 0))
        dev_name = str(getattr(dev, "name", "") or sys_name)
        profile = detect_axis_profile(vendor, product, dev_name, abs_ranges, key_codes)
        # Never call dev.grab() so we never interfere with other consumers.
        try:
          active_keys = set(dev.active_keys())
        except Exception:
          active_keys = set()
        self._dev = dev
        self._path = dev_path
        self._mac = mac
        self._name = dev_name
        self._profile = profile
        self._abs_ranges = abs_ranges
        self._abs_values = abs_values
        self._active_keys = active_keys
        self._last_poll_t = t
        return True
      except PermissionError as exc:
        self._last_error = str(exc)
        if dev is not None:
          try:
            dev.close()
          except Exception:
            pass
      except OSError:
        if dev is not None:
          try:
            dev.close()
          except Exception:
            pass
    return False

  def read(self, cfg: dict, now: float | None = None) -> dict:
    t = time.monotonic() if now is None else float(now)
    preferred_mac = normalize_mac(cfg.get("preferred_mac", ""))

    # Drop connection if preferred device or reserved clicker list changed.
    if self._dev is not None:
      reserved = self._reserved_macs_fn()
      if self._mac and self._mac in reserved:
        self.close()
      elif not os.path.exists(self._path):
        self.close()

    if self._dev is None:
      if not self._try_connect(preferred_mac, now=t):
        return _empty_snapshot(self._last_error)

    dt = max(0.0, min(0.1, t - self._last_poll_t))
    self._last_poll_t = t

    try:
      while True:
        ev = self._dev.read_one()
        if ev is None:
          break
        if ev.type == EV_ABS:
          self._abs_values[int(ev.code)] = float(ev.value)
        elif ev.type == EV_KEY:
          if ev.value:
            self._active_keys.add(int(ev.code))
          else:
            self._active_keys.discard(int(ev.code))
    except BlockingIOError:
      pass
    except OSError as exc:
      self.close()
      return _empty_snapshot(str(exc))

    # Update digital trigger ramps for controllers without analog triggers (e.g. Switch Pro).
    gas_keys = tuple(self._profile.get("gas_keys", (BTN_TR2,)))
    brake_keys = tuple(self._profile.get("brake_keys", (BTN_TL2,)))
    if self._profile.get("gas_axis") is None:
      if any(k in self._active_keys for k in gas_keys):
        self._digital_gas_ramp = min(1.0, self._digital_gas_ramp + _DIGITAL_RAMP_UP_PER_S * dt)
      else:
        self._digital_gas_ramp = max(0.0, self._digital_gas_ramp - _DIGITAL_RAMP_DOWN_PER_S * dt)
    else:
      self._digital_gas_ramp = 0.0

    if self._profile.get("brake_axis") is None:
      if any(k in self._active_keys for k in brake_keys):
        self._digital_brake_ramp = min(1.0, self._digital_brake_ramp + _DIGITAL_RAMP_UP_PER_S * dt)
      else:
        self._digital_brake_ramp = max(0.0, self._digital_brake_ramp - _DIGITAL_RAMP_DOWN_PER_S * dt)
    else:
      self._digital_brake_ramp = 0.0

    cmd = compute_gamepad_command(
      self._profile,
      self._abs_values,
      self._abs_ranges,
      self._active_keys,
      cfg,
      digital_gas_ramp=self._digital_gas_ramp,
      digital_brake_ramp=self._digital_brake_ramp,
    )
    return {
      "connected": True,
      "name": self._name,
      "mac": self._mac,
      "profile": self._profile.get("kind", ""),
      "path": self._path,
      **cmd,
      "error": "",
    }


def read_combined_joystick(
  gamepad: UniversalGamepad,
  cfg: dict,
  now: float | None = None,
  lan_shm_path: str | None = None,
) -> dict:
  """Merge active GRT Portal LAN controller with local evdev gamepad (safety union)."""
  from openpilot.tools.joystick import lan_joystick
  t = time.monotonic() if now is None else float(now)
  lan_snap = lan_joystick.read_lan_snapshot(cfg, now=t, shm_path=lan_shm_path)
  ev_snap = gamepad.read(cfg, now=t)
  if lan_snap is not None and lan_snap.get("connected"):
    if ev_snap.get("connected"):
      if ev_snap.get("cancel_pressed"):
        lan_snap["cancel_pressed"] = True
      ev_brake = float(ev_snap.get("brake_norm", 0.0))
      if ev_brake > float(lan_snap.get("brake_norm", 0.0)):
        lan_snap["brake_norm"] = round(ev_brake, 4)
        lan_snap["gas_norm"] = 0.0
        lan_snap["gb_norm"] = round(-ev_brake, 4)
    return lan_snap
  return ev_snap


_PREVIEW_READER: UniversalGamepad | None = None


def sample_once(cfg: dict) -> dict:
  global _PREVIEW_READER
  if _PREVIEW_READER is None:
    _PREVIEW_READER = UniversalGamepad()
  return read_combined_joystick(_PREVIEW_READER, cfg)
