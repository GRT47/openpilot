"""Experimental turn-limit assist: dynamic latAccelFactor drop + speed cap down to floor."""

from __future__ import annotations

import json
import math
import os
import time
import numpy as np

CONFIG_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "state",
  "turn_limit_config.json",
)
RELOAD_INTERVAL_S = 1.0

DEFAULT_CONFIG = {
  "enabled": False,
  "factor_drop_pct": 20,
  "kf_boost_pct": 15,
  "friction_boost_pct": 20,
  "delta_up_boost": 2,
  "delta_down_boost": 0,
  "factor_start_angle_deg": 45,
  "factor_full_angle_deg": 120,
  "speed_drop_enabled": True,
  "min_speed_kph": 5,
  "trigger_angle_deg": 80,
  "sat_torque_pct": 92,
  "trigger_hold_ms": 150,
  "max_decel_mps2": 12,
  "release_hold_ms": 600,
}

CONFIG_SPECS = (
  ("factor_drop_pct", 0, 35, 1, "%", 1.0, "큰 회전 시 AccelFactor 최대 하향 폭 (0=끔)"),
  ("kf_boost_pct", 0, 50, 5, "%", 1.0, "큰 회전 시 Kf 선제 토크 최대 상향 폭 (0=끔)"),
  ("friction_boost_pct", 0, 100, 5, "%", 1.0, "큰 회전 시 Friction 마찰 보상 최대 상향 폭 (0=끔)"),
  ("delta_up_boost", 0, 7, 1, "", 1.0, "큰 회전 시 STEER_DELTA_UP 추가 부스트 (0=끔)"),
  ("delta_down_boost", 0, 5, 1, "", 1.0, "큰 회전 시 STEER_DELTA_DOWN 추가 부스트 (0=끔)"),
  ("factor_start_angle_deg", 20, 120, 5, "°", 1.0, "가변 토크/델타 조절 시작 조향각"),
  ("factor_full_angle_deg", 45, 200, 5, "°", 1.0, "가변 토크/델타 최대 도달 조향각"),
  ("min_speed_kph", 5, 30, 1, "km/h", 1.0, "한계 감지 시 감속 하한 속도"),
  ("trigger_angle_deg", 30, 180, 5, "°", 1.0, "감속 발동 최소 조향각"),
  ("sat_torque_pct", 75, 100, 1, "%", 1.0, "한계 판정 토크 출력 기준"),
  ("trigger_hold_ms", 0, 800, 50, "ms", 1.0, "한계 지속 판정 시간"),
  ("max_decel_mps2", 5, 25, 1, "m/s²", 0.1, "감속 강도 상한"),
  ("release_hold_ms", 0, 2000, 100, "ms", 1.0, "한계 해제 후 속도 유지 시간"),
)

_MIN_LAT_ACCEL_FACTOR = 1.0
_MAX_KF = 1.50
_MAX_FRICTION = 0.30
_FACTOR_DROP_TAU_S = 0.15
_FACTOR_RETURN_TAU_S = 0.40
_RECOVER_ACCEL_MPS2 = 1.0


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


def normalize_config(raw) -> dict:
  src = raw if isinstance(raw, dict) else {}
  out = dict(DEFAULT_CONFIG)
  out["enabled"] = bool(src.get("enabled", DEFAULT_CONFIG["enabled"]))
  out["speed_drop_enabled"] = bool(src.get("speed_drop_enabled", DEFAULT_CONFIG["speed_drop_enabled"]))
  for key, lo, hi, *_ in CONFIG_SPECS:
    if key in src:
      out[key] = _clamp_int(src[key], lo, hi, out[key])
  if out["factor_full_angle_deg"] < out["factor_start_angle_deg"] + 10:
    out["factor_full_angle_deg"] = min(200, out["factor_start_angle_deg"] + 10)
    if out["factor_full_angle_deg"] < out["factor_start_angle_deg"] + 10:
      out["factor_start_angle_deg"] = out["factor_full_angle_deg"] - 10
  return out


def _read_config_file(path: str) -> dict:
  try:
    with open(path, "r", encoding="utf-8") as f:
      return normalize_config(json.load(f))
  except Exception:
    return dict(DEFAULT_CONFIG)


class _LiveConfigMixin:
  def _init_config(self) -> None:
    self._last_check_t = -RELOAD_INTERVAL_S
    self._last_mtime_ns: int | None = None
    self._cfg = dict(DEFAULT_CONFIG)

  def _maybe_reload(self, now: float) -> None:
    if (now - self._last_check_t) < RELOAD_INTERVAL_S and self._last_mtime_ns is not None:
      return
    self._last_check_t = now
    try:
      mtime_ns = os.stat(CONFIG_PATH).st_mtime_ns
    except OSError:
      mtime_ns = -1
    if mtime_ns != self._last_mtime_ns:
      self._last_mtime_ns = mtime_ns
      self._cfg = _read_config_file(CONFIG_PATH) if mtime_ns > 0 else dict(DEFAULT_CONFIG)


class TurnAccelFactorAdjuster(_LiveConfigMixin):
  """Smoothly adjusts latAccelFactor, Kf, and friction in-memory during large steering angles."""

  def __init__(self) -> None:
    self._init_config()
    self._ramp = 0.0

  def reset(self) -> None:
    self._ramp = 0.0

  def _step_ramp(self, angle_deg: float, active: bool, dt: float, now: float | None) -> float:
    self._maybe_reload(time.monotonic() if now is None else float(now))
    if not self._cfg["enabled"]:
      self._ramp = 0.0
      return 0.0

    has_any = (
      float(self._cfg["factor_drop_pct"]) > 0.0
      or float(self._cfg["kf_boost_pct"]) > 0.0
      or float(self._cfg["friction_boost_pct"]) > 0.0
    )
    if not has_any:
      self._ramp = 0.0
      return 0.0

    if not active or not math.isfinite(float(angle_deg)):
      target = 0.0
    else:
      ang_abs = abs(float(angle_deg))
      start_deg = float(self._cfg["factor_start_angle_deg"])
      full_deg = max(start_deg + 10.0, float(self._cfg["factor_full_angle_deg"]))
      target = float(np.interp(ang_abs, [start_deg, full_deg], [0.0, 1.0]))

    tau = _FACTOR_DROP_TAU_S if target > self._ramp else _FACTOR_RETURN_TAU_S
    alpha = 1.0 - math.exp(-max(0.001, float(dt)) / tau)
    self._ramp += alpha * (target - self._ramp)
    if self._ramp < 1e-4 and target == 0.0:
      self._ramp = 0.0
    return self._ramp

  def update(
    self,
    base_factor: float,
    angle_deg: float,
    active: bool,
    dt: float = 0.01,
    now: float | None = None,
  ) -> float:
    ramp = self._step_ramp(angle_deg, active, dt, now)
    base = float(base_factor)
    if not math.isfinite(base) or base <= 0.0 or ramp <= 0.0:
      return base_factor
    drop = ramp * (float(self._cfg["factor_drop_pct"]) * 0.01)
    if drop <= 0.0:
      return base
    return max(min(base, _MIN_LAT_ACCEL_FACTOR), base * (1.0 - drop))

  def update_torque_params(
    self,
    base_factor: float,
    base_kf: float,
    base_friction: float,
    angle_deg: float,
    active: bool,
    dt: float = 0.01,
    now: float | None = None,
  ) -> tuple[float, float, float]:
    ramp = self._step_ramp(angle_deg, active, dt, now)
    bf, bk, bfr = float(base_factor), float(base_kf), float(base_friction)
    if ramp <= 0.0:
      return bf, bk, bfr

    if math.isfinite(bf) and bf > 0.0 and float(self._cfg["factor_drop_pct"]) > 0.0:
      adj_factor = max(min(bf, _MIN_LAT_ACCEL_FACTOR), bf * (1.0 - ramp * float(self._cfg["factor_drop_pct"]) * 0.01))
    else:
      adj_factor = bf

    if math.isfinite(bk) and bk > 0.0 and float(self._cfg["kf_boost_pct"]) > 0.0:
      adj_kf = min(max(bk, _MAX_KF), bk * (1.0 + ramp * float(self._cfg["kf_boost_pct"]) * 0.01))
    else:
      adj_kf = bk

    if math.isfinite(bfr) and bfr > 0.0 and float(self._cfg["friction_boost_pct"]) > 0.0:
      adj_friction = min(max(bfr, _MAX_FRICTION), bfr * (1.0 + ramp * float(self._cfg["friction_boost_pct"]) * 0.01))
    else:
      adj_friction = bfr

    return adj_factor, adj_kf, adj_friction


class TurnLimitSpeedLimiter(_LiveConfigMixin):
  """Caps v_cruise smoothly down to min_speed_kph while steering torque is saturated at large angles."""

  def __init__(self) -> None:
    self._init_config()
    self._cap_v: float | None = None
    self._trigger_s = 0.0
    self._clear_s = 0.0
    self.active = False

  def reset(self) -> None:
    self._cap_v = None
    self._trigger_s = 0.0
    self._clear_s = 0.0
    self.active = False

  def update(
    self,
    v_cruise: float,
    v_ego: float,
    angle_deg: float,
    torque_saturated: bool,
    torque_output: float,
    lat_active: bool,
    reset_state: bool = False,
    gas_pressed: bool = False,
    brake_pressed: bool = False,
    steering_pressed: bool = False,
    dt: float = 0.05,
    now: float | None = None,
  ) -> tuple[float, str | None]:
    """Return (capped_v_cruise, event_tag) where event_tag is 'enter' | 'exit' | None."""
    self._maybe_reload(time.monotonic() if now is None else float(now))
    vc = float(v_cruise)
    if (
      not self._cfg["enabled"]
      or not self._cfg["speed_drop_enabled"]
      or not lat_active
      or reset_state
      or gas_pressed
      or brake_pressed
      or steering_pressed
      or not math.isfinite(vc)
    ):
      was_active = self.active
      self.reset()
      return vc, ("exit" if was_active else None)

    min_v = float(self._cfg["min_speed_kph"]) / 3.6
    if vc <= min_v:
      was_active = self.active
      self.reset()
      return vc, ("exit" if was_active else None)

    dt_s = max(0.001, float(dt))
    ang_ok = math.isfinite(float(angle_deg)) and abs(float(angle_deg)) >= float(self._cfg["trigger_angle_deg"])
    out_abs = abs(float(torque_output)) if math.isfinite(float(torque_output)) else 0.0
    sat_ok = bool(torque_saturated) or out_abs >= float(self._cfg["sat_torque_pct"]) * 0.01
    limited = ang_ok and sat_ok

    event_tag: str | None = None
    if limited:
      self._clear_s = 0.0
      self._trigger_s += dt_s
      hold_s = float(self._cfg["trigger_hold_ms"]) * 0.001
      if self._trigger_s >= hold_s:
        if self._cap_v is None:
          self._cap_v = min(vc, max(float(v_ego), min_v))
          self.active = True
          event_tag = "enter"
        max_decel = float(self._cfg["max_decel_mps2"]) * 0.1
        self._cap_v = max(min_v, min(self._cap_v, vc) - max_decel * dt_s)
    else:
      self._trigger_s = 0.0
      if self._cap_v is not None:
        self._clear_s += dt_s
        release_s = float(self._cfg["release_hold_ms"]) * 0.001
        if self._clear_s >= release_s:
          self._cap_v = min(vc, self._cap_v + _RECOVER_ACCEL_MPS2 * dt_s)
          if self._cap_v >= vc - 0.01:
            self.reset()
            event_tag = "exit"
            return vc, event_tag

    if self._cap_v is None:
      return vc, event_tag
    return min(vc, self._cap_v), event_tag
