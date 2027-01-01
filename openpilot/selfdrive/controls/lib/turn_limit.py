"""Experimental turn-limit assist: dynamic latAccelFactor drop + speed cap down to floor."""

from __future__ import annotations

from dataclasses import dataclass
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
  "pre_decel_enabled": True,
  "pre_angle_deg": 50,
  "pre_turn_lat_accel": 13,
  "pre_lead_sec": 18,
  "min_speed_kph": 5,
  "trigger_angle_deg": 65,
  "sat_torque_pct": 85,
  "trigger_hold_ms": 100,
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
  ("pre_angle_deg", 35, 120, 5, "°", 1.0, "선제 감속 시작 예상 조향각"),
  ("pre_turn_lat_accel", 8, 22, 1, "m/s²", 0.1, "코너 목표 횡가속도 (낮을수록 더 감속)"),
  ("pre_lead_sec", 5, 30, 1, "초", 0.1, "코너 진입 전 감속 선행 시간"),
  ("min_speed_kph", 5, 30, 1, "km/h", 1.0, "한계 감지 시 감속 하한 속도"),
  ("trigger_angle_deg", 30, 180, 5, "°", 1.0, "감속 발동 최소 조향각"),
  ("sat_torque_pct", 70, 100, 1, "%", 1.0, "한계 판정 토크 출력 기준"),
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
_MPC_LEAD_S = 1.0
_PRE_CONFIRM_FRAMES = 3
_PRE_CONFIRM_NO_MODEL_S = 0.12


@dataclass(frozen=True)
class PreTurnEstimate:
  cap_v: float
  apex_v: float
  eq_angle_deg: float
  dist_m: float
  dpsi_deg: float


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
  out["pre_decel_enabled"] = bool(src.get("pre_decel_enabled", DEFAULT_CONFIG["pre_decel_enabled"]))
  for key, lo, hi, *_ in CONFIG_SPECS:
    if key in src:
      out[key] = _clamp_int(src[key], lo, hi, out[key])
  if out["factor_full_angle_deg"] < out["factor_start_angle_deg"] + 10:
    out["factor_full_angle_deg"] = min(200, out["factor_start_angle_deg"] + 10)
    if out["factor_full_angle_deg"] < out["factor_start_angle_deg"] + 10:
      out["factor_start_angle_deg"] = out["factor_full_angle_deg"] - 10
  return out


def _extract_model_turn_profile(
  model_msg,
  max_dist: float = 40.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
  if model_msg is None:
    return None
  try:
    px_raw = model_msg.position.x
    py_raw = model_msg.position.y
    oz_raw = model_msg.orientation.z
    orz_raw = model_msg.orientationRate.z
    vx_raw = model_msg.velocity.x
    n = min(25, len(px_raw), len(py_raw), len(oz_raw), len(orz_raw), len(vx_raw))
  except (AttributeError, TypeError, ValueError):
    return None
  if n < 12:
    return None
  try:
    px = np.asarray(px_raw, dtype=float)[:n]
    py = np.asarray(py_raw, dtype=float)[:n]
    oz = np.asarray(oz_raw, dtype=float)[:n]
    orz = np.asarray(orz_raw, dtype=float)[:n]
    vx = np.asarray(vx_raw, dtype=float)[:n]
  except (TypeError, ValueError):
    return None
  if not (np.all(np.isfinite(px)) and np.all(np.isfinite(py)) and np.all(np.isfinite(oz))):
    return None
  ds = np.hypot(np.diff(px), np.diff(py))
  s = np.concatenate(([0.0], np.cumsum(ds)))
  if s[-1] < 6.0:
    return None

  curv = np.zeros(n, dtype=float)
  valid = np.zeros(n, dtype=bool)
  for i in range(1, n - 1):
    if s[i] > max_dist:
      break
    j0 = i - 1
    j1 = i + 1
    while j1 < n - 1 and (s[j1] - s[j0]) < 1.2 and s[j1] < max_dist:
      j1 += 1
    span = s[j1] - s[j0]
    k_g = 0.0
    has_g = False
    if s[i] >= 2.0 and span >= 1.2:
      dx1, dy1 = px[i] - px[j0], py[i] - py[j0]
      dx2, dy2 = px[j1] - px[i], py[j1] - py[i]
      a = math.hypot(dx1, dy1)
      b = math.hypot(dx2, dy2)
      c = math.hypot(px[j1] - px[j0], py[j1] - py[j0])
      if a >= 0.35 and b >= 0.35 and c >= 0.9:
        cross = dx1 * dy2 - dy1 * dx2
        k_g = 2.0 * cross / (a * b * c)
        has_g = True
    has_r = bool(np.isfinite(orz[i]) and np.isfinite(vx[i]) and vx[i] >= 1.8)
    k_r = float(orz[i] / vx[i]) if has_r else 0.0
    if has_g and has_r:
      if k_g * k_r <= 0.0:
        curv[i] = 0.0
      else:
        mag = 0.5 * (abs(k_g) + abs(k_r)) if abs(k_g) <= abs(k_r) * 2.2 else abs(k_r) * 1.6
        curv[i] = math.copysign(mag, k_g)
      valid[i] = True
    elif has_g:
      curv[i] = k_g
      valid[i] = True
    elif has_r:
      curv[i] = k_r
      valid[i] = True

  med_curv = np.zeros(n, dtype=float)
  for i in range(1, n - 2):
    if valid[i - 1] and valid[i] and valid[i + 1]:
      w3 = sorted((curv[i - 1], curv[i], curv[i + 1]))
      med_curv[i] = w3[1]

  return s, med_curv, oz


def estimate_pre_turn_speed_cap(
  profile: tuple[np.ndarray, np.ndarray, np.ndarray] | None,
  *,
  v_ego: float,
  a_ego: float,
  angle_deg: float,
  desired_curvature: float,
  blinker_on: bool,
  wheelbase: float,
  steer_ratio: float,
  pre_angle_deg: float,
  a_lat_mps2: float,
  max_decel_mps2: float,
  pre_lead_s: float,
  min_v_mps: float,
) -> PreTurnEstimate | None:
  wb = float(wheelbase) if math.isfinite(float(wheelbase)) and 1.5 <= float(wheelbase) <= 4.5 else 2.70
  sr = float(steer_ratio) if math.isfinite(float(steer_ratio)) and 6.0 <= float(steer_ratio) <= 28.0 else 15.0
  rad2deg = wb * sr * (180.0 / math.pi)
  k_thresh = float(pre_angle_deg) / max(1.0, rad2deg)
  a_lat = max(0.5, float(a_lat_mps2))
  yaw_max_rad = math.radians(11.5 * a_lat)
  pre_decel = max(0.4, float(max_decel_mps2) * 0.80)
  v_now_ego = max(0.0, float(v_ego)) if math.isfinite(float(v_ego)) else 0.0
  a_now_ego = float(a_ego) if math.isfinite(float(a_ego)) else 0.0
  ang_abs = abs(float(angle_deg)) if math.isfinite(float(angle_deg)) else 0.0
  dc_abs = abs(float(desired_curvature)) if math.isfinite(float(desired_curvature)) else 0.0
  dc_eq = dc_abs * rad2deg
  horizon_m = min(40.0, max(15.0, v_now_ego * 3.8))

  best_cap = math.inf
  best_apex = math.inf
  best_eq = 0.0
  best_dist = 0.0
  dpsi_deg = 0.0

  if profile is not None:
    s, med_curv, oz = profile
    in_h = s <= horizon_m
    if np.any(in_h):
      dpsi_deg = math.degrees(float(np.max(np.abs(oz[in_h] - oz[0]))))
    heading_ok = (
      (dpsi_deg >= (11.0 if blinker_on else 16.0))
      or (ang_abs >= float(pre_angle_deg) * 0.85)
      or (dc_eq >= float(pre_angle_deg))
    )
    if heading_ok:
      preview_floor_v = max(float(min_v_mps), (10.0 / 3.6) if v_now_ego < 1.5 else float(min_v_mps))
      resp_dist = v_now_ego * (float(pre_lead_s) + max(0.0, a_now_ego) * 0.4)
      for i in range(1, len(s)):
        if s[i] > horizon_m:
          break
        k = abs(float(med_curv[i]))
        if k < k_thresh:
          continue
        v_apex = max(preview_floor_v, min(math.sqrt(a_lat / k), yaw_max_rad / k))
        d_eff = max(0.0, float(s[i]) - resp_dist)
        v_app = math.sqrt(v_apex * v_apex + 2.0 * pre_decel * d_eff)
        if v_app < best_cap:
          best_cap = v_app
          best_apex = v_apex
          best_eq = k * rad2deg
          best_dist = float(s[i])

  cur_k = max(
    dc_abs if (ang_abs >= float(pre_angle_deg) * 0.65 or dpsi_deg >= 13.0) else 0.0,
    (ang_abs / max(1.0, rad2deg)) if ang_abs >= float(pre_angle_deg) else 0.0,
  )
  if cur_k >= k_thresh:
    v_now = max(float(min_v_mps), min(math.sqrt(a_lat / cur_k), yaw_max_rad / cur_k))
    if v_now < best_cap:
      best_cap = v_now
      best_apex = min(best_apex, v_now)
      best_eq = max(best_eq, cur_k * rad2deg)
      best_dist = 0.0

  if not math.isfinite(best_cap):
    return None
  return PreTurnEstimate(
    cap_v=best_cap,
    apex_v=best_apex if math.isfinite(best_apex) else best_cap,
    eq_angle_deg=best_eq,
    dist_m=best_dist,
    dpsi_deg=dpsi_deg,
  )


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
  """Caps v_cruise smoothly ahead of sharp turns (2A) and during torque saturation (2B)."""

  def __init__(self) -> None:
    self._init_config()
    self._cap_v: float | None = None
    self._trigger_s = 0.0
    self._clear_s = 0.0
    self._pre_confirm_frames = 0
    self._last_confirm_mono_ns: int | None = None
    self._pre_confirm_s = 0.0
    self._cached_model_mono_ns: int | None = None
    self._cached_profile: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
    self.active = False
    self.reason = ""
    self.last_pre_estimate: PreTurnEstimate | None = None

  def reset(self) -> None:
    self._cap_v = None
    self._trigger_s = 0.0
    self._clear_s = 0.0
    self._pre_confirm_frames = 0
    self._last_confirm_mono_ns = None
    self._pre_confirm_s = 0.0
    self.active = False
    self.reason = ""
    self.last_pre_estimate = None

  def _get_model_profile(
    self,
    model_msg,
    model_mono_time: int | None,
  ) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    if model_msg is None:
      self._cached_model_mono_ns = None
      self._cached_profile = None
      return None
    if model_mono_time is not None and model_mono_time > 0:
      if self._cached_model_mono_ns == model_mono_time:
        return self._cached_profile
      profile = _extract_model_turn_profile(model_msg)
      self._cached_model_mono_ns = model_mono_time
      self._cached_profile = profile
      return profile
    return _extract_model_turn_profile(model_msg)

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
    *,
    a_ego: float = 0.0,
    desired_curvature: float = 0.0,
    model_msg=None,
    blinker_on: bool = False,
    wheelbase: float = 2.70,
    steer_ratio: float = 15.0,
    model_mono_time: int | None = None,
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
    max_decel = float(self._cfg["max_decel_mps2"]) * 0.1
    release_s = float(self._cfg["release_hold_ms"]) * 0.001

    # Stage 2A: Vision + desired curvature human-like pre-turn deceleration
    pre_floor_v: float | None = None
    est: PreTurnEstimate | None = None
    if self._cfg["pre_decel_enabled"]:
      profile = self._get_model_profile(model_msg, model_mono_time)
      est = estimate_pre_turn_speed_cap(
        profile,
        v_ego=v_ego,
        a_ego=a_ego,
        angle_deg=angle_deg,
        desired_curvature=desired_curvature,
        blinker_on=blinker_on,
        wheelbase=wheelbase,
        steer_ratio=steer_ratio,
        pre_angle_deg=float(self._cfg["pre_angle_deg"]),
        a_lat_mps2=float(self._cfg["pre_turn_lat_accel"]) * 0.1,
        max_decel_mps2=max_decel,
        pre_lead_s=float(self._cfg["pre_lead_sec"]) * 0.1,
        min_v_mps=min_v,
      )
      self.last_pre_estimate = est
      pre_wants = (
        est is not None
        and est.cap_v < vc - 0.15
        and (
          self.active
          or est.cap_v < max(float(v_ego) - 0.10, min(vc - 0.8, float(v_ego) + 0.6))
        )
      )
      if pre_wants:
        if model_msg is None:
          self._pre_confirm_s += dt_s
          pre_confirmed = self._pre_confirm_s >= _PRE_CONFIRM_NO_MODEL_S
        else:
          if model_mono_time is None or model_mono_time != self._last_confirm_mono_ns:
            self._pre_confirm_frames += 1
            self._last_confirm_mono_ns = model_mono_time
          pre_confirmed = self._pre_confirm_frames >= _PRE_CONFIRM_FRAMES
        if self.active or pre_confirmed:
          pre_floor_v = max(min_v, est.cap_v)
      else:
        self._pre_confirm_frames = 0
        self._last_confirm_mono_ns = None
        self._pre_confirm_s = 0.0
    else:
      self.last_pre_estimate = None
      self._pre_confirm_frames = 0
      self._last_confirm_mono_ns = None
      self._pre_confirm_s = 0.0

    # Stage 2B: Reactive torque-saturation limit deceleration
    ang_ok = math.isfinite(float(angle_deg)) and abs(float(angle_deg)) >= float(self._cfg["trigger_angle_deg"])
    out_abs = abs(float(torque_output)) if math.isfinite(float(torque_output)) else 0.0
    sat_ok = bool(torque_saturated) or out_abs >= float(self._cfg["sat_torque_pct"]) * 0.01
    sat_floor_v: float | None = None
    if ang_ok and sat_ok:
      self._trigger_s += dt_s
      hold_s = float(self._cfg["trigger_hold_ms"]) * 0.001
      if self._trigger_s >= hold_s:
        sat_floor_v = min_v
    else:
      self._trigger_s = 0.0

    # Combine 2A & 2B targets
    desired_floor: float | None
    active_reason = ""
    if pre_floor_v is not None and sat_floor_v is not None:
      desired_floor = min(pre_floor_v, sat_floor_v)
      active_reason = "sat"
    elif sat_floor_v is not None:
      desired_floor = sat_floor_v
      active_reason = "sat"
    elif pre_floor_v is not None:
      desired_floor = pre_floor_v
      active_reason = "pre"
    else:
      desired_floor = None

    event_tag: str | None = None
    if desired_floor is not None:
      if self._cap_v is None:
        self._cap_v = min(vc, max(desired_floor, float(v_ego) - max_decel * _MPC_LEAD_S, min_v))
        self.active = True
        self.reason = active_reason
        self._clear_s = 0.0
        event_tag = "enter"
      elif desired_floor < self._cap_v - 1e-3:
        self._clear_s = 0.0
        upper_track = min(self._cap_v, vc) - max_decel * dt_s
        lead_bound = max(desired_floor, float(v_ego) - max_decel * _MPC_LEAD_S)
        self._cap_v = max(desired_floor, min(upper_track, lead_bound))
        if active_reason == "sat":
          self.reason = "sat"
      elif desired_floor <= self._cap_v + 0.05:
        self._clear_s = 0.0
        if active_reason == "sat":
          self.reason = "sat"
      else:
        self._clear_s += dt_s
        if self._clear_s >= release_s:
          self._cap_v = min(vc, desired_floor, self._cap_v + _RECOVER_ACCEL_MPS2 * dt_s)
          if self._cap_v >= vc - 0.01:
            self.reset()
            return vc, "exit"
    elif self._cap_v is not None:
      self._clear_s += dt_s
      if self._clear_s >= release_s:
        self._cap_v = min(vc, self._cap_v + _RECOVER_ACCEL_MPS2 * dt_s)
        if self._cap_v >= vc - 0.01:
          self.reset()
          event_tag = "exit"
          return vc, event_tag

    if self._cap_v is None:
      return vc, event_tag
    return min(vc, self._cap_v), event_tag
