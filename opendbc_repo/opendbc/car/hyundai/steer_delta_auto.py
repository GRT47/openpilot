"""Dynamic straightaway vs turn steering torque-rate (STEER_DELTA_UP/DOWN) splitter."""

from __future__ import annotations

import json
import os
import numpy as np

CONFIG_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "state",
  "steer_delta_config.json",
)
RELOAD_INTERVAL_FRAMES = 100  # 1.0s at 100 Hz

DEFAULT_CONFIG = {
  "enabled": False,
  "straight_delta_up": 3,
  "straight_delta_down": 7,
  "turn_delta_up": 5,
  "turn_delta_down": 7,
  "straight_angle_deg": 15,
  "turn_angle_deg": 30,
  "straight_torque_pct": 35,
  "turn_torque_pct": 70,
}

CONFIG_SPECS = (
  ("straight_delta_up", 1, 10, 1, "", 1.0, "직진 핸들 감는 속도"),
  ("straight_delta_down", 1, 10, 1, "", 1.0, "직진 핸들 푸는 속도"),
  ("turn_delta_up", 1, 10, 1, "", 1.0, "큰 회전 핸들 감는 속도"),
  ("turn_delta_down", 1, 10, 1, "", 1.0, "큰 회전 핸들 푸는 속도"),
  ("straight_angle_deg", 5, 45, 1, "°", 1.0, "직진 판정 최대 각도"),
  ("turn_angle_deg", 10, 80, 1, "°", 1.0, "큰 회전 판정 각도"),
  ("straight_torque_pct", 10, 70, 5, "%", 1.0, "직진 판정 목표 힘"),
  ("turn_torque_pct", 25, 100, 5, "%", 1.0, "큰 회전 판정 목표 힘"),
)

TURN_LIMIT_CONFIG_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "state",
  "turn_limit_config.json",
)
_runtime_cache = {
  "last_check_frame": -RELOAD_INTERVAL_FRAMES,
  "last_mtime_ns": None,
  "active_cfg": None,
}
_turn_limit_cache = {
  "last_check_frame": -RELOAD_INTERVAL_FRAMES,
  "last_mtime_ns": None,
  "active_cfg": None,
}


def _clamp_int(val, lo: int, hi: int, default: int) -> int:
  try:
    if isinstance(val, bool):
      return default
    n = int(round(float(val)))
  except (TypeError, ValueError):
    return default
  return max(lo, min(hi, n))


def normalize_config(raw) -> dict:
  src = raw if isinstance(raw, dict) else {}
  out = dict(DEFAULT_CONFIG)
  out["enabled"] = bool(src.get("enabled", DEFAULT_CONFIG["enabled"]))
  for key, lo, hi, *_ in CONFIG_SPECS:
    if key in src:
      out[key] = _clamp_int(src[key], lo, hi, out[key])

  # Ensure monotonic blending windows so np.interp is always well-ordered
  if out["turn_angle_deg"] < out["straight_angle_deg"] + 5:
    out["turn_angle_deg"] = min(80, out["straight_angle_deg"] + 5)
    if out["turn_angle_deg"] <= out["straight_angle_deg"]:
      out["straight_angle_deg"] = max(5, out["turn_angle_deg"] - 5)

  if out["turn_torque_pct"] < out["straight_torque_pct"] + 5:
    out["turn_torque_pct"] = min(100, out["straight_torque_pct"] + 5)
    if out["turn_torque_pct"] <= out["straight_torque_pct"]:
      out["straight_torque_pct"] = max(10, out["turn_torque_pct"] - 5)

  return out


def _read_config_file() -> dict:
  try:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
      return normalize_config(json.load(f))
  except Exception:
    return dict(DEFAULT_CONFIG)


def _get_runtime_cfg(frame: int) -> dict:
  if (
    _runtime_cache["active_cfg"] is None
    or frame < _runtime_cache["last_check_frame"]
    or frame - _runtime_cache["last_check_frame"] >= RELOAD_INTERVAL_FRAMES
  ):
    _runtime_cache["last_check_frame"] = frame
    try:
      mtime_ns = os.stat(CONFIG_PATH).st_mtime_ns
    except OSError:
      mtime_ns = -1

    if _runtime_cache["active_cfg"] is None or mtime_ns != _runtime_cache["last_mtime_ns"]:
      _runtime_cache["last_mtime_ns"] = mtime_ns
      _runtime_cache["active_cfg"] = _read_config_file() if mtime_ns > 0 else dict(DEFAULT_CONFIG)

  return _runtime_cache["active_cfg"]


def compute_deltas(cfg: dict, base_up: int, base_down: int, steer_angle_deg: float, desired_torque: float) -> tuple[int, int]:
  """Pure calculation helper returning integer (STEER_DELTA_UP, STEER_DELTA_DOWN) in [1, 10]."""
  if not cfg.get("enabled", False):
    return int(base_up), int(base_down)

  ang = abs(float(steer_angle_deg))
  trq = abs(float(desired_torque))

  ang_blend = float(np.interp(
    ang,
    [float(cfg["straight_angle_deg"]), float(cfg["turn_angle_deg"])],
    [0.0, 1.0],
  ))
  trq_blend = float(np.interp(
    trq,
    [float(cfg["straight_torque_pct"]) * 0.01, float(cfg["turn_torque_pct"]) * 0.01],
    [0.0, 1.0],
  ))
  blend = max(ang_blend, trq_blend)

  up = cfg["straight_delta_up"] + (cfg["turn_delta_up"] - cfg["straight_delta_up"]) * blend
  down = cfg["straight_delta_down"] + (cfg["turn_delta_down"] - cfg["straight_delta_down"]) * blend
  return max(1, min(10, int(round(up)))), max(1, min(10, int(round(down))))


def apply_deltas(frame: int, base_up: int, base_down: int, steer_angle_deg: float, desired_torque: float) -> tuple[int, int]:
  """Reload config every 1s (regardless of cruise state) and return blended (up, down)."""
  cfg = _get_runtime_cfg(int(frame))
  return compute_deltas(cfg, base_up, base_down, steer_angle_deg, desired_torque)


def _get_turn_limit_cfg(frame: int) -> dict:
  if (
    _turn_limit_cache["active_cfg"] is None
    or frame < _turn_limit_cache["last_check_frame"]
    or frame - _turn_limit_cache["last_check_frame"] >= RELOAD_INTERVAL_FRAMES
  ):
    _turn_limit_cache["last_check_frame"] = frame
    try:
      mtime_ns = os.stat(TURN_LIMIT_CONFIG_PATH).st_mtime_ns
    except OSError:
      mtime_ns = -1

    if _turn_limit_cache["active_cfg"] is None or mtime_ns != _turn_limit_cache["last_mtime_ns"]:
      _turn_limit_cache["last_mtime_ns"] = mtime_ns
      parsed = {}
      if mtime_ns > 0:
        try:
          with open(TURN_LIMIT_CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
          if isinstance(raw, dict):
            parsed = raw
        except Exception:
          parsed = {}
      start_deg = _clamp_int(parsed.get("factor_start_angle_deg", 45), 20, 120, 45)
      full_deg = _clamp_int(parsed.get("factor_full_angle_deg", 120), 45, 200, 120)
      if full_deg < start_deg + 10:
        full_deg = min(200, start_deg + 10)
        if full_deg < start_deg + 10:
          start_deg = full_deg - 10
      _turn_limit_cache["active_cfg"] = {
        "enabled": bool(parsed.get("enabled", False)),
        "delta_up_boost": _clamp_int(parsed.get("delta_up_boost", 0), 0, 7, 0),
        "delta_down_boost": _clamp_int(parsed.get("delta_down_boost", 0), 0, 5, 0),
        "factor_start_angle_deg": start_deg,
        "factor_full_angle_deg": full_deg,
      }
  return _turn_limit_cache["active_cfg"]


def compute_turn_limit_delta_boost(
  cfg: dict,
  base_up: int,
  base_down: int,
  steer_angle_deg: float,
  lat_active: bool = True,
) -> tuple[int, int]:
  """Add angle-ramped turn_limit STEER_DELTA_UP/DOWN boosts, clamped strictly to [1, 10]."""
  up_i, down_i = int(base_up), int(base_down)
  if not lat_active or not cfg.get("enabled", False):
    return up_i, down_i
  up_boost = int(cfg.get("delta_up_boost", 0))
  down_boost = int(cfg.get("delta_down_boost", 0))
  if up_boost <= 0 and down_boost <= 0:
    return up_i, down_i
  blend = float(np.interp(
    abs(float(steer_angle_deg)),
    [float(cfg["factor_start_angle_deg"]), max(float(cfg["factor_start_angle_deg"]) + 10.0, float(cfg["factor_full_angle_deg"]))],
    [0.0, 1.0],
  ))
  return (
    max(1, min(10, int(round(up_i + up_boost * blend)))),
    max(1, min(10, int(round(down_i + down_boost * blend)))),
  )


def apply_turn_limit_delta_boost(
  frame: int,
  base_up: int,
  base_down: int,
  steer_angle_deg: float,
  lat_active: bool = True,
) -> tuple[int, int]:
  """Reload turn_limit config every 1s and apply delta boost on top of fixed or split deltas."""
  cfg = _get_turn_limit_cfg(int(frame))
  return compute_turn_limit_delta_boost(cfg, base_up, base_down, steer_angle_deg, lat_active=lat_active)
