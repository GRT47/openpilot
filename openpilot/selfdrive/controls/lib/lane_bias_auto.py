"""Per-model slow-learning straightaway lane-center DC offset bias correction."""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import time
import numpy as np

from openpilot.cereal import log
from openpilot.common.realtime import DT_CTRL, DT_MDL

CONFIG_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "state",
  "lane_bias_config.json",
)
STATE_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "state",
  "lane_bias_state.json",
)
MODELS_DIR = os.environ.get(
  "CARROT_BIG_MODEL_DIR",
  "/data/media/0/carrot/models" if os.path.exists("/TICI") else os.path.expanduser("~/.comma/models"),
)
JETLINK_MODEL_STATUS_PATH = os.environ.get(
  "CARROT_JETLINK_MODEL_STATUS_PATH",
  "/dev/shm/carrot-jetlink-model.json",
)
_JETLINK_STATUS_TTL_S = 3.0
_JETLINK_HASH_SUFFIX_RE = re.compile(r"\s*\([0-9a-fA-F]{6,}\)\s*$")
_SLUG_RE = re.compile(r"[^a-z0-9]+")

DEFAULT_CONFIG = {
  "enabled": False,
  "max_bias_cm": 20,
  "tau_sec": 45,
  "min_speed_kph": 35,
  "min_lane_prob": 70,
  "lookahead_sec": 8,
  "single_lane_enabled": False,
  "single_lane_dist_cm": 160,
  "single_lane_max_cm": 20,
  "model_overrides": {},
}

CONFIG_SPECS = (
  ("max_bias_cm", 5, 30, 1, "cm", 1.0, "최대 보정 범위"),
  ("tau_sec", 15, 120, 5, "초", 1.0, "보정 학습 속도"),
  ("min_speed_kph", 20, 70, 5, "km/h", 1.0, "보정 시작 최소 속도"),
  ("min_lane_prob", 50, 90, 5, "%", 1.0, "차선 인식 신뢰도 기준"),
  ("lookahead_sec", 5, 15, 1, "초", 0.1, "미리 보는 앞 시간"),
  ("single_lane_dist_cm", 140, 200, 5, "cm", 1.0, "한쪽 차선 유지 거리 (차량 중심 기준)"),
  ("single_lane_max_cm", 5, 30, 1, "cm", 1.0, "한쪽 차선 최대 보정 폭"),
)

_LANE_LOW_PROB = 0.45
_SINGLE_LANE_MIN_PROB = 0.60
_SINGLE_LANE_MIN_Y_M = 0.90
_SINGLE_LANE_MAX_Y_M = 2.60
_SINGLE_LANE_MAX_ERR_M = 0.35
_CONFIG_RELOAD_S = 1.0

_RELOAD_FRAMES = max(1, int(round(1.0 / DT_MDL)))
_SAVE_INTERVAL_SEC = 30.0
_SAVE_MIN_DELTA_M = 0.005
_LB_TEXT_RE = re.compile(r"lb=([+-]?\d+(?:\.\d+)?)cm")

# Actuation & obstacle-avoidance safety guard constants.
# Coordinate conventions verified from device logs:
#   modelV2 (position.y, laneLines.y, roadEdges.y, action.desiredCurvature): + = RIGHT, - = LEFT
#   radarState (lead*.yRel): + = LEFT, - = RIGHT  -> negate to convert to modelV2 right-positive
_TRIM_COOLDOWN_S = 2.0
_TRIM_DECAY_BLOCKED_TAU_S = 0.08
_TRIM_DECAY_IDLE_TAU_S = 0.25
_TRIM_RAMP_IN_TAU_S = 1.5
_TRIM_MAX_CURV = 0.0010        # rad/m
_TRIM_MAX_LAT_ACCEL = 0.25     # m/s^2 (~0.025g)
_RAPID_SWERVE_DK = 0.00045     # per-frame desiredCurvature jump (~0.009 rad/m/s at 20Hz)
_EVADE_DIVERGE_M = 0.25        # model actively steering sideways vs lane center (dev_t - dev_0)
_EVADE_CONFLICT_DIVERGE_M = 0.15  # model pulling away from lane center opposite to bias
_EVADE_ABS_DEV_M = 0.45        # hard cap: model >45cm off lane center ahead
_EDGE_MIN_DIST_M = 1.85        # curb / barrier / guardrail clearance
_OFFSET_LEAD_MAX_DREL_M = 35.0
_OFFSET_LEAD_CLOSE_DREL_M = 18.0
_OFFSET_LEAD_MIN_Y_M = 0.55
_OFFSET_LEAD_MAX_Y_M = 2.60
_SIDE_LEAD_MAX_DREL_M = 22.0
_SIDE_LEAD_MAX_Y_M = 2.80
_CUTIN_RISK_MAX_DREL_M = 35.0


def extract_lane_bias_m(lat_debug_text: str) -> float:
  """Parse lb=+X.Xcm emitted by LateralPlanner into meters, clamped to +-0.30m."""
  if not lat_debug_text:
    return 0.0
  m = _LB_TEXT_RE.search(lat_debug_text)
  if m is None:
    return 0.0
  try:
    return float(np.clip(float(m.group(1)) * 0.01, -0.30, 0.30))
  except ValueError:
    return 0.0


def _lead_active(lead, max_drel: float) -> tuple[bool, float, float]:
  """Return (active, dRel, y_right) where y_right > 0 means RIGHT (modelV2 convention)."""
  if lead is None or not bool(getattr(lead, "status", False)):
    return False, 0.0, 0.0
  d_rel = float(getattr(lead, "dRel", 0.0))
  if not math.isfinite(d_rel) or d_rel <= 0.0 or d_rel >= max_drel:
    return False, 0.0, 0.0
  y_rel = float(getattr(lead, "yRel", 0.0))
  if not math.isfinite(y_rel):
    return False, 0.0, 0.0
  return True, d_rel, -y_rel


def _resolve_obstacle_guard(
  model_v2,
  radar_state,
  car_state,
  bias_m: float,
  curvature: float,
  desired_curv: float,
  prev_desired_curv: float = 0.0,
  lat_active: bool = True,
  atc_active: bool = False,
  check_prev_curv: bool = True,
  single_lane_enabled: bool = False,
  single_lane_dist_cm: int = 160,
  single_lane_max_cm: int = 20,
) -> tuple[bool, str, float, float]:
  """Return (blocked, reason, speed_curve_scale, eff_bias_m) for laneless lane-bias safety."""
  if not lat_active:
    return True, "lat_inactive", 0.0, 0.0
  if bool(atc_active):
    return True, "atc_active", 0.0, 0.0
  if car_state is not None:
    if bool(getattr(car_state, "steeringPressed", False)):
      return True, "steering_pressed", 0.0, 0.0
    if bool(getattr(car_state, "leftBlinker", False)) or bool(getattr(car_state, "rightBlinker", False)):
      return True, "blinker", 0.0, 0.0
    v_ego = float(getattr(car_state, "vEgo", 0.0))
  else:
    v_ego = 0.0

  if model_v2 is not None:
    meta = getattr(model_v2, "meta", None)
    if meta is not None:
      if getattr(meta, "desire", log.Desire.none) != log.Desire.none:
        return True, "desire", 0.0, 0.0
      if getattr(meta, "laneChangeState", log.LaneChangeState.off) != log.LaneChangeState.off:
        return True, "lane_change", 0.0, 0.0

  if check_prev_curv and abs(float(desired_curv) - float(prev_desired_curv)) > _RAPID_SWERVE_DK:
    return True, "rapid_swerve", 0.0, 0.0

  eff_bias_m = float(bias_m)
  mode_reason = "ok"

  if model_v2 is None:
    return True, "lane_unreliable", 0.0, 0.0

  lane_lines = getattr(model_v2, "laneLines", ())
  lane_probs = getattr(model_v2, "laneLineProbs", ())
  pos = getattr(model_v2, "position", None)
  if len(lane_lines) < 4 or len(lane_probs) < 4 or pos is None:
    return True, "lane_unreliable", 0.0, 0.0

  l_prob = float(lane_probs[1])
  r_prob = float(lane_probs[2])
  ll_t = np.asarray(lane_lines[1].t, dtype=float)
  rl_t = np.asarray(lane_lines[2].t, dtype=float)
  ll_y = np.asarray(lane_lines[1].y, dtype=float)
  rl_y = np.asarray(lane_lines[2].y, dtype=float)
  pt = np.asarray(pos.t, dtype=float)
  py = np.asarray(pos.y, dtype=float)

  both_ok = l_prob >= _LANE_LOW_PROB and r_prob >= _LANE_LOW_PROB and len(ll_y) >= 3 and len(rl_y) >= 3
  left_only = (
    single_lane_enabled
    and l_prob >= _SINGLE_LANE_MIN_PROB
    and r_prob < _LANE_LOW_PROB
    and len(ll_y) >= 3
    and len(ll_t) == len(ll_y)
  )
  right_only = (
    single_lane_enabled
    and r_prob >= _SINGLE_LANE_MIN_PROB
    and l_prob < _LANE_LOW_PROB
    and len(rl_y) >= 3
    and len(rl_t) == len(rl_y)
  )

  if both_ok:
    width0 = float(rl_y[0] - ll_y[0])
    if width0 < 2.8 or width0 > 4.2:
      return True, "lane_width", 0.0, 0.0
    if len(pt) >= 3 and len(py) == len(pt) and len(ll_t) == len(ll_y):
      valid = np.isfinite(ll_t)
      ll_tv = ll_t[valid]
      if len(ll_tv) >= 3 and np.all(np.diff(ll_tv) >= 0) and np.all(np.isfinite(pt)):
        lc_y = 0.5 * (ll_y[valid] + rl_y[valid])
        dev0 = float(py[0] - np.interp(pt[0], ll_tv, lc_y)) if (ll_tv[0] <= pt[0] <= ll_tv[-1]) else (0.0 - 0.5 * float(ll_y[0] + rl_y[0]))
        for look_t in (0.8, 1.5):
          if ll_tv[0] <= look_t <= ll_tv[-1] and pt[0] <= look_t <= pt[-1]:
            center_y = float(np.interp(look_t, ll_tv, lc_y))
            model_y = float(np.interp(look_t, pt, py))
            dev_t = model_y - center_y
            diverge = dev_t - dev0
            if abs(dev_t) > _EVADE_ABS_DEV_M or abs(diverge) > _EVADE_DIVERGE_M:
              return True, "model_evade", 0.0, 0.0
            if eff_bias_m != 0.0 and (diverge * eff_bias_m) < 0.0 and abs(diverge) > _EVADE_CONFLICT_DIVERGE_M:
              return True, "model_conflict", 0.0, 0.0
  elif left_only or right_only:
    vis_t = ll_t if left_only else rl_t
    vis_y = ll_y if left_only else rl_y
    y0 = float(vis_y[0])
    if left_only and not (-_SINGLE_LANE_MAX_Y_M <= y0 <= -_SINGLE_LANE_MIN_Y_M):
      return True, "lane_unreliable", 0.0, 0.0
    if right_only and not (_SINGLE_LANE_MIN_Y_M <= y0 <= _SINGLE_LANE_MAX_Y_M):
      return True, "lane_unreliable", 0.0, 0.0
    dist_m = float(single_lane_dist_cm) * 0.01
    max_m = float(single_lane_max_cm) * 0.01
    py0 = float(py[0]) if len(py) > 0 else 0.0
    target0 = (y0 + dist_m) if left_only else (y0 - dist_m)
    err0 = target0 - py0
    if not math.isfinite(err0) or abs(err0) > _SINGLE_LANE_MAX_ERR_M:
      return True, "single_lane_far", 0.0, 0.0
    eff_bias_m = float(np.clip(err0, -max_m, max_m))
    mode_reason = "single_left" if left_only else "single_right"

    if len(pt) >= 3 and len(py) == len(pt):
      valid = np.isfinite(vis_t)
      vt = vis_t[valid]
      vy = vis_y[valid]
      if len(vt) >= 3 and np.all(np.diff(vt) >= 0) and np.all(np.isfinite(pt)):
        rel0 = float(py[0] - np.interp(pt[0], vt, vy)) if (vt[0] <= pt[0] <= vt[-1]) else (py0 - y0)
        for look_t in (0.8, 1.5):
          if vt[0] <= look_t <= vt[-1] and pt[0] <= look_t <= pt[-1]:
            rel_t = float(np.interp(look_t, pt, py) - np.interp(look_t, vt, vy))
            diverge = rel_t - rel0
            if abs(diverge) > _EVADE_DIVERGE_M:
              return True, "single_model_evade", 0.0, 0.0
            if eff_bias_m != 0.0 and (diverge * eff_bias_m) < 0.0 and abs(diverge) > _EVADE_CONFLICT_DIVERGE_M:
              return True, "single_model_conflict", 0.0, 0.0
  else:
    # Fail-closed when both lanes are uncertain or single-lane mode is disabled
    return True, "lane_unreliable", 0.0, 0.0

  road_edges = getattr(model_v2, "roadEdges", ())
  edge_stds = getattr(model_v2, "roadEdgeStds", ())
  if len(road_edges) >= 2 and len(edge_stds) >= 2:
    le_y = getattr(road_edges[0], "y", ())
    re_y = getattr(road_edges[1], "y", ())
    if len(le_y) > 0 and float(edge_stds[0]) < 1.2 and float(le_y[0]) > -_EDGE_MIN_DIST_M and float(le_y[0]) < -0.1:
      if eff_bias_m <= 0.0:
        return True, "edge_left", 0.0, 0.0
    if len(re_y) > 0 and float(edge_stds[1]) < 1.2 and float(re_y[0]) < _EDGE_MIN_DIST_M and float(re_y[0]) > 0.1:
      if eff_bias_m >= 0.0:
        return True, "edge_right", 0.0, 0.0

  if car_state is not None:
    if eff_bias_m <= 0.0 and bool(getattr(car_state, "leftBlindspot", False)):
      return True, "left_blindspot", 0.0, 0.0
    if eff_bias_m >= 0.0 and bool(getattr(car_state, "rightBlindspot", False)):
      return True, "right_blindspot", 0.0, 0.0

  if radar_state is not None:
    cutin_ok, _, _ = _lead_active(getattr(radar_state, "leadCutInRisk", None), _CUTIN_RISK_MAX_DREL_M)
    if cutin_ok:
      return True, "cutin_risk", 0.0, 0.0

    for name in ("leadOne", "leadTwo"):
      ok, d_rel, y_r = _lead_active(getattr(radar_state, name, None), _OFFSET_LEAD_MAX_DREL_M)
      if ok and _OFFSET_LEAD_MIN_Y_M <= abs(y_r) <= _OFFSET_LEAD_MAX_Y_M:
        if d_rel < _OFFSET_LEAD_CLOSE_DREL_M:
          return True, "offset_lead_close", 0.0, 0.0
        if eff_bias_m == 0.0 or (y_r * eff_bias_m) > 0.0:
          return True, "offset_lead_same_side", 0.0, 0.0

    if eff_bias_m <= 0.0:
      ok, _, y_r = _lead_active(getattr(radar_state, "leadLeft", None), _SIDE_LEAD_MAX_DREL_M)
      if ok and abs(y_r) < _SIDE_LEAD_MAX_Y_M:
        return True, "left_obstacle", 0.0, 0.0
    if eff_bias_m >= 0.0:
      ok, _, y_r = _lead_active(getattr(radar_state, "leadRight", None), _SIDE_LEAD_MAX_DREL_M)
      if ok and abs(y_r) < _SIDE_LEAD_MAX_Y_M:
        return True, "right_obstacle", 0.0, 0.0

  speed_kph = v_ego * 3.6
  spd_scale = float(np.interp(speed_kph, [25.0, 40.0], [0.0, 1.0]))
  curv_abs = max(abs(float(curvature)), abs(float(desired_curv)))
  curv_scale = float(np.interp(curv_abs, [0.0010, 0.0022], [1.0, 0.0]))
  scale = spd_scale * curv_scale
  return False, (mode_reason if scale > 0.01 else "speed_or_curve"), scale, eff_bias_m


def evaluate_obstacle_guard(
  model_v2,
  radar_state,
  car_state,
  bias_m: float,
  curvature: float,
  desired_curv: float,
  prev_desired_curv: float = 0.0,
  lat_active: bool = True,
  atc_active: bool = False,
  check_prev_curv: bool = True,
) -> tuple[bool, str, float]:
  """Return (blocked, reason, speed_curve_scale) for laneless lane-bias safety."""
  blocked, reason, scale, _ = _resolve_obstacle_guard(
    model_v2=model_v2,
    radar_state=radar_state,
    car_state=car_state,
    bias_m=bias_m,
    curvature=curvature,
    desired_curv=desired_curv,
    prev_desired_curv=prev_desired_curv,
    lat_active=lat_active,
    atc_active=atc_active,
    check_prev_curv=check_prev_curv,
  )
  return blocked, reason, scale


class LaneBiasTrim:
  """Converts straightaway lane-bias / single-lane offset (m) into a guarded, smoothed curvature trim."""

  def __init__(self) -> None:
    self._trim_curv = 0.0
    self._cooldown_until = 0.0
    self._prev_desired_curv: float | None = None
    self._last_cfg_t = -_CONFIG_RELOAD_S
    self._cfg_mtime_ns: int | None = None
    self._cfg = dict(DEFAULT_CONFIG)
    self.last_reason = "off"

  def _maybe_reload_config(self, now: float) -> None:
    if (now - self._last_cfg_t) < _CONFIG_RELOAD_S and self._cfg_mtime_ns is not None:
      return
    self._last_cfg_t = now
    try:
      mtime = os.stat(CONFIG_PATH).st_mtime_ns
    except OSError:
      mtime = -1
    if mtime != self._cfg_mtime_ns:
      self._cfg_mtime_ns = mtime
      self._cfg = normalize_config(_read_json(CONFIG_PATH)) if mtime > 0 else dict(DEFAULT_CONFIG)

  def reset(self) -> None:
    self._trim_curv = 0.0
    self._cooldown_until = 0.0
    self._prev_desired_curv = None
    self.last_reason = "reset"

  def update(
    self,
    bias_m: float,
    v_ego: float,
    model_v2,
    radar_state,
    car_state,
    curvature: float,
    desired_curv: float,
    lat_active: bool,
    atc_active: bool = False,
    dt: float = DT_CTRL,
    now: float | None = None,
  ) -> float:
    t = time.monotonic() if now is None else float(now)
    self._maybe_reload_config(t)
    prev_dc = desired_curv if self._prev_desired_curv is None else self._prev_desired_curv
    self._prev_desired_curv = float(desired_curv)

    single_on = bool(self._cfg.get("enabled", False)) and bool(self._cfg.get("single_lane_enabled", False))
    if not lat_active or (abs(bias_m) < 1e-4 and not single_on):
      self.last_reason = "off"
      target_k = 0.0
      tau = _TRIM_DECAY_IDLE_TAU_S
    else:
      blocked, reason, scale, eff_bias_m = _resolve_obstacle_guard(
        model_v2=model_v2,
        radar_state=radar_state,
        car_state=car_state,
        bias_m=bias_m,
        curvature=curvature,
        desired_curv=desired_curv,
        prev_desired_curv=prev_dc,
        lat_active=lat_active,
        atc_active=atc_active,
        single_lane_enabled=single_on,
        single_lane_dist_cm=int(self._cfg.get("single_lane_dist_cm", 160)),
        single_lane_max_cm=int(self._cfg.get("single_lane_max_cm", 20)),
      )
      if blocked:
        self._cooldown_until = t + _TRIM_COOLDOWN_S
        self.last_reason = reason
        target_k = 0.0
        tau = _TRIM_DECAY_BLOCKED_TAU_S
      elif t < self._cooldown_until:
        self.last_reason = "cooldown"
        target_k = 0.0
        tau = 0.15
      else:
        self.last_reason = reason
        v = max(float(v_ego), 1.0)
        lookahead_m = max(14.0, v * 0.9)
        raw_k = 2.0 * float(eff_bias_m) / (lookahead_m * lookahead_m)
        k_lim = min(_TRIM_MAX_CURV, _TRIM_MAX_LAT_ACCEL / max(v * v, 1.0))
        target_k = float(np.clip(raw_k * scale, -k_lim, k_lim))
        tau = _TRIM_RAMP_IN_TAU_S if abs(target_k) > abs(self._trim_curv) else _TRIM_DECAY_IDLE_TAU_S

    alpha = 1.0 - math.exp(-max(0.001, float(dt)) / tau)
    self._trim_curv += alpha * (target_k - self._trim_curv)
    if abs(self._trim_curv) < 1e-7 and target_k == 0.0:
      self._trim_curv = 0.0
    return float(self._trim_curv)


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
  out = {
    "enabled": bool(src.get("enabled", DEFAULT_CONFIG["enabled"])),
    "max_bias_cm": DEFAULT_CONFIG["max_bias_cm"],
    "tau_sec": DEFAULT_CONFIG["tau_sec"],
    "min_speed_kph": DEFAULT_CONFIG["min_speed_kph"],
    "min_lane_prob": DEFAULT_CONFIG["min_lane_prob"],
    "lookahead_sec": DEFAULT_CONFIG["lookahead_sec"],
    "single_lane_enabled": bool(src.get("single_lane_enabled", DEFAULT_CONFIG["single_lane_enabled"])),
    "single_lane_dist_cm": DEFAULT_CONFIG["single_lane_dist_cm"],
    "single_lane_max_cm": DEFAULT_CONFIG["single_lane_max_cm"],
    "model_overrides": {},
  }
  for key, lo, hi, *_ in CONFIG_SPECS:
    if key in src:
      out[key] = _clamp_int(src[key], lo, hi, out[key])
  overrides = src.get("model_overrides")
  if isinstance(overrides, dict):
    clean = {}
    for k, v in overrides.items():
      if isinstance(k, str) and 1 <= len(k) <= 96 and not isinstance(v, bool):
        try:
          clean[k.strip()] = max(-30, min(30, int(round(float(v)))))
        except (TypeError, ValueError):
          pass
    out["model_overrides"] = clean
  return out


def _read_json(path: str) -> dict:
  try:
    with open(path, "r", encoding="utf-8") as f:
      data = json.load(f)
      return data if isinstance(data, dict) else {}
  except Exception:
    return {}


def _write_json_atomic(path: str, data: dict) -> None:
  parent = os.path.dirname(path)
  os.makedirs(parent, exist_ok=True)
  payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
  fd, tmp_path = tempfile.mkstemp(prefix=".lane_bias_", suffix=".tmp", dir=parent)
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


def detect_jetlink_model_key(
  status_path: str = JETLINK_MODEL_STATUS_PATH,
  now: float | None = None,
) -> str | None:
  """Return a stable lane-bias key while Jetlink actively serves modelV2."""
  data = _read_json(status_path)
  if not data or not bool(data.get("active")):
    return None
  try:
    updated = float(data["updated"])
  except (KeyError, TypeError, ValueError):
    return None
  t_now = time.monotonic() if now is None else float(now)
  if not math.isfinite(updated) or not (0.0 <= t_now - updated < _JETLINK_STATUS_TTL_S):
    return None
  sha_raw = str(data.get("sha256") or "").strip().lower()
  sha8 = sha_raw[:8] if len(sha_raw) >= 8 and all(c in "0123456789abcdef" for c in sha_raw[:8]) else ""
  name = str(data.get("model") or "").strip()
  if sha8:
    base = _JETLINK_HASH_SUFFIX_RE.sub("", name).strip()
    slug = _SLUG_RE.sub("-", base.lower()).strip("-")[:56]
    suffix = f"{slug}-{sha8}" if slug else sha8
  elif name:
    slug = _SLUG_RE.sub("-", name.lower()).strip("-")[:64]
    suffix = slug or "default"
  else:
    suffix = "default"
  return f"jetlink:{suffix}"[:96]


def detect_active_model_key(
  params=None,
  models_dir: str = MODELS_DIR,
  jetlink_status_path: str = JETLINK_MODEL_STATUS_PATH,
  now: float | None = None,
) -> str:
  """Identify the currently active driving model (Jetlink vs eGPU vs internal) without capnp changes."""
  jetlink_key = detect_jetlink_model_key(jetlink_status_path, now=now)
  if jetlink_key:
    return jetlink_key

  usbgpu_active = False
  if params is not None:
    try:
      usbgpu_active = bool(params.get_bool("UsbGpuActive"))
    except Exception:
      usbgpu_active = False

  boot_sel = _read_json(os.path.join(models_dir, "boot-selection.json"))
  if usbgpu_active:
    sel = boot_sel.get("selected")
    if isinstance(sel, str) and sel:
      return f"egpu:{sel}"
    st = _read_json(os.path.join(models_dir, "state.json"))
    active = st.get("active") if isinstance(st.get("active"), dict) else {}
    mid = active.get("model_id")
    if isinstance(mid, str) and mid:
      return f"egpu:{mid}"
    return "egpu:default"

  internal = boot_sel.get("internal")
  if isinstance(internal, str) and internal:
    return f"internal:{internal}"
  return "internal:cd210"


class LaneBiasAuto:
  """Slowly learns each model's constant straightaway lateral bias relative to lane center."""

  def __init__(self, params=None):
    self.params = params
    self.frame = 0
    self._cfg_mtime_ns = None
    self._state_mtime_ns = None
    self.cfg = dict(DEFAULT_CONFIG)
    self.models: dict[str, dict] = {}
    self.model_key = "internal:cd210"
    self.current_bias = 0.0
    self._saved_bias = 0.0
    self._current_samples = 0
    self._prev_lat_active = False
    self._last_save_t = -_SAVE_INTERVAL_SEC
    self._reload_config(force=True)
    self._reload_state(force=True)
    self._refresh_model_key(can_persist=False)

  def _reload_config(self, force: bool = False) -> None:
    try:
      mtime = os.stat(CONFIG_PATH).st_mtime_ns
    except OSError:
      mtime = -1
    if not force and mtime == self._cfg_mtime_ns:
      return
    self._cfg_mtime_ns = mtime
    self.cfg = normalize_config(_read_json(CONFIG_PATH)) if mtime > 0 else dict(DEFAULT_CONFIG)

  def _reload_state(self, force: bool = False) -> bool:
    try:
      mtime = os.stat(STATE_PATH).st_mtime_ns
    except OSError:
      mtime = -1
    if not force and mtime == self._state_mtime_ns:
      return False
    self._state_mtime_ns = mtime
    raw = _read_json(STATE_PATH) if mtime > 0 else {}
    models = raw.get("models")
    if isinstance(models, dict):
      cleaned = {}
      for k, v in models.items():
        if isinstance(k, str) and isinstance(v, dict):
          try:
            bias = float(np.clip(float(v.get("bias", 0.0)), -0.30, 0.30))
            samples = max(0, int(v.get("samples", 0)))
            cleaned[k] = {"bias": bias, "samples": samples, "updated_at": v.get("updated_at")}
          except (TypeError, ValueError):
            pass
      self.models = cleaned
    else:
      self.models = {}
    entry = self.models.get(self.model_key)
    self.current_bias = float(entry["bias"]) if entry else 0.0
    self._saved_bias = self.current_bias
    self._current_samples = int(entry["samples"]) if entry else 0
    return True

  def _refresh_model_key(self, now: float | None = None, can_persist: bool = True) -> None:
    key = detect_active_model_key(
      self.params,
      models_dir=MODELS_DIR,
      jetlink_status_path=JETLINK_MODEL_STATUS_PATH,
      now=now,
    )
    if key != self.model_key:
      if can_persist and self.cfg.get("enabled") and self.model_key not in self.cfg.get("model_overrides", {}):
        t_now = time.monotonic() if now is None else float(now)
        self._maybe_persist(t_now, self._current_samples, force=True)
      self.model_key = key
      entry = self.models.get(key)
      self.current_bias = float(entry["bias"]) if entry else 0.0
      self._saved_bias = self.current_bias
      self._current_samples = int(entry["samples"]) if entry else 0

  def _maybe_persist(self, now: float, samples: int, force: bool = False) -> None:
    if not force and (now - self._last_save_t) < _SAVE_INTERVAL_SEC:
      return
    if abs(self.current_bias - self._saved_bias) < _SAVE_MIN_DELTA_M:
      return
    self.models[self.model_key] = {
      "bias": round(float(self.current_bias), 4),
      "samples": int(samples),
      "updated_at": round(time.time(), 3),
    }
    try:
      _write_json_atomic(STATE_PATH, {"models": self.models})
      self._state_mtime_ns = os.stat(STATE_PATH).st_mtime_ns
      self._saved_bias = self.current_bias
      self._last_save_t = now
    except OSError:
      pass

  def update(
    self,
    raw_model_y: np.ndarray,
    path_t: np.ndarray,
    lp,
    curvature: float,
    v_ego: float,
    curve_speed: float,
    desire,
    atc_active: bool,
    model_valid: bool = True,
    lat_active: bool = True,
    steering_pressed: bool = False,
    blinker_active: bool = False,
    lane_change_state=None,
    radar_state=None,
    car_state=None,
    model_v2=None,
    now: float | None = None,
  ) -> float:
    """Return lateral path offset bias in meters (0.0 when disabled)."""
    self.frame += 1
    reloaded = False
    lat_active_bool = bool(lat_active)
    if self.frame % _RELOAD_FRAMES == 0:
      self._reload_config()
      reloaded = self._reload_state()
      t_check = time.monotonic() if now is None else float(now)
      if not reloaded and self.cfg["enabled"] and self.model_key not in self.cfg.get("model_overrides", {}):
        self._maybe_persist(t_check, self._current_samples)
      self._refresh_model_key(now=now, can_persist=not reloaded)

    lat_fell = self._prev_lat_active and not lat_active_bool
    self._prev_lat_active = lat_active_bool
    if lat_fell and not reloaded:
      reloaded = self._reload_state()
    if lat_fell and not reloaded and self.cfg["enabled"] and self.model_key not in self.cfg.get("model_overrides", {}):
      t_flush = time.monotonic() if now is None else float(now)
      self._maybe_persist(t_flush, self._current_samples, force=True)

    if not self.cfg["enabled"]:
      return 0.0

    # Manual per-model override takes priority over auto-learned bias
    overrides = self.cfg.get("model_overrides", {})
    if self.model_key in overrides:
      return float(np.clip(overrides[self.model_key] * 0.01, -0.30, 0.30))

    max_bias_m = float(self.cfg["max_bias_cm"]) * 0.01
    min_prob = float(self.cfg["min_lane_prob"]) * 0.01
    speed_kph = float(v_ego) * 3.6
    l_prob = float(getattr(lp, "l_prob", 0.0))
    r_prob = float(getattr(lp, "r_prob", 0.0))
    lane_width = float(getattr(lp, "lane_width", 0.0))
    lane_change_mult = float(getattr(lp, "lane_change_multiplier", 0.0))
    curv_abs = abs(float(curvature))
    lat_accel_abs = abs(float(v_ego) * float(v_ego) * float(curvature))
    lc_off = lane_change_state is None or lane_change_state == log.LaneChangeState.off

    guard_blocked = False
    if radar_state is not None or car_state is not None or model_v2 is not None:
      guard_blocked, _, _ = evaluate_obstacle_guard(
        model_v2=model_v2,
        radar_state=radar_state,
        car_state=car_state,
        bias_m=0.0,
        curvature=curvature,
        desired_curv=float(getattr(getattr(model_v2, "action", None), "desiredCurvature", curvature)) if model_v2 is not None else curvature,
        lat_active=lat_active_bool,
        atc_active=atc_active,
        check_prev_curv=False,
      )

    straight_ok = (
      bool(model_valid)
      and lat_active_bool
      and not bool(steering_pressed)
      and not bool(blinker_active)
      and lc_off
      and not guard_blocked
      and raw_model_y is not None
      and speed_kph >= float(self.cfg["min_speed_kph"])
      and l_prob >= min_prob
      and r_prob >= min_prob
      and 2.9 <= lane_width <= 3.7
      and curv_abs < 0.0005
      and lat_accel_abs < 0.10
      and (float(curve_speed) == 0.0 or abs(float(curve_speed)) >= 90.0)
      and desire == log.Desire.none
      and not bool(atc_active)
      and lane_change_mult > 0.5
      and len(path_t) == len(raw_model_y)
      and len(path_t) >= 3
      and len(getattr(lp, "ll_t", ())) >= 3
    )

    if straight_ok:
      look_t = float(self.cfg["lookahead_sec"]) * 0.1
      ll_t = np.asarray(lp.ll_t, dtype=float)
      safe_idxs = np.isfinite(ll_t)
      ll_t_valid = ll_t[safe_idxs]
      if (
        len(ll_t_valid) >= 3
        and ll_t_valid[0] <= look_t <= ll_t_valid[-1]
        and np.all(np.diff(ll_t_valid) >= 0)
        and np.isfinite(path_t[0])
        and path_t[0] <= look_t <= path_t[-1]
      ):
        lane_center_y = 0.5 * (lp.lll_y + lp.rll_y)
        center_at_t = float(np.interp(look_t, ll_t_valid, lane_center_y[safe_idxs]))
        model_at_t = float(np.interp(look_t, path_t, raw_model_y))
        err = center_at_t - model_at_t
        if np.isfinite(err) and abs(err) <= 0.45:
          entry = self.models.get(self.model_key, {"bias": self.current_bias, "samples": 0})
          tau = max(15.0, float(self.cfg["tau_sec"]))
          alpha = min(1.0, DT_MDL / tau)
          self.current_bias = float(np.clip(self.current_bias + alpha * (err - self.current_bias), -max_bias_m, max_bias_m))
          samples = int(entry.get("samples", 0)) + 1
          self._current_samples = samples
          self.models[self.model_key] = {
            "bias": round(self.current_bias, 4),
            "samples": samples,
            "updated_at": entry.get("updated_at"),
          }
          self._maybe_persist(time.monotonic() if now is None else float(now), samples)

    return float(np.clip(self.current_bias, -max_bias_m, max_bias_m))
