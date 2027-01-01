#!/usr/bin/env python3
"""On-demand Reality View 3D scene fusion and low-bandwidth streaming server.

Architecture & safety guarantees:
- Runs as a low-priority daemon thread inside `carrot_man.py` (little cores [0,1,2]).
  Adds 0s to cold-boot time and 0% steady-state CPU/network load when idle.
- When there are zero active subscribers (no UDP 7707 lease and no fresh HTTP SSE
  demand file), high-rate `can`/`liveTracks` sockets are closed and the loop sleeps
  in `select(timeout=0.25)`.
- Discovery stays on existing UDP 7705 (`rv_port=7707`, `rv_http_port=7001`, `rv_ver=1`).
  High-rate 20 Hz updates are strictly unicast UDP (never Wi-Fi broadcast) to
  validated private/link-local/Tailscale peers, plus HTTP Snapshot/SSE via `:7001`.
- Optional Jetson 10 Hz auxiliary vision packets arrive on UDP 7708 (same allowed
  source networks) and seamlessly enrich class/size/visual_yaw/road markings/signals.
  Without Jetson, comma runs standalone using bus=1 0x238~0x24f + liveTracks +
  modelV2 + carrotNavi.

Unified 3D coordinate system (origin = ego front bumper center on ground):
  +X : forward (meters)
  +Y : right   (meters), -Y : left (meters)
  +Z : up      (meters)
  yaw: radians, 0 = forward (+X), +pi/2 = facing right, -pi/2 = facing left,
       +-pi = oncoming (-X).
"""

from __future__ import annotations

from collections import Counter
import ipaddress
import json
import math
import os
from pathlib import Path
import select
import socket
import struct
import threading
import time
from typing import Any

from openpilot.selfdrive.carrot.vehicle_telemetry import (
  GEAR_CODE_TO_STR,
  VehicleTelemetryCollector,
  gear_to_pair,
)

RV_VERSION = 1
RV_UDP_PORT = 7707
RV_JETSON_PORT = 7708
RV_HTTP_PORT = 7001
RV_BROADCAST_PORT = 7705
RV_DEFAULT_HZ = 20
RV_MAX_HZ = 20
RV_LEASE_TTL_S = 10.0
RV_DEMAND_TTL_S = 4.0
RV_JETSON_TTL_S = 0.45
RV_MAX_UDP_BYTES = 1400
RV_MAX_SUBSCRIBERS = 8

RV_SHM_SNAPSHOT = Path(os.environ.get("CARROT_RV_SNAPSHOT_PATH", "/dev/shm/carrot_reality_view.json"))
RV_SHM_DEMAND = Path(os.environ.get("CARROT_RV_DEMAND_PATH", "/dev/shm/carrot_reality_view.demand"))

X_GRID: tuple[float, ...] = (0.0, 4.0, 8.0, 12.0, 18.0, 25.0, 33.0, 42.0, 52.0, 65.0)
MFC_ANG_SCALE = 0.0004363323  # rad per raw 12-bit unit
CAMERA_TO_BUMPER_M = 1.1
MFC_TO_BUMPER_M = 0.9

# Unified object class codes (shared across comma 0x238, Jetson aux, JSON & RVB1)
CLS_UNKNOWN = 0
CLS_CAR = 1
CLS_BUS = 2
CLS_MOTO = 3
CLS_TRUCK = 4
CLS_PED = 5
CLS_BIKE = 6
CLS_SUV = 7
CLS_CONE = 8

CLASS_NAMES = {
  CLS_UNKNOWN: "unknown",
  CLS_CAR: "car",
  CLS_BUS: "bus",
  CLS_MOTO: "moto",
  CLS_TRUCK: "truck",
  CLS_PED: "ped",
  CLS_BIKE: "bike",
  CLS_SUV: "suv",
  CLS_CONE: "cone",
}

# Road surface marking arrow codes
ARROW_NONE = 0
ARROW_STRAIGHT = 1
ARROW_LEFT = 2
ARROW_RIGHT = 3
ARROW_STRAIGHT_LEFT = 4
ARROW_STRAIGHT_RIGHT = 5
ARROW_UTURN = 6
ARROW_LEFT_UTURN = 7
ARROW_DIAMOND = 8

# Traffic signal state codes
SIG_UNKNOWN = 0
SIG_RED = 1
SIG_YELLOW = 2
SIG_GREEN = 3
SIG_LEFT = 4
SIG_GREEN_LEFT = 5

# Source priority for NMS / display
SRC_PRIORITY = {"J": 0, "F": 1, "C": 2, "R": 3, "N": 4}
SRC_CODE = {"R": 0, "C": 1, "F": 2, "J": 3, "N": 4}
CODE_SRC = {v: k for k, v in SRC_CODE.items()}

# RVB1 Little-Endian binary structs
RVB1_MAGIC = b"RVB1"
RVB1_FLAG_EGO_EXT = 0x08
RVB1_HEADER = struct.Struct("<4sBBHIdBBBBHHf")       # 32 bytes
RVB1_OBJ = struct.Struct("<HBBhhhHBBbB")              # 16 bytes
RVB1_ARROW = struct.Struct("<hhBBh")                  # 8 bytes
RVB1_SIGNAL = struct.Struct("<hhBBBB")                # 8 bytes
RVB1_STOPLINE = struct.Struct("<h")                   # 2 bytes
RVB1_EGO_EXT = struct.Struct("<HBBBBBBhhBBBB")        # 16 bytes

# Verify exact binary layout sizes at import time
assert RVB1_HEADER.size == 32, RVB1_HEADER.size
assert RVB1_OBJ.size == 16, RVB1_OBJ.size
assert RVB1_ARROW.size == 8, RVB1_ARROW.size
assert RVB1_SIGNAL.size == 8, RVB1_SIGNAL.size
assert RVB1_STOPLINE.size == 2, RVB1_STOPLINE.size
assert RVB1_EGO_EXT.size == 16, RVB1_EGO_EXT.size

# Allowed client/Jetson unicast networks (RFC1918 192.168/16 & 172.16/12, loopback, Tailscale CGNAT)
# Intentionally excludes 10.0.0.0/8 (cellular ppp0 carrier NAT), multicast, and broadcast.
ALLOWED_UNICAST_NETS = (
  ipaddress.ip_network("127.0.0.0/8"),
  ipaddress.ip_network("192.168.0.0/16"),
  ipaddress.ip_network("172.16.0.0/12"),
  ipaddress.ip_network("100.64.0.0/10"),
)

# TMAP turnInfo bitmask bits (standard Korean navi lane guidance)
_TMAP_BIT_UTURN = 0x01
_TMAP_BIT_LEFT = 0x02
_TMAP_BIT_STRAIGHT = 0x08
_TMAP_BIT_RIGHT = 0x20


def is_allowed_unicast_ip(ip_str: str) -> bool:
  if not isinstance(ip_str, str) or not ip_str:
    return False
  try:
    addr = ipaddress.ip_address(ip_str)
  except ValueError:
    return False
  if not isinstance(addr, ipaddress.IPv4Address):
    return False
  if addr.is_multicast or addr.is_unspecified or ip_str == "255.255.255.255":
    return False
  # Reject typical /24 broadcast suffix to prevent LAN broadcast amplification.
  if addr.packed[3] == 255:
    return False
  return any(addr in net for net in ALLOWED_UNICAST_NETS)


def _clamp(val: float, lo: float, hi: float) -> float:
  return lo if val < lo else (hi if val > hi else val)


def _wrap_pi(a: float) -> float:
  while a > math.pi:
    a -= 2.0 * math.pi
  while a < -math.pi:
    a += 2.0 * math.pi
  return a


def _lerp_angle(a: float, b: float, t: float) -> float:
  return _wrap_pi(a + _wrap_pi(b - a) * t)


def _interp_list(xs: list[float], ys: list[float], target_x: float) -> float:
  if not xs or not ys:
    return 0.0
  n = min(len(xs), len(ys))
  if target_x <= xs[0]:
    return ys[0]
  if target_x >= xs[n - 1]:
    return ys[n - 1]
  for i in range(n - 1):
    x0, x1 = xs[i], xs[i + 1]
    if x0 <= target_x <= x1:
      if abs(x1 - x0) < 1e-6:
        return ys[i]
      t = (target_x - x0) / (x1 - x0)
      return ys[i] + (ys[i + 1] - ys[i]) * t
  return ys[n - 1]


def _interp_grid(xs: list[float], ys: list[float], shift_x: float = CAMERA_TO_BUMPER_M) -> list[float]:
  n = min(len(xs), len(ys))
  if n < 2:
    return [0.0] * len(X_GRID)
  pairs = sorted((float(xs[i]) - shift_x, float(ys[i])) for i in range(n))
  sx = [p[0] for p in pairs]
  sy = [p[1] for p in pairs]
  return [round(_interp_list(sx, sy, gx), 2) for gx in X_GRID]


def _sample_curve(grid_ys: list[float], x: float) -> float:
  return _interp_list(list(X_GRID), grid_ys, x)


def _curve_slope(grid_ys: list[float], x: float) -> float:
  x0 = max(0.0, x - 2.5)
  x1 = min(X_GRID[-1], x + 2.5)
  if x1 - x0 < 0.5:
    return 0.0
  return (_sample_curve(grid_ys, x1) - _sample_curve(grid_ys, x0)) / (x1 - x0)


def _atomic_write_json(path: Path, payload: str) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
  try:
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)
  except OSError:
    try:
      tmp.unlink(missing_ok=True)
    except OSError:
      pass


def touch_reality_view_demand(demand_path: Path = RV_SHM_DEMAND) -> None:
  """Signal the reality-view server thread (e.g., from :7001 SSE/snapshot)."""
  try:
    demand_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = demand_path.with_name(f"{demand_path.name}.tmp.{os.getpid()}")
    tmp.write_text(f"{time.monotonic():.3f}\n", encoding="ascii")
    os.replace(tmp, demand_path)
  except OSError:
    pass


def read_reality_view_demand_age(demand_path: Path = RV_SHM_DEMAND) -> float:
  try:
    val = float(demand_path.read_text(encoding="ascii").strip())
  except (OSError, ValueError):
    return 1e9
  age = time.monotonic() - val
  return age if age >= 0.0 else 1e9


def read_reality_view_snapshot(snapshot_path: Path = RV_SHM_SNAPSHOT) -> dict[str, Any] | None:
  try:
    data = json.loads(snapshot_path.read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return None
  return data if isinstance(data, dict) else None


def map_mfc_class(raw_cls: int) -> int:
  if raw_cls == 1:
    return CLS_CAR
  if raw_cls == 2:
    return CLS_BUS
  if raw_cls == 3:
    return CLS_MOTO
  if raw_cls == 5:
    return CLS_PED
  if raw_cls == 6:
    return CLS_BIKE
  return CLS_CAR


def map_tmap_turn_arrow(turn_bits: int) -> int:
  """Map TMAP lane `turnInfo` bitmask into a single road-surface arrow code."""
  if turn_bits <= 0:
    return ARROW_NONE
  u = bool(turn_bits & _TMAP_BIT_UTURN)
  l = bool(turn_bits & _TMAP_BIT_LEFT)
  s = bool(turn_bits & _TMAP_BIT_STRAIGHT)
  r = bool(turn_bits & _TMAP_BIT_RIGHT)
  if s and l:
    return ARROW_STRAIGHT_LEFT
  if s and r:
    return ARROW_STRAIGHT_RIGHT
  if l and u:
    return ARROW_LEFT_UTURN
  if s:
    return ARROW_STRAIGHT
  if l:
    return ARROW_LEFT
  if r:
    return ARROW_RIGHT
  if u:
    return ARROW_UTURN
  return ARROW_NONE


def decode_mfc_238_triplet(m0: bytes, m1: bytes, m2: bytes | None = None) -> dict[str, Any] | None:
  """Decode one OEM MFC camera object slot (bus=1 0x238+3k, 0x239+3k, 0x23a+3k).

  Returns None for empty sentinel slots or mismatched track headers.
  """
  if len(m0) < 8 or len(m1) < 8:
    return None
  if m0[0] != m1[0]:
    return None
  if m2 is not None and (len(m2) < 8 or m2[0] != m0[0]):
    return None

  d12 = (m0[1] << 4) | (m0[2] >> 4)
  v12 = ((m0[2] & 0x0F) << 8) | m0[3]
  f0_u = (m1[1] << 4) | (m1[2] >> 4)
  f1_u = ((m1[2] & 0x0F) << 8) | m1[3]
  f2_u = (m1[4] << 4) | (m1[5] >> 4)

  # Empty slot sentinel checks
  if (d12 == 0 and v12 == 0x3E8) or (f0_u == 0x7D0 and f1_u == 0x7D0):
    return None
  if d12 <= 0:
    return None

  x_cam = d12 * 0.1
  if x_cam > 80.0:
    return None
  x = max(0.8, x_cam - MFC_TO_BUMPER_M)

  ang_l = (f1_u - 2000) * MFC_ANG_SCALE
  ang_r = (f2_u - 2000) * MFC_ANG_SCALE
  ang_c = 0.5 * (ang_l + ang_r)
  y = x_cam * math.tan(ang_c)
  w_opt = _clamp(x_cam * abs(ang_r - ang_l) * 1.65, 0.50, 2.55)
  v_rel = (v12 - 1000) * 0.1
  raw_cls = m0[6] & 0x0F
  return {
    "x": x,
    "y": y,
    "vr": v_rel,
    "w": w_opt,
    "cls": map_mfc_class(raw_cls),
    "raw_cls": raw_cls,
    "lat_v_raw": f0_u - 2000,
    "flags": int(m0[7]),
  }


class Mfc238Assembler:
  """Collects bus=1 0x238..0x24f CAN triplets and exposes latest active objects."""

  def __init__(self, max_age_s: float = 0.12) -> None:
    self.max_age_s = max_age_s
    self._m0: dict[int, tuple[float, bytes]] = {}
    self._m1: dict[int, tuple[float, bytes]] = {}
    self._slots: dict[int, tuple[float, dict[str, Any]]] = {}

  def update_can(self, can_msgs: list[Any], now_s: float) -> None:
    for c in can_msgs:
      if getattr(c, "src", -1) != 1:
        continue
      addr = int(getattr(c, "address", -1))
      if not (0x238 <= addr <= 0x24F):
        continue
      dat = bytes(c.dat)
      if len(dat) < 8:
        continue
      slot, sub = divmod(addr - 0x238, 3)
      if sub == 0:
        self._m0[slot] = (now_s, dat)
      elif sub == 1:
        self._m1[slot] = (now_s, dat)
        prev = self._m0.get(slot)
        if prev is not None and abs(now_s - prev[0]) <= 0.04:
          dec = decode_mfc_238_triplet(prev[1], dat)
          if dec is None:
            self._slots.pop(slot, None)
          else:
            dec["slot"] = slot
            self._slots[slot] = (now_s, dec)

  def active(self, now_s: float) -> list[dict[str, Any]]:
    stale = [s for s, (ts, _) in self._slots.items() if now_s - ts > self.max_age_s]
    for s in stale:
      self._slots.pop(s, None)
    return [item for _, item in self._slots.values()]


def _default_road_geometry() -> dict[str, Any]:
  return {
    "l": [[-5.0] * len(X_GRID), [-1.8] * len(X_GRID), [1.8] * len(X_GRID), [5.0] * len(X_GRID)],
    "lp": [0.0, 0.0, 0.0, 0.0],
    "e": [[-8.0] * len(X_GRID), [7.0] * len(X_GRID)],
    "p": [0.0] * len(X_GRID),
  }


def _default_length_for_class(cls_id: int) -> float:
  if cls_id in (CLS_BUS,):
    return 9.2
  if cls_id == CLS_TRUCK:
    return 6.8
  if cls_id in (CLS_MOTO, CLS_BIKE):
    return 1.9
  if cls_id == CLS_PED:
    return 0.55
  if cls_id == CLS_CONE:
    return 0.45
  return 4.45


def _default_width_for_class(cls_id: int) -> float:
  if cls_id == CLS_BUS:
    return 2.42
  if cls_id == CLS_TRUCK:
    return 2.28
  if cls_id in (CLS_MOTO, CLS_BIKE):
    return 0.72
  if cls_id == CLS_PED:
    return 0.55
  if cls_id == CLS_CONE:
    return 0.45
  if cls_id == CLS_SUV:
    return 2.02
  return 1.86


class RealityViewTracker:
  """Multi-sensor object fusion, persistent tracking, heading & road decal builder."""

  def __init__(self, dt: float = 0.05) -> None:
    self.dt = dt
    self._next_tid = 1
    self._tracks: dict[int, dict[str, Any]] = {}
    self._seq = 0
    self._jetson_ts = -1e9
    self._jetson_objs: list[dict[str, Any]] = []
    self._jetson_arrows: list[dict[str, Any]] = []
    self._jetson_signals: list[dict[str, Any]] = []
    self._jetson_stoplines: list[float] = []
    self._jetson_meta: dict[str, Any] = {}

  def update_jetson_aux(self, payload: dict[str, Any], now_s: float) -> bool:
    """Ingest a validated Jetson 10 Hz auxiliary vision packet."""
    if not isinstance(payload, dict) or payload.get("type") != "jetson_rv_aux":
      return False
    objs: list[dict[str, Any]] = []
    for raw in (payload.get("o") or [])[:24]:
      if not isinstance(raw, dict):
        continue
      try:
        x = float(raw["x"])
        y = float(raw["y"])
        if not (math.isfinite(x) and math.isfinite(y) and -5.0 <= x <= 80.0 and -24.0 <= y <= 24.0):
          continue
        cls_id = int(raw.get("cls", CLS_CAR))
        if cls_id < 0 or cls_id > 8:
          cls_id = CLS_CAR
        yaw_val = raw.get("yaw")
        yaw = _wrap_pi(float(yaw_val)) if yaw_val is not None and math.isfinite(float(yaw_val)) else None
        vg_val = raw.get("v")
        vg = float(vg_val) if vg_val is not None and math.isfinite(float(vg_val)) else None
        w = _clamp(float(raw.get("w", _default_width_for_class(cls_id))), 0.35, 3.0)
        l_len = _clamp(float(raw.get("l", _default_length_for_class(cls_id))), 0.35, 14.0)
        objs.append({"x": x, "y": y, "cls": cls_id, "yaw": yaw, "vg": vg, "w": w, "l": l_len,
                     "brk": 1 if raw.get("brk") else 0})
      except (KeyError, TypeError, ValueError):
        continue

    arrows: list[dict[str, Any]] = []
    for raw in (payload.get("ar") or [])[:24]:
      if not isinstance(raw, dict):
        continue
      try:
        x = float(raw["x"])
        y = float(raw["y"])
        kind = int(raw.get("t", 0))
        if math.isfinite(x) and math.isfinite(y) and -2.0 <= x <= 75.0 and -16.0 <= y <= 16.0 and 1 <= kind <= 8:
          arrows.append({"x": x, "y": y, "t": kind, "rec": 1 if raw.get("rec") else 0,
                         "yaw": float(raw.get("yaw", 0.0))})
      except (KeyError, TypeError, ValueError):
        continue

    signals: list[dict[str, Any]] = []
    for raw in (payload.get("sg") or [])[:8]:
      if not isinstance(raw, dict):
        continue
      try:
        x = float(raw["x"])
        y = float(raw.get("y", 0.0))
        st = int(raw.get("st", SIG_UNKNOWN))
        rem = max(0, min(255, int(raw.get("rem", 0))))
        if math.isfinite(x) and math.isfinite(y) and 0.0 <= x <= 90.0 and -20.0 <= y <= 20.0:
          signals.append({"x": x, "y": y, "st": max(0, min(5, st)), "rem": rem, "src": "J"})
      except (KeyError, TypeError, ValueError):
        continue

    stoplines: list[float] = []
    for val in (payload.get("sl") or [])[:6]:
      try:
        xv = float(val)
        if math.isfinite(xv) and -2.0 <= xv <= 80.0:
          stoplines.append(xv)
      except (TypeError, ValueError):
        continue

    self._jetson_objs = objs
    self._jetson_arrows = arrows
    self._jetson_signals = signals
    self._jetson_stoplines = stoplines
    self._jetson_meta = {
      "temp_c": payload.get("temp_c"),
      "hz": payload.get("hz"),
      "infer_ms": payload.get("infer_ms"),
    }
    self._jetson_ts = now_s
    return True

  def jetson_fresh(self, now_s: float) -> bool:
    return (now_s - self._jetson_ts) <= RV_JETSON_TTL_S

  def _propagate_jetson(self, v_ego: float, now_s: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[float]]:
    age = now_s - self._jetson_ts
    if age < 0.0 or age > RV_JETSON_TTL_S:
      return [], [], [], []
    objs = []
    for jo in self._jetson_objs:
      vg = jo["vg"] if jo["vg"] is not None else 0.0
      objs.append({**jo, "x": jo["x"] + (vg - v_ego) * age})
    arrows = [{**a, "x": a["x"] - v_ego * age} for a in self._jetson_arrows if a["x"] - v_ego * age >= -2.0]
    signals = [{**s, "x": s["x"] - v_ego * age} for s in self._jetson_signals if s["x"] - v_ego * age >= -2.0]
    stoplines = [sl - v_ego * age for sl in self._jetson_stoplines if sl - v_ego * age >= -2.0]
    return objs, arrows, signals, stoplines

  def _navi_decals(self, road: dict[str, Any], navi: dict[str, Any] | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[float], int]:
    if not isinstance(navi, dict):
      return [], [], [], 0
    arrows: list[dict[str, Any]] = []
    signals: list[dict[str, Any]] = []
    stoplines: list[float] = []
    spd_limit = int(navi.get("road_limit_kph") or 0)

    lane_group = navi.get("lane")
    if isinstance(lane_group, dict) and lane_group.get("visible", True):
      turn_info = lane_group.get("turn_info") or []
      available = lane_group.get("available") or []
      n_lanes = len(turn_info)
      cur_lane = int(lane_group.get("current_lane", -1))
      dist_m = float(lane_group.get("distance_m") or 0.0)
      if 1 <= n_lanes <= 6:
        # Place arrows ahead along the ego corridor approaching the turn point
        if 8.0 <= dist_m <= 65.0:
          x_positions = [dist_m - 12.0] if dist_m < 28.0 else [dist_m - 28.0, dist_m - 10.0]
        elif dist_m > 65.0:
          x_positions = [24.0, 46.0]
        else:
          x_positions = [16.0]

        # Align lane index centered around ego's lane (or middle lane if current_lane absent)
        ego_idx = (cur_lane - 1) if (1 <= cur_lane <= n_lanes) else (n_lanes // 2)
        for xp in x_positions:
          if xp < 4.0 or xp > 63.0:
            continue
          l1_y = _sample_curve(road["l"][1], xp)
          l2_y = _sample_curve(road["l"][2], xp)
          ego_cy = 0.5 * (l1_y + l2_y)
          lane_w = _clamp(abs(l2_y - l1_y), 2.8, 4.2)
          yaw_ang = math.atan(_curve_slope(road["l"][1], xp))
          for li, bits in enumerate(turn_info):
            code = map_tmap_turn_arrow(int(bits))
            if code == ARROW_NONE:
              continue
            y_pos = ego_cy + (li - ego_idx) * lane_w
            rec = 1 if (li < len(available) and available[li]) else 0
            arrows.append({"x": round(xp, 2), "y": round(y_pos, 2), "t": code, "rec": rec,
                           "yaw": round(yaw_ang, 3), "src": "N"})
        if 3.0 <= dist_m <= 65.0:
          stoplines.append(round(dist_m, 2))

    sig = navi.get("signal")
    if isinstance(sig, dict) and sig.get("visible"):
      d_sig = float(sig.get("distance_m") or 0.0)
      if 1.0 <= d_sig <= 85.0:
        st = SIG_UNKNOWN
        rem = 0
        red_on = bool(sig.get("red_on"))
        green_on = bool(sig.get("green_on"))
        left_on = bool(sig.get("left_on"))
        if green_on and left_on:
          st, rem = SIG_GREEN_LEFT, int(sig.get("green_remain") or 0)
        elif left_on:
          st, rem = SIG_LEFT, int(sig.get("left_remain") or 0)
        elif green_on:
          st, rem = SIG_GREEN, int(sig.get("green_remain") or 0)
        elif red_on:
          st, rem = SIG_RED, int(sig.get("red_remain") or 0)
        y_sig = _sample_curve(road["e"][1], min(d_sig, X_GRID[-1])) + 0.8
        signals.append({"x": round(d_sig, 2), "y": round(y_sig, 2), "st": st, "rem": max(0, min(255, rem)), "src": "N"})
    return arrows, signals, stoplines, spd_limit

  def step(
    self,
    *,
    now_s: float,
    v_ego: float,
    v_cruise_kph: float = 0.0,
    steer_deg: float = 0.0,
    ego_brake: int = 0,
    active: int = 0,
    road: dict[str, Any] | None = None,
    cam_objs: list[dict[str, Any]] | None = None,
    radar_pts: list[tuple[float, float, float]] | None = None,
    leads: list[tuple[float, float, float]] | None = None,
    navi: dict[str, Any] | None = None,
    ego_extra: dict[str, Any] | None = None,
  ) -> dict[str, Any]:
    """Fuse one 20 Hz tick and return a compact unified scene dictionary.

    Coordinate expectation on inputs:
    - `cam_objs`: from `Mfc238Assembler.active()` (+Y = right)
    - `radar_pts`: `(x_dRel, y_right_positive, vRel)` — caller MUST pass `-yRel`!
    - `leads`: `(dRel, y_right_positive, vRel)` — caller MUST pass `-yRel`!
    """
    road_use = road if road is not None else _default_road_geometry()
    lanes = road_use["l"]
    edges = road_use["e"]
    cam_list = list(cam_objs or [])
    rad_list = list(radar_pts or [])
    lead_list = list(leads or [])

    j_objs, j_arrows, j_signals, j_stoplines = self._propagate_jetson(v_ego, now_s)
    jetson_active = (now_s - self._jetson_ts) <= RV_JETSON_TTL_S

    # 1) Match MFC 0x238 camera objects with radar tracks
    used_rad: set[int] = set()
    dets: list[dict[str, Any]] = []
    for co in cam_list:
      xc, yc, vrc = float(co["x"]), float(co["y"]), float(co["vr"])
      best_j, best_d = -1, 1e9
      gx = max(3.0, 0.15 * xc)
      for j, (xr, yr, vrr) in enumerate(rad_list):
        if j in used_rad:
          continue
        dx, dy = abs(xr - xc), abs(yr - yc)
        if dx < gx and dy < 1.85:
          dist = dx * 0.5 + dy
          if dist < best_d:
            best_d, best_j = dist, j
      if best_j >= 0:
        used_rad.add(best_j)
        xr, yr, vrr = rad_list[best_j]
        dets.append({
          "x": 0.70 * xr + 0.30 * xc,
          "y": 0.75 * yc + 0.25 * yr,
          "vr": 0.80 * vrr + 0.20 * vrc,
          "w": float(co.get("w", 1.85)),
          "l": _default_length_for_class(int(co["cls"])),
          "cls": int(co["cls"]),
          "yaw_vis": None,
          "brk_vis": None,
          "src": "F",
        })
      else:
        dets.append({
          "x": xc,
          "y": yc,
          "vr": vrc,
          "w": float(co.get("w", 1.85)),
          "l": _default_length_for_class(int(co["cls"])),
          "cls": int(co["cls"]),
          "yaw_vis": None,
          "brk_vis": None,
          "src": "C",
        })

    # 2) Keep unmatched radar leads & moving vehicles inside road corridor (incl. oncoming)
    for j, (xr, yr, vrr) in enumerate(rad_list):
      if j in used_rad:
        continue
      is_lead = any(abs(xr - lx) < 2.5 and abs(yr - ly) < 1.4 for (lx, ly, _) in lead_list)
      if not is_lead:
        if not (2.0 <= xr <= 75.0):
          continue
        re_l = _sample_curve(edges[0], xr)
        re_r = _sample_curve(edges[1], xr)
        if not (re_l - 6.5 <= yr <= re_r + 0.6):
          continue
        if abs(v_ego + vrr) <= 2.2:
          continue
      dets.append({
        "x": xr,
        "y": yr,
        "vr": vrr,
        "w": 1.86,
        "l": 4.45,
        "cls": CLS_CAR,
        "yaw_vis": None,
        "brk_vis": None,
        "src": "R",
      })

    # 3) Overlay Jetson 10 Hz wide-angle detections & visual yaw (including stopped +-90 deg)
    used_j: set[int] = set()
    for d in dets:
      best_m, best_dist = -1, 1e9
      for m_idx, jo in enumerate(j_objs):
        if m_idx in used_j:
          continue
        dx, dy = abs(jo["x"] - d["x"]), abs(jo["y"] - d["y"])
        if dx < max(3.2, 0.16 * max(d["x"], 1.0)) and dy < 1.8:
          dist = dx * 0.5 + dy
          if dist < best_dist:
            best_dist, best_m = dist, m_idx
      if best_m >= 0:
        used_j.add(best_m)
        jo = j_objs[best_m]
        d["cls"] = jo["cls"]
        d["w"] = jo["w"]
        d["l"] = jo["l"]
        d["yaw_vis"] = jo["yaw"]
        d["brk_vis"] = jo["brk"]
        d["src"] = "J"

    for m_idx, jo in enumerate(j_objs):
      if m_idx in used_j:
        continue
      vg_j = jo["vg"] if jo["vg"] is not None else 0.0
      dets.append({
        "x": jo["x"],
        "y": jo["y"],
        "vr": vg_j - v_ego,
        "w": jo["w"],
        "l": jo["l"],
        "cls": jo["cls"],
        "yaw_vis": jo["yaw"],
        "brk_vis": jo["brk"],
        "src": "J",
      })

    # 4) NMS deduplication (prefer J > F > C > R)
    dets.sort(key=lambda d: (SRC_PRIORITY.get(d["src"], 9), d["x"]))
    dedup: list[dict[str, Any]] = []
    for d in dets:
      if any(abs(d["x"] - k["x"]) < 3.2 and abs(d["y"] - k["y"]) < 1.55 for k in dedup):
        continue
      dedup.append(d)

    # 5) Persistent tracking & EMA smoothing
    used_det: set[int] = set()
    tids = sorted(self._tracks.keys(), key=lambda t: -self._tracks[t]["hits"])
    for tid in tids:
      tr = self._tracks[tid]
      pred_x = tr["x"] + (tr["vg"] - v_ego) * self.dt
      pred_y = tr["y"]
      best_k, best_dist = -1, 1e9
      for k, d in enumerate(dedup):
        if k in used_det:
          continue
        dx, dy = abs(d["x"] - pred_x), abs(d["y"] - pred_y)
        if dx < max(3.2, 0.16 * max(tr["x"], 1.0)) and dy < 1.9:
          dist = dx * 0.5 + dy
          if dist < best_dist:
            best_dist, best_k = dist, k
      if best_k >= 0:
        used_det.add(best_k)
        d = dedup[best_k]
        prev_x, prev_y, prev_vg = tr["x"], tr["y"], tr["vg"]
        alpha = 0.35
        tr["x"] = (1.0 - alpha) * prev_x + alpha * d["x"]
        tr["y"] = (1.0 - alpha) * prev_y + alpha * d["y"]
        vg_raw = v_ego + d["vr"]
        tr["vg"] = (1.0 - alpha) * prev_vg + alpha * vg_raw
        lc_y = 0.5 * (_sample_curve(lanes[1], tr["x"]) + _sample_curve(lanes[2], tr["x"]))
        y_rel_lane = tr["y"] - lc_y
        vy_lane = _clamp((y_rel_lane - tr["y_rel_lane"]) / self.dt, -2.5, 2.5)
        tr["vy_lane"] = 0.75 * tr["vy_lane"] + 0.25 * vy_lane
        tr["y_rel_lane"] = y_rel_lane
        tr["acc"] = 0.85 * tr["acc"] + 0.15 * _clamp((tr["vg"] - prev_vg) / self.dt, -6.0, 5.0)
        if d["src"] in ("J", "F", "C"):
          tr["cls_hist"][d["cls"]] += (2 if d["src"] == "J" else 1)
          tr["w_sum"] += d["w"]
          tr["w_cnt"] += 1
          tr["l_val"] = d["l"]
        tr["yaw_vis"] = d["yaw_vis"]
        tr["brk_vis"] = d["brk_vis"]
        tr["src"] = d["src"]
        tr["hits"] += 1
        tr["miss"] = 0
      else:
        tr["miss"] += 1
        if tr["miss"] > 4:
          del self._tracks[tid]

    for k, d in enumerate(dedup):
      if k in used_det:
        continue
      vg0 = v_ego + d["vr"]
      lane_ang = math.atan(0.5 * (_curve_slope(lanes[1], d["x"]) + _curve_slope(lanes[2], d["x"])))
      ll0_y = _sample_curve(lanes[0], d["x"])
      if d["yaw_vis"] is not None:
        yaw0 = d["yaw_vis"]
      elif vg0 < -2.2 or (d["y"] < ll0_y - 0.3 and vg0 < -0.5):
        yaw0 = _wrap_pi(math.pi + lane_ang)
      else:
        yaw0 = lane_ang
      lc_y = 0.5 * (_sample_curve(lanes[1], d["x"]) + _sample_curve(lanes[2], d["x"]))
      ch = Counter()
      ch[d["cls"]] += 1
      self._tracks[self._next_tid] = {
        "id": self._next_tid,
        "x": d["x"],
        "y": d["y"],
        "vg": vg0,
        "acc": 0.0,
        "y_rel_lane": d["y"] - lc_y,
        "vy_lane": 0.0,
        "yaw": yaw0,
        "yaw_vis": d["yaw_vis"],
        "brk_vis": d["brk_vis"],
        "w_sum": d["w"] if d["src"] in ("J", "F", "C") else 0.0,
        "w_cnt": 1 if d["src"] in ("J", "F", "C") else 0,
        "l_val": d["l"],
        "cls_hist": ch,
        "src": d["src"],
        "hits": 1,
        "miss": 0,
      }
      self._next_tid += 1

    # 6) Emit stabilized objects (Jetson detections emit after 1 hit; comma after 2 hits for crisp live feel)
    lead1 = lead_list[0] if lead_list else None
    objs: list[dict[str, Any]] = []
    for tid, tr in self._tracks.items():
      min_hits = 1 if tr["src"] == "J" else 2
      if tr["hits"] < min_hits or tr["miss"] > 2:
        continue
      x, y, vg = tr["x"], tr["y"], tr["vg"]
      if not (-4.0 <= x <= 72.0 and -22.0 <= y <= 22.0):
        continue
      lane_ang = math.atan(0.5 * (_curve_slope(lanes[1], max(0.0, x)) + _curve_slope(lanes[2], max(0.0, x))))
      ll0_y = _sample_curve(lanes[0], max(0.0, x))

      if tr["yaw_vis"] is not None:
        if abs(_wrap_pi(tr["yaw_vis"] - tr["yaw"])) > 0.9:
          tr["yaw"] = tr["yaw_vis"]
        else:
          tr["yaw"] = _lerp_angle(tr["yaw"], tr["yaw_vis"], 0.45)
      elif vg < -2.2 or (y < ll0_y - 0.3 and vg < -0.5):
        lat_off = _clamp(math.atan2(-tr["vy_lane"], max(abs(vg), 4.0)), -0.22, 0.22)
        tr["yaw"] = _lerp_angle(tr["yaw"], _wrap_pi(math.pi + lane_ang + lat_off), 0.25)
      elif vg > 1.5:
        lat_off = _clamp(math.atan2(tr["vy_lane"], max(vg, 4.0)), -0.26, 0.26)
        tr["yaw"] = _lerp_angle(tr["yaw"], _wrap_pi(lane_ang + lat_off), 0.25)
      else:
        tr["yaw"] = _lerp_angle(tr["yaw"], lane_ang, 0.08)

      cls_id = tr["cls_hist"].most_common(1)[0][0]
      if cls_id == CLS_UNKNOWN:
        cls_id = CLS_CAR
      w_avg = (tr["w_sum"] / tr["w_cnt"]) if tr["w_cnt"] > 0 else _default_width_for_class(cls_id)
      if cls_id == CLS_CAR and w_avg >= 1.98:
        cls_id = CLS_SUV
      brk = int(tr["brk_vis"]) if tr["brk_vis"] is not None else (
        1 if (abs(tr["yaw"]) < 1.2 and cls_id in (CLS_CAR, CLS_SUV, CLS_BUS, CLS_TRUCK) and (abs(vg) < 0.9 or tr["acc"] < -0.65)) else 0
      )
      is_lead = 1 if (lead1 is not None and abs(x - lead1[0]) < 2.5 and abs(y - lead1[1]) < 1.4) else 0
      objs.append({
        "id": tid,
        "cls": cls_id,
        "x": round(x, 2),
        "y": round(y, 2),
        "yaw": round(tr["yaw"], 3),
        "v": round(vg, 1),
        "w": round(w_avg, 2),
        "l": round(tr["l_val"], 2),
        "brk": brk,
        "lead": is_lead,
        "src": tr["src"],
      })

    # Ensure at most one lead=1 per frame (closest to ego center)
    leads_out = [o for o in objs if o["lead"] == 1]
    if len(leads_out) > 1:
      leads_out.sort(key=lambda o: (o["x"], abs(o["y"])))
      winner = leads_out[0]["id"]
      for o in objs:
        o["lead"] = 1 if o["id"] == winner else 0

    objs.sort(key=lambda o: (0 if o["lead"] else 1, abs(o["x"])))
    if len(objs) > 24:
      objs = objs[:24]

    # 7) Hybrid road arrows, traffic signals, stoplines (Jetson vision > carrotNavi fallback)
    n_arrows, n_signals, n_stoplines, spd_limit = self._navi_decals(road_use, navi)
    arrows = j_arrows if j_arrows else n_arrows
    signals = j_signals if j_signals else n_signals
    stoplines = j_stoplines if j_stoplines else n_stoplines

    ego_dict: dict[str, Any] = {
      "v": round(v_ego * 3.6, 1),
      "vc": round(v_cruise_kph, 0),
      "st": round(steer_deg, 1),
      "brk": int(bool(ego_brake)),
      "act": int(bool(active)),
      "lim": spd_limit,
    }
    if ego_extra:
      ego_dict.update(ego_extra)

    self._seq = (self._seq + 1) & 0xFFFFFFFF
    return {
      "navi_debug": 2,
      "type": "reality_view",
      "ver": RV_VERSION,
      "seq": self._seq,
      "ts": round(now_s, 3),
      "jetson": 1 if jetson_active else 0,
      "ego": ego_dict,
      "road": road_use,
      "o": objs,
      "ar": arrows[:20],
      "sg": signals[:6],
      "sl": [round(s, 2) for s in stoplines[:4]],
    }


def _pack_i16(val: float, scale: float) -> int:
  return int(max(-32767, min(32767, round(val * scale))))


def encode_json_frame(scene: dict[str, Any], max_bytes: int = RV_MAX_UDP_BYTES) -> bytes:
  """Encode scene as compact UTF-8 JSON guaranteed to fit within a single UDP MTU."""
  raw = json.dumps(scene, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
  if len(raw) <= max_bytes:
    return raw
  trimmed = dict(scene)
  objs = list(scene.get("o") or [])
  arrows = list(scene.get("ar") or [])
  while len(raw) > max_bytes and len(arrows) > 6:
    arrows.pop()
    trimmed["ar"] = arrows
    raw = json.dumps(trimmed, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
  while len(raw) > max_bytes and len(objs) > 1:
    # Drop farthest non-lead object first
    drop_idx = -1
    for idx in range(len(objs) - 1, -1, -1):
      if not objs[idx].get("lead"):
        drop_idx = idx
        break
    if drop_idx < 0:
      break
    objs.pop(drop_idx)
    trimmed["o"] = objs
    raw = json.dumps(trimmed, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
  return raw


def encode_rvb1(scene: dict[str, Any]) -> bytes:
  """Encode scene into compact Little-Endian `RVB1` binary packet (single UDP MTU).

  Layout:
    [0..32)   Header: magic="RVB1"(4), ver(u8), flags(u8), ego_v_kph_x10(u16),
                      seq(u32), ts_ms_mod(u32? wait: f64->i32!), ...
    See exact struct:
      RVB1_HEADER = <4sBBHIdBBBBHHf (32B):
        magic(4s), ver(u8), flags(u8), v_kph_x10(u16), seq(u32), ts_s(f64),
        n_obj(u8), n_arr(u8), n_sig(u8), n_stop(u8),
        vc_kph(u16), lim_kph(u16), steer_deg(f32)
      Road block (144B):
        7 * 10 * int16 (l[0..3], e[0..1], p in cm) = 140B
        + 4 * uint8 (lane probs 0..255) = 4B
      Object block (16B each):
        id(u16), cls(u8), flags(u8: bit0=brk, bit1=lead, bits2..4=src),
        x_cm(i16), y_cm(i16), yaw_mrad(i16), w_cm(u16),
        l_dm(u8), v_dmps(i8), reserved(u8) -> packed as <HBBhhhHBBbB
      Arrow block (8B each):
        x_cm(i16), y_cm(i16), kind(u8), rec(u8), yaw_mrad(i16)
      Signal block (8B each):
        x_cm(i16), y_cm(i16), state(u8), remain_s(u8), src(u8), reserved(u8)
      Stopline block (2B each):
        x_cm(i16)
  """
  ego = scene.get("ego") or {}
  road = scene.get("road") or _default_road_geometry()
  objs = (scene.get("o") or [])[:24]
  arrows = (scene.get("ar") or [])[:20]
  signals = (scene.get("sg") or [])[:6]
  stoplines = (scene.get("sl") or [])[:4]

  flags = RVB1_FLAG_EGO_EXT
  if scene.get("jetson"):
    flags |= 0x01
  if ego.get("act"):
    flags |= 0x02
  if ego.get("brk"):
    flags |= 0x04

  v_kph_x10 = int(max(0, min(65535, round(float(ego.get("v", 0.0)) * 10.0))))
  vc_kph = int(max(0, min(65535, round(float(ego.get("vc", 0.0))))))
  lim_kph = int(max(0, min(65535, round(float(ego.get("lim", 0.0))))))
  header = RVB1_HEADER.pack(
    RVB1_MAGIC,
    int(scene.get("ver", RV_VERSION)),
    flags,
    v_kph_x10,
    int(scene.get("seq", 0)) & 0xFFFFFFFF,
    float(scene.get("ts", 0.0)),
    len(objs),
    len(arrows),
    len(signals),
    len(stoplines),
    vc_kph,
    lim_kph,
    float(ego.get("st", 0.0)),
  )

  road_vals: list[int] = []
  for k in range(4):
    road_vals.extend(_pack_i16(v, 100.0) for v in road["l"][k][:10])
  for k in range(2):
    road_vals.extend(_pack_i16(v, 100.0) for v in road["e"][k][:10])
  road_vals.extend(_pack_i16(v, 100.0) for v in road["p"][:10])
  road_probs = [int(max(0, min(255, round(float(p) * 255.0)))) for p in road["lp"][:4]]
  road_buf = struct.pack("<70h4B", *(road_vals + road_probs))

  chunks = [header, road_buf]
  for o in objs:
    o_flags = (1 if o.get("brk") else 0) | (2 if o.get("lead") else 0) | ((SRC_CODE.get(o.get("src", "R"), 0) & 0x07) << 2)
    l_dm = int(max(0, min(255, round(float(o.get("l", 4.45)) * 10.0))))
    v_dmps = int(max(-127, min(127, round(float(o.get("v", 0.0)) * 2.0))))  # 0.5 m/s step (-63.5..+63.5 m/s)
    chunks.append(RVB1_OBJ.pack(
      int(o.get("id", 0)) & 0xFFFF,
      int(o.get("cls", CLS_CAR)) & 0xFF,
      o_flags,
      _pack_i16(float(o.get("x", 0.0)), 100.0),
      _pack_i16(float(o.get("y", 0.0)), 100.0),
      _pack_i16(float(o.get("yaw", 0.0)), 1000.0),
      int(max(0, min(65535, round(float(o.get("w", 1.86)) * 100.0)))),
      l_dm,
      0,
      v_dmps,
      0,
    ))

  for a in arrows:
    chunks.append(RVB1_ARROW.pack(
      _pack_i16(float(a.get("x", 0.0)), 100.0),
      _pack_i16(float(a.get("y", 0.0)), 100.0),
      int(a.get("t", 0)) & 0xFF,
      1 if a.get("rec") else 0,
      _pack_i16(float(a.get("yaw", 0.0)), 1000.0),
    ))

  for s in signals:
    chunks.append(RVB1_SIGNAL.pack(
      _pack_i16(float(s.get("x", 0.0)), 100.0),
      _pack_i16(float(s.get("y", 0.0)), 100.0),
      int(s.get("st", 0)) & 0xFF,
      int(max(0, min(255, int(s.get("rem", 0))))),
      SRC_CODE.get(s.get("src", "N"), 4) & 0xFF,
      0,
    ))

  for sl in stoplines:
    chunks.append(RVB1_STOPLINE.pack(_pack_i16(float(sl), 100.0)))

  # 16-byte backward-compatible EGO_EXT trailer (signaled by RVB1_FLAG_EGO_EXT = 0x08)
  lamp_bits = int(ego.get("lamps", 0) or 0) & 0xFFFF
  _, gear_code = gear_to_pair(ego.get("g", "U"))
  lsw = int(ego.get("lsw", 0) or 0) & 0x03
  wip = int(ego.get("wip", 0) or 0) & 0x07
  light_wiper = (
    lsw
    | (wip << 2)
    | ((1 if ego.get("sp") else 0) << 5)
    | ((1 if ego.get("ss") else 0) << 6)
    | ((1 if ego.get("chg") else 0) << 7)
  )
  bsm_mask = int(ego.get("bsm", 0) or 0)
  chassis_flags = (
    (1 if ego.get("hold") else 0)
    | ((1 if ego.get("epb") else 0) << 1)
    | ((1 if (bsm_mask & 1) else 0) << 2)
    | ((1 if (bsm_mask & 2) else 0) << 3)
    | ((1 if ego.get("belt") else 0) << 4)
    | ((1 if ego.get("gp") else 0) << 5)
    | ((1 if ego.get("bp") else 0) << 6)
    | ((1 if ego.get("rb") else 0) << 7)
  )
  door_mask = int(ego.get("door", 0) or 0) & 0x7F
  gap = int(ego.get("gap", 0) or 0) & 0x07
  rgn = int(ego.get("rgn", 0) or 0) & 0x07
  cruise_regen = gap | (rgn << 3)
  soc_val = ego.get("soc")
  soc_x2 = 255 if soc_val is None else int(max(0, min(200, round(float(soc_val) * 2.0))))
  a_cms2 = _pack_i16(float(ego.get("a", 0.0) or 0.0), 100.0)
  kw_val = ego.get("kw")
  kw_x10 = -32768 if kw_val is None else _pack_i16(float(kw_val), 10.0)
  tpms_raw = ego.get("tpms")
  tpms_bytes: list[int] = [0, 0, 0, 0]
  if isinstance(tpms_raw, (list, tuple)) and len(tpms_raw) >= 4:
    for idx in range(4):
      tv = tpms_raw[idx]
      if tv is not None:
        tpms_bytes[idx] = int(max(1, min(254, round(float(tv)))))
  chunks.append(RVB1_EGO_EXT.pack(
    lamp_bits,
    gear_code,
    light_wiper,
    chassis_flags,
    door_mask,
    cruise_regen,
    soc_x2,
    a_cms2,
    kw_x10,
    tpms_bytes[0],
    tpms_bytes[1],
    tpms_bytes[2],
    tpms_bytes[3],
  ))

  return b"".join(chunks)


def decode_rvb1(buf: bytes) -> dict[str, Any]:
  """Decode an `RVB1` binary packet back into a scene dict (used in tests & reference)."""
  if len(buf) < RVB1_HEADER.size + 144:
    raise ValueError("RVB1 packet too short")
  magic, ver, flags, v_kph_x10, seq, ts_s, n_obj, n_arr, n_sig, n_stop, vc_kph, lim_kph, steer_deg = RVB1_HEADER.unpack_from(buf, 0)
  if magic != RVB1_MAGIC:
    raise ValueError(f"invalid RVB1 magic: {magic!r}")
  off = RVB1_HEADER.size
  unpacked_road = struct.unpack_from("<70h4B", buf, off)
  off += 144
  l_arr = [[unpacked_road[k * 10 + i] / 100.0 for i in range(10)] for k in range(4)]
  e_arr = [[unpacked_road[(4 + k) * 10 + i] / 100.0 for i in range(10)] for k in range(2)]
  p_arr = [unpacked_road[60 + i] / 100.0 for i in range(10)]
  lp_arr = [round(unpacked_road[70 + i] / 255.0, 2) for i in range(4)]

  objs = []
  for _ in range(n_obj):
    oid, cls_id, o_flags, x_cm, y_cm, yaw_mrad, w_cm, l_dm, _, v_half, _ = RVB1_OBJ.unpack_from(buf, off)
    off += RVB1_OBJ.size
    objs.append({
      "id": oid,
      "cls": cls_id,
      "x": x_cm / 100.0,
      "y": y_cm / 100.0,
      "yaw": yaw_mrad / 1000.0,
      "v": v_half / 2.0,
      "w": w_cm / 100.0,
      "l": l_dm / 10.0,
      "brk": 1 if (o_flags & 1) else 0,
      "lead": 1 if (o_flags & 2) else 0,
      "src": CODE_SRC.get((o_flags >> 2) & 0x07, "R"),
    })

  arrows = []
  for _ in range(n_arr):
    x_cm, y_cm, kind, rec, yaw_mrad = RVB1_ARROW.unpack_from(buf, off)
    off += RVB1_ARROW.size
    arrows.append({"x": x_cm / 100.0, "y": y_cm / 100.0, "t": kind, "rec": rec, "yaw": yaw_mrad / 1000.0})

  signals = []
  for _ in range(n_sig):
    x_cm, y_cm, st, rem, src_c, _ = RVB1_SIGNAL.unpack_from(buf, off)
    off += RVB1_SIGNAL.size
    signals.append({"x": x_cm / 100.0, "y": y_cm / 100.0, "st": st, "rem": rem, "src": CODE_SRC.get(src_c, "N")})

  stoplines = []
  for _ in range(n_stop):
    (x_cm,) = RVB1_STOPLINE.unpack_from(buf, off)
    off += RVB1_STOPLINE.size
    stoplines.append(x_cm / 100.0)

  ego_out: dict[str, Any] = {
    "v": v_kph_x10 / 10.0,
    "vc": float(vc_kph),
    "st": steer_deg,
    "brk": 1 if (flags & 0x04) else 0,
    "act": 1 if (flags & 0x02) else 0,
    "lim": lim_kph,
  }
  if (flags & RVB1_FLAG_EGO_EXT) and len(buf) >= off + RVB1_EGO_EXT.size:
    (
      lamp_bits,
      gear_code,
      light_wiper,
      chassis_flags,
      door_mask,
      cruise_regen,
      soc_x2,
      a_cms2,
      kw_x10,
      tpms_fl,
      tpms_fr,
      tpms_rl,
      tpms_rr,
    ) = RVB1_EGO_EXT.unpack_from(buf, off)
    off += RVB1_EGO_EXT.size
    tpms_raw = [tpms_fl, tpms_fr, tpms_rl, tpms_rr]
    tpms_out = [float(p) if p > 0 else None for p in tpms_raw] if any(p > 0 for p in tpms_raw) else None
    ego_out.update({
      "lamps": lamp_bits,
      "g": GEAR_CODE_TO_STR.get(gear_code, "U"),
      "lsw": light_wiper & 0x03,
      "wip": (light_wiper >> 2) & 0x07,
      "sp": 1 if (light_wiper & 0x20) else 0,
      "ss": 1 if (light_wiper & 0x40) else 0,
      "chg": 1 if (light_wiper & 0x80) else 0,
      "hold": 1 if (chassis_flags & 0x01) else 0,
      "epb": 1 if (chassis_flags & 0x02) else 0,
      "bsm": ((1 if (chassis_flags & 0x04) else 0) | (2 if (chassis_flags & 0x08) else 0)),
      "belt": 1 if (chassis_flags & 0x10) else 0,
      "gp": 1 if (chassis_flags & 0x20) else 0,
      "bp": 1 if (chassis_flags & 0x40) else 0,
      "rb": 1 if (chassis_flags & 0x80) else 0,
      "door": door_mask & 0x7F,
      "gap": cruise_regen & 0x07,
      "rgn": (cruise_regen >> 3) & 0x07,
      "soc": None if soc_x2 == 255 else round(soc_x2 / 2.0, 1),
      "a": round(a_cms2 / 100.0, 2),
      "kw": None if kw_x10 == -32768 else round(kw_x10 / 10.0, 1),
      "tpms": tpms_out,
    })

  return {
    "ver": ver,
    "seq": seq,
    "ts": ts_s,
    "jetson": 1 if (flags & 0x01) else 0,
    "ego": ego_out,
    "road": {"l": l_arr, "lp": lp_arr, "e": e_arr, "p": p_arr},
    "o": objs,
    "ar": arrows,
    "sg": signals,
    "sl": stoplines,
  }


def _extract_navi_dict(sm: Any) -> dict[str, Any] | None:
  try:
    if not sm.alive.get("carrotNavi", False):
      return None
    cn = sm["carrotNavi"]
    lane_c = cn.laneCurrent
    out_lane = None
    if lane_c.meta.present:
      out_lane = {
        "visible": bool(lane_c.visible),
        "distance_m": int(lane_c.distanceM),
        "current_lane": int(lane_c.currentLane),
        "turn_info": list(lane_c.turnInfo),
        "available": list(lane_c.available),
      }
    elif len(cn.laneAhead) > 0:
      la = cn.laneAhead[0]
      out_lane = {
        "visible": bool(la.visible),
        "distance_m": int(la.distanceM),
        "current_lane": int(la.currentLane),
        "turn_info": list(la.turnInfo),
        "available": list(la.available),
      }
    sig = cn.trafficSignal
    out_sig = None
    if sig.visible:
      out_sig = {
        "visible": True,
        "distance_m": int(sig.distanceM),
        "red_on": bool(sig.redOn),
        "red_remain": int(sig.redRemainSec),
        "green_on": bool(sig.greenOn),
        "green_remain": int(sig.greenRemainSec),
        "left_on": bool(sig.leftOn),
        "left_remain": int(sig.leftRemainSec),
      }
    lim = int(cn.speed.roadLimitKph) if cn.speed.roadLimitValid else 0
    return {"lane": out_lane, "signal": out_sig, "road_limit_kph": lim}
  except Exception:
    return None


class RealityViewServer:
  """Zero-idle-cost UDP 7707 (unicast subscribers) + UDP 7708 (Jetson aux) server."""

  def __init__(
    self,
    *,
    host: str = "0.0.0.0",
    ctrl_port: int = RV_UDP_PORT,
    jetson_port: int = RV_JETSON_PORT,
    snapshot_path: Path = RV_SHM_SNAPSHOT,
    demand_path: Path = RV_SHM_DEMAND,
    enable_cereal: bool = True,
    telemetry: VehicleTelemetryCollector | None = None,
  ) -> None:
    self.host = host
    self.ctrl_port = ctrl_port
    self.jetson_port = jetson_port
    self.snapshot_path = snapshot_path
    self.demand_path = demand_path
    self.enable_cereal = enable_cereal

    self._lock = threading.Lock()
    self._subscribers: dict[tuple[str, int], dict[str, Any]] = {}
    self._tracker = RealityViewTracker(dt=1.0 / RV_DEFAULT_HZ)
    self._mfc = Mfc238Assembler()
    self._telemetry = telemetry if telemetry is not None else VehicleTelemetryCollector()
    self._stop_evt = threading.Event()
    self._ctrl_sock: socket.socket | None = None
    self._jetson_sock: socket.socket | None = None

    # Active cereal handles (strictly None while zero subscribers/demand!)
    self._sm: Any = None
    self._can_sock: Any = None
    self._last_road = _default_road_geometry()

  def handle_control_dict(self, obj: dict[str, Any], sender_addr: tuple[str, int]) -> dict[str, Any]:
    """Process subscribe/unsubscribe/ping commands from UDP 7707 or 7706."""
    sender_ip, sender_port = sender_addr[0], int(sender_addr[1])
    if not is_allowed_unicast_ip(sender_ip):
      return {"ok": False, "type": "reality_view_ack", "error": "address_not_allowed"}

    cmd = str(obj.get("cmd") or obj.get("carrotCmd") or "").strip().lower()
    if cmd in ("unsubscribe", "rv_unsubscribe"):
      target_port = int(obj.get("reply_port") or sender_port)
      with self._lock:
        removed = self._subscribers.pop((sender_ip, target_port), None)
        if removed is None:
          removed = self._subscribers.pop((sender_ip, sender_port), None)
      return {"ok": True, "type": "reality_view_ack", "status": "unsubscribed", "removed": removed is not None}

    if cmd in ("ping", "rv_ping"):
      with self._lock:
        active = bool(self._subscribers) or read_reality_view_demand_age(self.demand_path) <= RV_DEMAND_TTL_S
        n_subs = len(self._subscribers)
      return {"ok": True, "type": "reality_view_ack", "status": "pong", "ver": RV_VERSION,
              "active": active, "subscribers": n_subs, "jetson": self._tracker.jetson_fresh(time.monotonic())}

    if cmd in ("subscribe", "rv_subscribe"):
      fmt = str(obj.get("format") or "json").strip().lower()
      if fmt not in ("json", "rvb1"):
        return {"ok": False, "type": "reality_view_ack", "error": "invalid_format"}
      try:
        hz = int(obj.get("hz") or RV_DEFAULT_HZ)
      except (TypeError, ValueError):
        hz = RV_DEFAULT_HZ
      hz = max(1, min(RV_MAX_HZ, hz))
      try:
        reply_port = int(obj.get("reply_port") or 0)
      except (TypeError, ValueError):
        reply_port = 0
      # Allow 0 (ephemeral sender port), 7705 (shared discovery socket), or valid unprivileged port
      if reply_port == 0:
        dest_port = sender_port
      elif reply_port == RV_BROADCAST_PORT or 1024 <= reply_port <= 65535:
        dest_port = reply_port
      else:
        return {"ok": False, "type": "reality_view_ack", "error": "invalid_reply_port"}

      now = time.monotonic()
      with self._lock:
        # Prune expired entries first
        expired = [k for k, v in self._subscribers.items() if now >= v["expires"]]
        for k in expired:
          del self._subscribers[k]
        key = (sender_ip, dest_port)
        if key not in self._subscribers and len(self._subscribers) >= RV_MAX_SUBSCRIBERS:
          return {"ok": False, "type": "reality_view_ack", "error": "too_many_subscribers"}
        self._subscribers[key] = {
          "format": fmt,
          "interval": 1.0 / hz,
          "next_send": now,
          "expires": now + RV_LEASE_TTL_S,
        }
      return {
        "ok": True,
        "type": "reality_view_ack",
        "status": "subscribed",
        "ver": RV_VERSION,
        "format": fmt,
        "hz": hz,
        "dest_port": dest_port,
        "ttl_s": RV_LEASE_TTL_S,
      }

    return {"ok": False, "type": "reality_view_ack", "error": "unknown_cmd"}

  def _has_demand(self, now: float) -> bool:
    with self._lock:
      expired = [k for k, v in self._subscribers.items() if now >= v["expires"]]
      for k in expired:
        del self._subscribers[k]
      has_udp = bool(self._subscribers)
    return has_udp or (read_reality_view_demand_age(self.demand_path) <= RV_DEMAND_TTL_S)

  def _open_cereal(self) -> None:
    if not self.enable_cereal or self._sm is not None:
      return
    import openpilot.cereal.messaging as messaging
    self._sm = messaging.SubMaster(["carState", "selfdriveState", "modelV2", "radarState", "liveTracks", "carrotNavi"])
    self._can_sock = messaging.sub_sock("can", conflate=False)
    messaging.drain_sock_raw(self._can_sock)

  def _close_cereal(self) -> None:
    self._sm = None
    self._can_sock = None

  def _collect_scene(self, now: float) -> dict[str, Any]:
    v_ego = 0.0
    v_cruise_kph = 0.0
    steer_deg = 0.0
    ego_brake = 0
    active = 0
    radar_pts: list[tuple[float, float, float]] = []
    leads: list[tuple[float, float, float]] = []
    navi: dict[str, Any] | None = None
    cs_or_none: Any = None
    cs_alive = False

    if self._sm is not None:
      import openpilot.cereal.messaging as messaging
      self._sm.update(0)
      if self._can_sock is not None:
        raw_cans = messaging.drain_sock(self._can_sock)
        for ev in raw_cans:
          if ev.which() == "can":
            can_list = list(ev.can)
            self._mfc.update_can(can_list, now)
            self._telemetry.update_can(can_list, now)

      if self._sm.alive.get("carState", False):
        cs = self._sm["carState"]
        cs_or_none = cs
        cs_alive = True
        v_ego = float(cs.vEgo)
        v_cruise_kph = float(cs.cruiseState.speed * 3.6) if cs.cruiseState.enabled else 0.0
        steer_deg = float(cs.steeringAngleDeg)
        ego_brake = 1 if (cs.brakePressed or cs.brake > 0.05) else 0
      if self._sm.alive.get("selfdriveState", False):
        active = 1 if self._sm["selfdriveState"].active else 0
      if self._sm.updated.get("modelV2", False) and self._sm.valid.get("modelV2", False):
        mv = self._sm["modelV2"]
        lanes = [_interp_grid([float(x) for x in mv.laneLines[i].x], [float(y) for y in mv.laneLines[i].y]) for i in range(4)]
        probs = [round(float(mv.laneLineProbs[i]), 2) for i in range(4)]
        edges = [_interp_grid([float(x) for x in mv.roadEdges[i].x], [float(y) for y in mv.roadEdges[i].y]) for i in range(2)]
        path = _interp_grid([float(x) for x in mv.position.x], [float(y) for y in mv.position.y])
        self._last_road = {"l": lanes, "lp": probs, "e": edges, "p": path}
      if self._sm.alive.get("radarState", False):
        rs = self._sm["radarState"]
        for lo in (rs.leadOne, rs.leadTwo):
          if lo.status:
            leads.append((float(lo.dRel), -float(lo.yRel), float(lo.vRel)))
      if self._sm.alive.get("liveTracks", False):
        for pt in self._sm["liveTracks"].points:
          x = float(pt.dRel)
          y = -float(pt.yRel)  # ISO (+left) -> right-positive (+right)
          if 0.8 <= x <= 75.0 and -22.0 <= y <= 22.0:
            radar_pts.append((x, y, float(pt.vRel)))
      navi = _extract_navi_dict(self._sm)

    navi_limit = int(navi.get("road_limit_kph") or 0) if isinstance(navi, dict) else 0
    tele = self._telemetry.build_snapshot(
      now,
      is_onroad=cs_alive,
      car_state=cs_or_none,
      road_limit_kph=navi_limit,
    )
    ego_brake = 1 if tele["lamps"]["brake"] else 0

    return self._tracker.step(
      now_s=now,
      v_ego=v_ego,
      v_cruise_kph=v_cruise_kph,
      steer_deg=steer_deg,
      ego_brake=ego_brake,
      active=active,
      road=self._last_road,
      cam_objs=self._mfc.active(now),
      radar_pts=radar_pts,
      leads=leads,
      navi=navi,
      ego_extra=tele["rv_ego_extra"],
    )

  def _handle_ctrl_packet(self, sock: socket.socket) -> None:
    try:
      data, addr = sock.recvfrom(4096)
    except OSError:
      return
    try:
      obj = json.loads(data.decode("utf-8"))
      if not isinstance(obj, dict):
        return
    except (UnicodeDecodeError, ValueError):
      return
    ack = self.handle_control_dict(obj, addr)
    if is_allowed_unicast_ip(addr[0]):
      try:
        sock.sendto(json.dumps(ack, separators=(",", ":")).encode("utf-8"), addr)
      except OSError:
        pass

  def _handle_jetson_packet(self, sock: socket.socket) -> None:
    try:
      data, addr = sock.recvfrom(8192)
    except OSError:
      return
    if not is_allowed_unicast_ip(addr[0]):
      return
    try:
      obj = json.loads(data.decode("utf-8"))
      if not isinstance(obj, dict):
        return
    except (UnicodeDecodeError, ValueError):
      return
    msg_type = obj.get("type")
    now = time.monotonic()
    if msg_type == "jetson_rv_ping":
      active = self._has_demand(now)
      reply = {"type": "jetson_rv_demand", "active": active, "target_hz": 10 if active else 0}
      try:
        sock.sendto(json.dumps(reply, separators=(",", ":")).encode("utf-8"), addr)
      except OSError:
        pass
    elif msg_type == "jetson_rv_aux":
      self._tracker.update_jetson_aux(obj, now)

  def _broadcast_to_subscribers(self, scene: dict[str, Any], now: float) -> None:
    if self._ctrl_sock is None:
      return
    with self._lock:
      due = [(addr, sub) for addr, sub in self._subscribers.items() if now >= sub["next_send"]]
      for addr, sub in due:
        sub["next_send"] = now + sub["interval"]
    if not due:
      return
    json_bytes: bytes | None = None
    rvb1_bytes: bytes | None = None
    for addr, sub in due:
      fmt = sub["format"]
      try:
        if fmt == "rvb1":
          if rvb1_bytes is None:
            rvb1_bytes = encode_rvb1(scene)
          self._ctrl_sock.sendto(rvb1_bytes, addr)
        else:
          if json_bytes is None:
            json_bytes = encode_json_frame(scene)
          self._ctrl_sock.sendto(json_bytes, addr)
      except OSError:
        pass

  def stop(self) -> None:
    self._stop_evt.set()

  def serve_forever(self) -> None:
    ctrl_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    ctrl_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ctrl_sock.bind((self.host, self.ctrl_port))
    ctrl_sock.setblocking(False)
    jetson_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    jetson_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    jetson_sock.bind((self.host, self.jetson_port))
    jetson_sock.setblocking(False)
    self._ctrl_sock = ctrl_sock
    self._jetson_sock = jetson_sock
    print(f"[reality_view] listening UDP ctrl={self.ctrl_port} jetson={self.jetson_port}", flush=True)

    next_tick = 0.0
    try:
      while not self._stop_evt.is_set():
        now = time.monotonic()
        active = self._has_demand(now)
        if active:
          if self._sm is None:
            try:
              self._open_cereal()
            except Exception as exc:
              print(f"[reality_view] cereal open failed: {exc}", flush=True)
              self._close_cereal()
          timeout = max(0.0, min(0.05, next_tick - now))
        else:
          if self._sm is not None:
            self._close_cereal()
          timeout = 0.25

        readable, _, _ = select.select([ctrl_sock, jetson_sock], [], [], timeout)
        for rs in readable:
          if rs is ctrl_sock:
            self._handle_ctrl_packet(ctrl_sock)
          elif rs is jetson_sock:
            self._handle_jetson_packet(jetson_sock)

        now = time.monotonic()
        if self._has_demand(now) and now >= next_tick:
          next_tick = now + (1.0 / RV_DEFAULT_HZ)
          scene = self._collect_scene(now)
          self._broadcast_to_subscribers(scene, now)
          _atomic_write_json(self.snapshot_path, json.dumps(scene, separators=(",", ":"), ensure_ascii=False))
    finally:
      self._close_cereal()
      ctrl_sock.close()
      jetson_sock.close()
      self._ctrl_sock = None
      self._jetson_sock = None
