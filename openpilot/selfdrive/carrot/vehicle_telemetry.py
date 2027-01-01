#!/usr/bin/env python3
"""Low-overhead vehicle lamp & extended telemetry collector (pure Python).

Reads a small subset of low-rate `bus=0` body/lamp/EV/TPMS CAN frames directly
from cereal `can` without modifying `car.capnp` or `card.py` (zero SCons rebuild,
zero impact on realtime 100 Hz control validity).

Shared between:
- `carrot_man.py` (`UDP 7705` broadcast, `navi_debug: 0`)
- `reality_view.py` (`UDP 7707` JSON `navi_debug: 2`, `RVB1` `EGO_EXT`, `:7001` SSE)

When offroad, the lazy `can` socket is closed and cached CAN state is cleared
for 0% steady-state CPU usage.
"""

from __future__ import annotations

import threading
from typing import Any

# Lamp status bitmask (`lamp_bits`, uint16)
LAMP_HEAD_LOW = 0x0001       # 전조등 하향등
LAMP_HEAD_HIGH = 0x0002      # 전조등 상향등
LAMP_TAIL = 0x0004           # 후미등 / 미등
LAMP_BRAKE = 0x0008          # 제동등 실점등 (페달 + 회생 + SCC 자동제동)
LAMP_LEFT_BLINKER = 0x0010   # 좌측 방향지시등 논리 활성
LAMP_RIGHT_BLINKER = 0x0020  # 우측 방향지시등 논리 활성
LAMP_LEFT_LIT = 0x0040       # 좌측 방향지시등 램프 실시간 점멸 ON
LAMP_RIGHT_LIT = 0x0080      # 우측 방향지시등 램프 실시간 점멸 ON
LAMP_HAZARD = 0x0100         # 비상등
LAMP_REVERSE = 0x0200        # 후진등
LAMP_FOG_FRONT = 0x0400      # 전방 안개등
LAMP_FOG_REAR = 0x0800       # 후방 안개등
LAMP_AUTO_SW = 0x1000        # 라이트 스위치 AUTO 위치 (light_sw == 3)
LAMP_AUTO_DARK = 0x2000      # 오토라이트 조도 센서 야간/터널 판정

CAN_STATE_TTL_S = 1.5
CAN_REUSE_FRESH_S = 0.08
CAN_POLL_MAX_EVENTS = 22

WATCH_CAN_ADDRS = frozenset({
  0x394,  # TCS13 (BrakeLight, PBRAKE_ACT)
  0x3C1,  # CAN-FD BLINKER_STALKS (LIGHT_KNOB_POSITION)
  0x411,  # CAN-FD DOORS_SEATBELTS
  0x412,  # CAN-FD BRAKE_LIGHT_412 (STOP_LAMP)
  0x413,  # CAN-FD BLINKERS (LEFT/RIGHT_LAMP)
  0x41C,  # CAN-FD LIGHT_SENSOR (LIGHT_LEVEL)
  0x490,  # EPB11 (EPB_I_LAMP, EPB_STATUS)
  0x4A9,  # Niro EV physical rear brake lamp (0x40) & reverse (0x20)
  0x507,  # TCS15 (AVH_LAMP)
  0x50B,  # EV_Info (OPKR_EV_Charge_Level)
  0x541,  # CGW1 (HeadLamp, TurnSig, Hazard, Fog, Doors, Trunk, Hood, Belt, Wiper)
  0x553,  # CGW2 (IntTail, ExtTail, RearFog, AutoLightValue, RL/RR Doors)
  0x593,  # TPMS11 (PRESSURE_FL/FR/RL/RR, UNIT)
  0x595,  # Niro EV HV battery voltage & current
  0x5C1,  # Niro EV regen level
})

GEAR_MAP: dict[str, tuple[str, int]] = {
  "unknown": ("U", 0),
  "park": ("P", 1),
  "reverse": ("R", 2),
  "neutral": ("N", 3),
  "drive": ("D", 4),
  "sport": ("S", 5),
  "low": ("L", 6),
  "brake": ("B", 7),
  "eco": ("D", 4),
  "manumatic": ("S", 5),
}

GEAR_CODE_TO_STR: dict[int, str] = {
  0: "U",
  1: "P",
  2: "R",
  3: "N",
  4: "D",
  5: "S",
  6: "L",
  7: "B",
}


def le_bits(dat: bytes, start: int, length: int) -> int:
  """Extract Intel/little-endian (`@1+`) unsigned bit field."""
  return (int.from_bytes(dat, "little") >> start) & ((1 << length) - 1)


def be_bits(dat: bytes, msb: int, size: int) -> int:
  """Extract Motorola/big-endian (`@0+`) unsigned bit field (DBC start=MSB)."""
  ret = 0
  bit = msb
  for _ in range(size):
    byte_idx = bit // 8
    bit_in_byte = bit % 8
    if 0 <= byte_idx < len(dat):
      ret = (ret << 1) | ((dat[byte_idx] >> bit_in_byte) & 1)
    else:
      ret <<= 1
    if bit_in_byte == 0:
      bit += 15
    else:
      bit -= 1
  return ret


def gear_to_pair(gear_raw: Any) -> tuple[str, int]:
  if gear_raw is None:
    return ("U", 0)
  key = str(gear_raw).strip().lower()
  if key in GEAR_MAP:
    return GEAR_MAP[key]
  # Handle short single-char form if passed directly
  if len(key) == 1:
    up = key.upper()
    for code, ch in GEAR_CODE_TO_STR.items():
      if ch == up:
        return (ch, code)
  return ("U", 0)


def _valid_tpms(val: Any) -> float | None:
  try:
    fv = float(val)
  except (TypeError, ValueError):
    return None
  if 5.0 <= fv <= 120.0:
    return round(fv, 1)
  return None


class VehicleTelemetryCollector:
  """Thread-safe bus=0 lamp/body/EV/TPMS decoder shared by CarrotMan & RealityViewServer."""

  def __init__(self, ttl_s: float = CAN_STATE_TTL_S) -> None:
    self.ttl_s = ttl_s
    self._lock = threading.Lock()
    self._latest_can: dict[int, tuple[float, bytes]] = {}
    self._saw_canfd = False
    self._last_can_poll_s = -1e9
    self._can_sock: Any = None

  def reset(self) -> None:
    with self._lock:
      self._latest_can.clear()
      self._saw_canfd = False
      self._last_can_poll_s = -1e9
      self._can_sock = None

  def close_can(self) -> None:
    with self._lock:
      self._can_sock = None
      self._latest_can.clear()
      self._saw_canfd = False
      self._last_can_poll_s = -1e9

  def update_can(self, can_msgs: list[Any], now_s: float) -> None:
    """Ingest `ev.can` messages (called directly by RealityViewServer or poll_can_if_needed)."""
    found_fd = False
    updates: dict[int, bytes] = {}
    for c in can_msgs:
      if getattr(c, "src", -1) != 0:
        continue
      dat = bytes(c.dat)
      if len(dat) > 8:
        found_fd = True
      addr = int(getattr(c, "address", -1))
      if addr in WATCH_CAN_ADDRS:
        updates[addr] = dat
    with self._lock:
      if found_fd:
        self._saw_canfd = True
      for addr, dat in updates.items():
        self._latest_can[addr] = (now_s, dat)
      self._last_can_poll_s = now_s

  def poll_can_if_needed(self, now_s: float, *, is_onroad: bool) -> None:
    """Drain recent `can` packets at low CPU when onroad and RealityViewServer isn't feeding us."""
    if not is_onroad:
      with self._lock:
        if self._can_sock is not None or self._latest_can:
          self._can_sock = None
          self._latest_can.clear()
          self._saw_canfd = False
          self._last_can_poll_s = -1e9
      return

    with self._lock:
      if (now_s - self._last_can_poll_s) < CAN_REUSE_FRESH_S:
        return
      sock = self._can_sock

    import openpilot.cereal.messaging as messaging
    from openpilot.cereal import log

    if sock is None:
      try:
        sock = messaging.sub_sock("can", conflate=False)
        messaging.drain_sock_raw(sock)
      except Exception:
        return
      with self._lock:
        self._can_sock = sock
        self._last_can_poll_s = now_s
      return

    try:
      raw_bufs = messaging.drain_sock_raw(sock)
    except Exception:
      with self._lock:
        self._can_sock = None
      return

    if not raw_bufs:
      with self._lock:
        self._last_can_poll_s = now_s
      return

    tail = raw_bufs[-CAN_POLL_MAX_EVENTS:]
    found_fd = False
    updates: dict[int, bytes] = {}
    for buf in tail:
      try:
        with log.Event.from_bytes(buf) as ev:
          if ev.which() != "can":
            continue
          for c in ev.can:
            if c.src != 0:
              continue
            dat = bytes(c.dat)
            if len(dat) > 8:
              found_fd = True
            addr = c.address
            if addr in WATCH_CAN_ADDRS:
              updates[addr] = dat
      except Exception:
        continue

    with self._lock:
      if found_fd:
        self._saw_canfd = True
      for addr, dat in updates.items():
        self._latest_can[addr] = (now_s, dat)
      self._last_can_poll_s = now_s

  def _fresh(self, snap_can: dict[int, tuple[float, bytes]], addr: int, now_s: float) -> bytes | None:
    item = snap_can.get(addr)
    if item is None:
      return None
    ts, dat = item
    if (now_s - ts) > self.ttl_s:
      return None
    return dat

  def build_snapshot(
    self,
    now_s: float,
    *,
    is_onroad: bool,
    car_state: Any | None = None,
    road_limit_kph: int = 0,
  ) -> dict[str, Any]:
    with self._lock:
      snap_can = dict(self._latest_can)
      saw_canfd = self._saw_canfd

    cs = car_state if (is_onroad and car_state is not None) else None

    # --- CarState baseline ---
    gear_str, gear_code = gear_to_pair(getattr(cs, "gearShifter", None)) if cs is not None else ("U", 0)
    gear_step = int(getattr(cs, "gearStep", 0) or 0) if cs is not None else 0
    v_ego_ms = float(getattr(cs, "vEgo", 0.0) or 0.0) if cs is not None else 0.0
    a_ego = float(getattr(cs, "aEgo", 0.0) or 0.0) if cs is not None else 0.0
    steer_deg = float(getattr(cs, "steeringAngleDeg", 0.0) or 0.0) if cs is not None else 0.0
    steer_pressed = bool(getattr(cs, "steeringPressed", False)) if cs is not None else False
    steer_torque = float(getattr(cs, "steeringTorque", 0.0) or 0.0) if cs is not None else 0.0
    st_obj = getattr(cs, "steeringTouch", None) if cs is not None else None
    steer_touched = bool(getattr(st_obj, "touched", False)) if (st_obj is not None and getattr(st_obj, "valid", False)) else None
    gas_frac = float(getattr(cs, "gas", 0.0) or 0.0) if cs is not None else 0.0
    gas_pressed = bool(getattr(cs, "gasPressed", False)) if cs is not None else False
    brake_frac = float(getattr(cs, "brake", 0.0) or 0.0) if cs is not None else 0.0
    brake_pressed = bool(getattr(cs, "brakePressed", False)) if cs is not None else False
    cs_brake_lights = bool(getattr(cs, "brakeLights", False)) if cs is not None else False
    regen_braking = bool(getattr(cs, "regenBraking", False)) if cs is not None else False
    cs_auto_hold = bool(getattr(cs, "brakeHoldActive", False)) if cs is not None else False
    cs_parking_brake = bool(getattr(cs, "parkingBrake", False)) if cs is not None else False
    standstill = bool(getattr(cs, "standstill", False)) if cs is not None else False
    cs_door_open = bool(getattr(cs, "doorOpen", False)) if cs is not None else False
    cs_belt_unlatched = bool(getattr(cs, "seatbeltUnlatched", False)) if cs is not None else False
    bsm_left = bool(getattr(cs, "leftBlindspot", False)) if cs is not None else False
    bsm_right = bool(getattr(cs, "rightBlindspot", False)) if cs is not None else False
    cruise_gap = int(getattr(cs, "pcmCruiseGap", 0) or 0) if cs is not None else 0
    cs_left_blinker = bool(getattr(cs, "leftBlinker", False)) if cs is not None else False
    cs_right_blinker = bool(getattr(cs, "rightBlinker", False)) if cs is not None else False
    cs_blinker_lamp = int(getattr(cs, "blinkerLamp", 0) or 0) if cs is not None else 0
    cs_charging = bool(getattr(cs, "charging", False)) if cs is not None else False
    cs_fuel = float(getattr(cs, "fuelGauge", 0.0) or 0.0) if cs is not None else 0.0

    # --- CAN decoding ---
    headlamp_low = False
    headlamp_high = False
    light_sw = 0
    fog_front = False
    fog_rear = False
    auto_dark = False
    int_tail = False
    ext_tail = False
    turn_lh = False
    turn_rh = False
    hazard_sw = False
    door_fl = False
    door_fr = False
    door_rl = False
    door_rr = False
    trunk = False
    hood = False
    belt_drv_unlatched = cs_belt_unlatched
    wiper = 0
    tcs_bl = False
    tcs_pbrake = False
    raw_4a9_brake = False
    raw_4a9_rev = False
    epb_on = False
    avh_on = False
    canfd_412_stop = False
    soc_pct: float | None = None
    hv_v: float | None = None
    hv_a: float | None = None
    hv_kw: float | None = None
    regen_level: int | None = None
    tpms_can: list[float | None] = [None, None, None, None]

    cgw1 = self._fresh(snap_can, 0x541, now_s) if is_onroad else None
    if cgw1 is not None and len(cgw1) >= 8:
      headlamp_low = bool(le_bits(cgw1, 31, 1))
      headlamp_high = bool(le_bits(cgw1, 32, 1))
      light_sw = le_bits(cgw1, 38, 2)
      fog_front = bool(le_bits(cgw1, 40, 1))
      turn_lh = le_bits(cgw1, 19, 2) != 0
      turn_rh = le_bits(cgw1, 62, 2) != 0
      hazard_sw = le_bits(cgw1, 33, 2) != 0
      door_fl = le_bits(cgw1, 8, 2) != 0
      door_fr = le_bits(cgw1, 35, 1) != 0
      trunk = le_bits(cgw1, 12, 2) != 0
      hood = le_bits(cgw1, 17, 2) != 0
      belt_drv_unlatched = (le_bits(cgw1, 10, 2) == 0)
      if le_bits(cgw1, 47, 1):
        wiper = 4  # mist
      elif le_bits(cgw1, 26, 1):
        wiper = 3  # high
      elif le_bits(cgw1, 25, 1):
        wiper = 2  # low
      elif le_bits(cgw1, 24, 1) or le_bits(cgw1, 27, 1):
        wiper = 1  # int / auto

    cgw2 = self._fresh(snap_can, 0x553, now_s) if is_onroad else None
    if cgw2 is not None and len(cgw2) >= 8:
      int_tail = bool(le_bits(cgw2, 25, 1))
      ext_tail = bool(le_bits(cgw2, 22, 1))
      fog_rear = bool(le_bits(cgw2, 21, 1))
      auto_dark = bool(le_bits(cgw2, 16, 1))
      door_rl = bool(le_bits(cgw2, 24, 1))
      door_rr = bool(le_bits(cgw2, 23, 1))

    # CAN-FD fallback only when CAN-FD (>8B frames) observed and classic CGW1 (0x541) is absent
    if is_onroad and saw_canfd and cgw1 is None:
      fd_stalk = self._fresh(snap_can, 0x3C1, now_s)
      if fd_stalk is not None and len(fd_stalk) >= 8:
        light_sw = be_bits(fd_stalk, 21, 2)
      fd_doors = self._fresh(snap_can, 0x411, now_s)
      if fd_doors is not None and len(fd_doors) >= 8:
        door_fl = bool(le_bits(fd_doors, 24, 1))
        door_fr = bool(be_bits(fd_doors, 34, 1))
        door_rl = bool(be_bits(fd_doors, 52, 1))
        door_rr = bool(be_bits(fd_doors, 56, 1))
      fd_brk = self._fresh(snap_can, 0x412, now_s)
      if fd_brk is not None and len(fd_brk) >= 8:
        canfd_412_stop = bool(le_bits(fd_brk, 50, 1))
      fd_blk = self._fresh(snap_can, 0x413, now_s)
      if fd_blk is not None and len(fd_blk) >= 8:
        turn_lh = bool(be_bits(fd_blk, 20, 1) or be_bits(fd_blk, 59, 1))
        turn_rh = bool(be_bits(fd_blk, 22, 1) or be_bits(fd_blk, 61, 1))
      fd_light = self._fresh(snap_can, 0x41C, now_s)
      if fd_light is not None and len(fd_light) >= 8:
        auto_dark = le_bits(fd_light, 24, 10) < 200

    tcs13 = self._fresh(snap_can, 0x394, now_s) if is_onroad else None
    if tcs13 is not None and len(tcs13) >= 8:
      tcs_bl = bool(le_bits(tcs13, 11, 1))
      tcs_pbrake = bool(le_bits(tcs13, 53, 1))

    if is_onroad and not saw_canfd:
      b4a9 = self._fresh(snap_can, 0x4A9, now_s)
      if b4a9 is not None and len(b4a9) == 8 and b4a9[:6] == b"\x00\x00\x00\x00\x00\x00" and (b4a9[7] & ~0x60) == 0:
        raw_4a9_brake = bool(b4a9[7] & 0x40)
        raw_4a9_rev = bool(b4a9[7] & 0x20)

      d595 = self._fresh(snap_can, 0x595, now_s)
      if d595 is not None and len(d595) == 8 and d595[:2] == b"\x00\x00":
        amp = round(int.from_bytes(d595[2:4], "little", signed=True) * 0.1, 1)
        volt = round(int.from_bytes(d595[4:6], "little", signed=False) * 0.1, 1)
        if 200.0 <= volt <= 900.0 and -800.0 <= amp <= 800.0:
          hv_v = volt
          hv_a = amp
          hv_kw = round(volt * amp / 1000.0, 2)

      d5c1 = self._fresh(snap_can, 0x5C1, now_s)
      if d5c1 is not None and len(d5c1) == 8 and d5c1[:2] == b"\xc9\x01" and 0 <= d5c1[6] <= 4:
        regen_level = int(d5c1[6])

    epb11 = self._fresh(snap_can, 0x490, now_s) if is_onroad else None
    if epb11 is not None and len(epb11) >= 7:
      epb_on = le_bits(epb11, 19, 3) in (2, 4) or le_bits(epb11, 0, 4) == 1

    tcs15 = self._fresh(snap_can, 0x507, now_s) if is_onroad else None
    if tcs15 is not None and len(tcs15) >= 4:
      avh_on = (le_bits(tcs15, 29, 3) == 2)

    ev_info = self._fresh(snap_can, 0x50B, now_s) if is_onroad else None
    if ev_info is not None and len(ev_info) >= 4:
      raw_soc = le_bits(ev_info, 17, 7)
      if 0 < raw_soc <= 100:
        soc_pct = float(raw_soc)
    if soc_pct is None and 0.0 < cs_fuel <= 1.0:
      soc_pct = round(cs_fuel * 100.0, 1)

    tpms11 = self._fresh(snap_can, 0x593, now_s) if is_onroad else None
    if tpms11 is not None and len(tpms11) >= 6:
      unit = le_bits(tpms11, 11, 2)
      scale = (unit * 0.725) if unit > 0 else 1.0
      for idx in range(4):
        raw_p = tpms11[2 + idx]
        if 0 < raw_p < 250:
          tpms_can[idx] = _valid_tpms(raw_p * scale)

    # Prefer CarState TPMS when valid, falling back to TPMS11 CAN
    tpms_out: list[float | None] = [None, None, None, None]
    cs_tpms = getattr(cs, "tpms", None) if cs is not None else None
    for idx, attr in enumerate(("fl", "fr", "rl", "rr")):
      val = _valid_tpms(getattr(cs_tpms, attr, None)) if cs_tpms is not None else None
      tpms_out[idx] = val if val is not None else tpms_can[idx]
    tpms_dict = None
    if any(p is not None for p in tpms_out):
      tpms_dict = {"fl": tpms_out[0], "fr": tpms_out[1], "rl": tpms_out[2], "rr": tpms_out[3]}

    # --- Combine lamps ---
    left_lamp = bool(turn_lh or cs_blinker_lamp == 1)
    right_lamp = bool(turn_rh or cs_blinker_lamp == 2)
    hazard = bool(hazard_sw or (left_lamp and right_lamp) or (cs_left_blinker and cs_right_blinker))
    left_blinker = bool(cs_left_blinker or turn_lh)
    right_blinker = bool(cs_right_blinker or turn_rh)
    taillamp = bool(int_tail or ext_tail or headlamp_low or headlamp_high or light_sw in (1, 2))
    brake_light = bool(cs_brake_lights or brake_pressed or (brake_frac > 0.05) or tcs_bl or raw_4a9_brake or canfd_412_stop)
    reverse_light = bool(gear_str == "R" or raw_4a9_rev)
    auto_sw = (light_sw == 3)

    lamp_bits = 0
    if headlamp_low:
      lamp_bits |= LAMP_HEAD_LOW
    if headlamp_high:
      lamp_bits |= LAMP_HEAD_HIGH
    if taillamp:
      lamp_bits |= LAMP_TAIL
    if brake_light:
      lamp_bits |= LAMP_BRAKE
    if left_blinker:
      lamp_bits |= LAMP_LEFT_BLINKER
    if right_blinker:
      lamp_bits |= LAMP_RIGHT_BLINKER
    if left_lamp:
      lamp_bits |= LAMP_LEFT_LIT
    if right_lamp:
      lamp_bits |= LAMP_RIGHT_LIT
    if hazard:
      lamp_bits |= LAMP_HAZARD
    if reverse_light:
      lamp_bits |= LAMP_REVERSE
    if fog_front:
      lamp_bits |= LAMP_FOG_FRONT
    if fog_rear:
      lamp_bits |= LAMP_FOG_REAR
    if auto_sw:
      lamp_bits |= LAMP_AUTO_SW
    if auto_dark:
      lamp_bits |= LAMP_AUTO_DARK

    auto_hold = bool(cs_auto_hold or avh_on)
    parking_brake = bool(cs_parking_brake or tcs_pbrake or epb_on)
    any_door = bool(cs_door_open or door_fl or door_fr or door_rl or door_rr or trunk or hood)
    door_mask = (
      (1 if door_fl else 0)
      | (2 if door_fr else 0)
      | (4 if door_rl else 0)
      | (8 if door_rr else 0)
      | (16 if trunk else 0)
      | (32 if hood else 0)
      | (64 if any_door else 0)
    )
    bsm_mask = (1 if bsm_left else 0) | (2 if bsm_right else 0)

    gas_pct = int(round(max(0.0, min(100.0, gas_frac * 100.0))))
    brake_pct = int(round(max(0.0, min(100.0, brake_frac * 100.0))))
    rgn_compact = regen_level if regen_level is not None else (1 if regen_braking else 0)

    lim_int = int(road_limit_kph) if (road_limit_kph and 0 < int(road_limit_kph) < 200) else 0
    if lim_int == 0 and cs is not None:
      cs_lim = int(getattr(cs, "speedLimit", 0) or 0)
      if 0 < cs_lim < 200:
        lim_int = cs_lim

    lamps = {
      "head_low": headlamp_low,
      "head_high": headlamp_high,
      "tail": taillamp,
      "brake": brake_light,
      "reverse": reverse_light,
      "left_blinker": left_blinker,
      "right_blinker": right_blinker,
      "left_lamp": left_lamp,
      "right_lamp": right_lamp,
      "hazard": hazard,
      "fog_front": fog_front,
      "fog_rear": fog_rear,
      "light_sw": light_sw,
      "auto_dark": auto_dark,
    }

    vehicle = {
      "gear": gear_str,
      "gear_step": gear_step,
      "v_ms": round(v_ego_ms, 2),
      "a_ms2": round(a_ego, 2),
      "steer_deg": round(steer_deg, 1),
      "steer_pressed": steer_pressed,
      "steer_torque": round(steer_torque, 2),
      "steer_touched": steer_touched,
      "gas_pct": gas_pct,
      "gas_pressed": gas_pressed,
      "brake_pct": brake_pct,
      "brake_pressed": brake_pressed,
      "regen_braking": regen_braking,
      "auto_hold": auto_hold,
      "parking_brake": parking_brake,
      "standstill": standstill,
      "cruise_gap": cruise_gap,
      "road_limit_kph": lim_int,
      "bsm_left": bsm_left,
      "bsm_right": bsm_right,
      "door_open": any_door,
      "doors": {
        "fl": door_fl,
        "fr": door_fr,
        "rl": door_rl,
        "rr": door_rr,
        "trunk": trunk,
        "hood": hood,
      },
      "seatbelt_unlatched": belt_drv_unlatched,
      "wiper": wiper,
      "ev": {
        "soc_pct": soc_pct,
        "hv_v": hv_v,
        "hv_a": hv_a,
        "hv_kw": hv_kw,
        "regen_level": regen_level,
        "charging": cs_charging,
      },
      "tpms_psi": tpms_dict,
    }

    rv_ego_extra = {
      "lamps": lamp_bits,
      "lsw": light_sw,
      "g": gear_str,
      "gap": cruise_gap,
      "hold": 1 if auto_hold else 0,
      "epb": 1 if parking_brake else 0,
      "bsm": bsm_mask,
      "door": door_mask,
      "belt": 1 if belt_drv_unlatched else 0,
      "wip": wiper,
      "gas": gas_pct,
      "gp": 1 if gas_pressed else 0,
      "bp": 1 if brake_pressed else 0,
      "rb": 1 if regen_braking else 0,
      "sp": 1 if steer_pressed else 0,
      "ss": 1 if standstill else 0,
      "chg": 1 if cs_charging else 0,
      "a": round(a_ego, 2),
      "soc": soc_pct,
      "kw": hv_kw,
      "rgn": rgn_compact,
      "tpms": [tpms_out[0], tpms_out[1], tpms_out[2], tpms_out[3]] if tpms_dict is not None else None,
    }

    return {
      "lamp_bits": lamp_bits,
      "lamps": lamps,
      "vehicle": vehicle,
      "rv_ego_extra": rv_ego_extra,
    }
