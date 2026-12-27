"""Hyundai longitudinal creep, braking, and stop-feathering module with live JSON tuning."""

import json
import os
import numpy as np
from opendbc.car import structs
from opendbc.car.hyundai.values import CarControllerParams

LongCtrlState = structs.CarControl.Actuators.LongControlState

ACTIVE_VERSION = "v12a"
PARAMS_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "state",
  "creep_fix_params.json",
)
RELOAD_INTERVAL_FRAMES = 100

VALID_MODES = ("off", "v12a", "v12b", "v11", "custom")

DEFAULT_PARAMS = {
  "mode": "v12a",
  "zero_cb": True,
  "cb_split_kph": 10,
  "cb_low_pct": 0,
  "cb_high_pct": 0,
  "feather_hold": True,
  "creep_comp_gain": -22,
  "creep_comp_end_kph": 52,
  "stop_feather_floor": -28,
  "standstill_debounce_ms": 120,
  "hold_wait_ms": 280,
  "hold_ramp_rate": 18,
  "stop_boost_max": 18,
  "launch_tqi_thresh": 65,
}

PARAM_SPECS = (
  ("creep_comp_gain", -40, 0, 1, "m/s²", 0.01, "크립 상쇄 강도"),
  ("creep_comp_end_kph", 30, 90, 1, "km/h", 1.0, "크립 상쇄 종료 차속"),
  ("stop_feather_floor", -40, -15, 1, "m/s²", 0.01, "정지 직전 목표 감속도"),
  ("standstill_debounce_ms", 0, 250, 10, "ms", 1.0, "StandStill 디바운스"),
  ("hold_wait_ms", 0, 500, 10, "ms", 1.0, "StopReq 후 평탄 대기"),
  ("hold_ramp_rate", 10, 40, 1, "m/s³", -0.01, "홀드 증압 기울기"),
  ("stop_boost_max", 0, 30, 1, "m/s²", -0.01, "감속 부족 시 추가 증압 한도"),
  ("launch_tqi_thresh", 0, 200, 5, "%", 0.1, "재출발 감지 TQI_SCC (0=끔)"),
  ("cb_split_kph", 5, 50, 1, "km/h", 1.0, "저속/일반 기준 속도"),
  ("cb_low_pct", 0, 100, 5, "%", 1.0, "저속 브레이크 여유 폭"),
  ("cb_high_pct", 0, 100, 5, "%", 1.0, "일반 주행 브레이크 여유 폭"),
)

VERSION_LABELS = {
  "off": "Off (순정 동작)",
  "v12a": "v12a 홀드 분리+정차안정 (12f + 0.28s 평탄 + -0.0018/f)",
  "v12b": "v12b 홀드 분리+늦은SR+정차안정 (16f + 0.28s 평탄 + -0.0018/f)",
  "v11": "v11 정지충격 100% 소멸 (기존 보존)",
  "custom": "Custom (사용자 튜닝)",
}

PRESETS = {
  "off": {
    **DEFAULT_PARAMS,
    "mode": "off",
    "zero_cb": False,
    "cb_low_pct": 100,
    "cb_high_pct": 100,
    "feather_hold": False,
  },
  "v12a": {**DEFAULT_PARAMS, "mode": "v12a"},
  "v12b": {**DEFAULT_PARAMS, "mode": "v12b", "standstill_debounce_ms": 160},
  "v11": {
    **DEFAULT_PARAMS,
    "mode": "v11",
    "creep_comp_gain": -26,
    "creep_comp_end_kph": 52,
    "stop_feather_floor": -28,
    "standstill_debounce_ms": 120,
    "hold_wait_ms": 0,
    "hold_ramp_rate": 25,
    "stop_boost_max": 18,
    "launch_tqi_thresh": 0,
  },
}

_V12_BASE = {
  "eff_off": 0.03,
  "sf": ([0.05, 0.11, 0.16, 0.25, 0.42], [-0.28, -0.29, -0.34, -0.42, -0.52]),
  "md": ([0.06, 0.12, 0.25, 0.40], [-0.04, -0.09, -0.20, -0.30]),
  "ab": ([0.0, 0.15], [0.0, -0.18]),
  "us": ([-0.08, 0.02], [0.0032, 0.0]),
  "us_v": 0.12,
  "us_def": 0.0030,
  "cr": ([0.22, 0.45, 0.90, 1.45], [-0.22, -0.20, -0.15, 0.0]),
  "ft": ([-0.30, -0.05], [1.0, 0.0]),
  "fa": ([-0.75, -0.28], [0.25, 1.0]),
  "jv": 1.15,
  "ju": ([0.05, 0.08, 0.14, 0.38, 0.65, 0.92, 1.15], [0.7, 0.9, 1.6, 1.6, 1.3, 1.1, 0.8]),
  "jl": ([0.55, 0.72, 0.95, 1.15], [1.0, 1.25, 1.25, 1.0]),
  "blend_x": [0.50, 1.05, 1.50],
  "w_x": [0.95, 1.15],
  "hold_wait": 28,
  "hold_step": 0.0018,
  "launch_tqi": 6.5,
  "unlatch_tqi": 7.0,
}

_CFGS = {
  "v12a": {**_V12_BASE, "ss_frames": 12},
  "v12b": {**_V12_BASE, "ss_frames": 16},
  "v11": {
    "eff_off": 0.10,
    "sf": ([0.05, 0.11, 0.16, 0.25, 0.42], [-0.28, -0.29, -0.34, -0.42, -0.52]),
    "md": ([0.06, 0.12, 0.25, 0.40], [-0.04, -0.09, -0.20, -0.30]),
    "ab": ([0.0, 0.15], [0.0, -0.18]),
    "us": ([-0.08, 0.02], [0.0032, 0.0]),
    "us_v": 0.12,
    "us_def": 0.0030,
    "cr": ([0.22, 0.45, 0.85, 1.45], [-0.26, -0.22, -0.08, 0.0]),
    "ft": ([-0.20, -0.05], [1.0, 0.0]),
    "fa": ([-0.75, -0.28], [0.20, 1.0]),
    "jv": 0.65,
    "ju": ([0.05, 0.08, 0.14, 0.45, 0.65], [0.7, 0.9, 1.8, 1.8, 0.8]),
    "jl": None,
    "ss_frames": 12,
    "hold_wait": 0,
    "hold_step": 0.0025,
    "launch_tqi": None,
    "unlatch_tqi": None,
  },
}

_ALIASES = {"v12": "v12a"}

_runtime_cache = {
  "last_check_frame": -RELOAD_INTERVAL_FRAMES,
  "last_mtime_ns": None,
  "pending_params": None,
  "active_params": None,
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


def normalize_params(raw) -> dict:
  """Validate and clamp user-provided tuning parameters into safe bounds."""
  src = raw if isinstance(raw, dict) else {}
  raw_mode = str(src.get("mode", DEFAULT_PARAMS["mode"])).strip().lower()
  raw_mode = _ALIASES.get(raw_mode, raw_mode)
  mode = raw_mode if raw_mode in VALID_MODES else DEFAULT_PARAMS["mode"]

  out = dict(PRESETS.get(mode, DEFAULT_PARAMS))
  out["mode"] = mode

  if "zero_cb" in src:
    out["zero_cb"] = bool(src["zero_cb"])
  if "feather_hold" in src:
    out["feather_hold"] = bool(src["feather_hold"])

  for key, lo, hi, *_ in PARAM_SPECS:
    if key in src:
      out[key] = _clamp_int(src[key], lo, hi, out[key])
  return out


def _build_cfg(params: dict) -> tuple[str, dict]:
  mode = params["mode"]
  if mode == "off":
    return "off", {"zero_cb": False, "feather_hold": False}
  if mode in _CFGS:
    return mode, {
      **_CFGS[mode],
      "zero_cb": bool(params["zero_cb"]),
      "cb_split_kph": int(params["cb_split_kph"]),
      "cb_low_pct": int(params["cb_low_pct"]),
      "cb_high_pct": int(params["cb_high_pct"]),
      "feather_hold": bool(params["feather_hold"]),
    }

  # Custom mode derives monotonic, safe curves from the 8 scalar parameters
  end_ms = params["creep_comp_end_kph"] / 3.6
  spd_scale = max(0.55, min(1.75, end_ms / 1.45))

  cr_gain = params["creep_comp_gain"] / 100.0
  cr_scale = cr_gain / -0.22
  cr_x = [round(v * spd_scale, 3) for v in (0.22, 0.45, 0.90, 1.45)]
  cr_y = [round(v * cr_scale, 4) for v in (-0.22, -0.20, -0.15, 0.0)]

  sf0 = params["stop_feather_floor"] / 100.0
  delta = sf0 - (-0.28)
  sf_y = [round(min(-0.10, v + delta * w), 4) for v, w in zip((-0.28, -0.29, -0.34, -0.42, -0.52), (1.0, 0.95, 0.65, 0.35, 0.0))]

  ju_x = [round(max(0.05 + i * 0.01, v * spd_scale), 3) if i > 0 else 0.05 for i, v in enumerate((0.05, 0.08, 0.14, 0.38, 0.65, 0.92, 1.15))]
  jl_x = [round(v * spd_scale, 3) for v in (0.55, 0.72, 0.95, 1.15)]
  launch_tqi = None if params["launch_tqi_thresh"] <= 0 else params["launch_tqi_thresh"] / 10.0

  cfg = {
    **_V12_BASE,
    "sf": (_V12_BASE["sf"][0], sf_y),
    "ab": ([0.0, 0.15], [0.0, -params["stop_boost_max"] / 100.0]),
    "cr": (cr_x, cr_y),
    "jv": round(1.15 * spd_scale, 3),
    "ju": (ju_x, _V12_BASE["ju"][1]),
    "jl": (jl_x, _V12_BASE["jl"][1]),
    "blend_x": [round(v * spd_scale, 3) for v in (0.50, 1.05, 1.50)],
    "w_x": [round(v * spd_scale, 3) for v in (0.95, 1.15)],
    "ss_frames": max(0, params["standstill_debounce_ms"] // 10),
    "hold_wait": max(0, params["hold_wait_ms"] // 10),
    "hold_step": params["hold_ramp_rate"] / 10000.0,
    "launch_tqi": launch_tqi,
    "unlatch_tqi": None if launch_tqi is None else launch_tqi + 0.5,
    "zero_cb": bool(params["zero_cb"]),
    "cb_split_kph": int(params["cb_split_kph"]),
    "cb_low_pct": int(params["cb_low_pct"]),
    "cb_high_pct": int(params["cb_high_pct"]),
    "feather_hold": bool(params["feather_hold"]),
  }
  return "custom", cfg


def _cfg(version=None):
  raw = version or ACTIVE_VERSION
  ver = _ALIASES.get(raw, raw)
  if ver == "off":
    return "off", {"zero_cb": False, "feather_hold": False}
  if ver not in _CFGS:
    raise ValueError(f"Unsupported creep_fix version: {raw}")
  return ver, {**_CFGS[ver], "zero_cb": True, "feather_hold": True}


def _read_params_file() -> dict:
  try:
    with open(PARAMS_PATH, "r", encoding="utf-8") as f:
      return normalize_params(json.load(f))
  except Exception:
    return normalize_params({"mode": ACTIVE_VERSION})


def _get_runtime_cfg(cc, actuators, version=None):
  if version is not None:
    return _cfg(version)

  frame = int(getattr(cc, "frame", 0))
  is_off = actuators.longControlState == LongCtrlState.off
  if (
    _runtime_cache["active_cfg"] is None
    or frame < _runtime_cache["last_check_frame"]
    or frame - _runtime_cache["last_check_frame"] >= RELOAD_INTERVAL_FRAMES
  ):
    _runtime_cache["last_check_frame"] = frame
    try:
      mtime_ns = os.stat(PARAMS_PATH).st_mtime_ns
    except OSError:
      mtime_ns = -1

    if mtime_ns != _runtime_cache["last_mtime_ns"]:
      _runtime_cache["last_mtime_ns"] = mtime_ns
      new_params = _read_params_file() if mtime_ns > 0 else normalize_params({"mode": ACTIVE_VERSION})
      _runtime_cache["pending_params"] = new_params

  # Swap parameters only when longitudinal control is off (or on initial load)
  if _runtime_cache["pending_params"] is not None and (_runtime_cache["active_cfg"] is None or is_off):
    p = _runtime_cache["pending_params"]
    _runtime_cache["pending_params"] = None
    _runtime_cache["active_params"] = p
    _runtime_cache["active_cfg"] = _build_cfg(p)

  if _runtime_cache["active_cfg"] is None:
    p = normalize_params({"mode": ACTIVE_VERSION})
    _runtime_cache["active_params"] = p
    _runtime_cache["active_cfg"] = _build_cfg(p)
  return _runtime_cache["active_cfg"]


def _reset_state(cc, accel: float) -> None:
  cc.stop_req_latched = False
  cc.standstill_count = 0
  cc.accel_latch_count = 0
  cc.stop_latch_frames = 0
  cc.accel_feather_last = float(accel)


def apply_accel(cc, CS, accel, stopping, actuators, version=None):
  """Apply low-speed creep/stop-feathering and launch/stopping guards at 100 Hz."""
  if not cc.CP.openpilotLongitudinalControl or getattr(cc, "pedal_interceptor", None) is not None:
    return accel, stopping

  ver, c = _get_runtime_cfg(cc, actuators, version=version)
  if ver == "off":
    _reset_state(cc, accel)
    return accel, stopping

  vl = CS.cp.vl if CS.cp is not None else None
  esp12 = vl["ESP12"] if (vl is not None and "ESP12" in vl) else None
  tcs13 = vl["TCS13"] if (vl is not None and "TCS13" in vl) else None
  lon_ac = float(esp12["LONG_ACCEL"]) if (esp12 is not None and "LONG_ACCEL" in esp12) else float(CS.out.aEgo)
  eff_ac = float(min(lon_ac, CS.out.aEgo + c["eff_off"]))
  esp_ss = bool(tcs13 is not None and "StandStill" in tcs13 and tcs13["StandStill"] == 1)
  feather_hold = bool(c.get("feather_hold", True))

  if ver.startswith("v12") or ver == "custom":
    if actuators.longControlState == LongCtrlState.off:
      _reset_state(cc, accel)
      return accel, False

    tqi_scc = float(tcs13["TQI_SCC"]) if (tcs13 is not None and "TQI_SCC" in tcs13) else 0.0
    launch_tqi = c.get("launch_tqi")
    unlatch_tqi = c.get("unlatch_tqi")
    tqi_launch = (launch_tqi is not None) and (tqi_scc >= launch_tqi)
    tqi_unlatch = (unlatch_tqi is not None) and (tqi_scc >= unlatch_tqi)
    is_launching = (actuators.aTarget > 0.02) or tqi_launch or (CS.out.aEgo > 0.20) or ((not esp_ss) and accel >= -0.02)

    if stopping and feather_hold:
      raw_ss = bool(esp_ss or CS.out.vEgoRaw < 0.05 or CS.out.vEgo < 0.05)
      cc.standstill_count = getattr(cc, "standstill_count", 0) + 1 if raw_ss else 0
      real_ss = bool(cc.standstill_count >= c["ss_frames"])
      accel_cond = (not is_launching) and (0.06 < CS.out.aEgo <= 0.20 or (CS.out.vEgo > 0.14 and 0.04 < eff_ac <= 0.20))
      cc.accel_latch_count = getattr(cc, "accel_latch_count", 0) + 1 if accel_cond else 0
      if actuators.aTarget <= -1.0 or ((not is_launching) and (real_ss or cc.accel_latch_count >= 12)):
        cc.stop_req_latched = True
      elif getattr(cc, "stop_req_latched", False) and (
        ((not esp_ss) and CS.out.vEgo > 0.10 and CS.out.aEgo > 0.15)
        or (CS.out.aEgo > 0.25)
        or tqi_unlatch
      ):
        cc.stop_req_latched = False
        cc.standstill_count = 0
        cc.accel_latch_count = 0
        cc.stop_latch_frames = 0

      prev_accel = float(getattr(cc, "accel_feather_last", accel))
      if not getattr(cc, "stop_req_latched", False):
        stopping = False
        cc.stop_latch_frames = 0
        if is_launching:
          accel = float(np.clip(accel, prev_accel - 0.025, prev_accel + 0.04))
        else:
          stop_feather = float(np.interp(CS.out.vEgo, *c["sf"]))
          min_decel = float(np.interp(CS.out.vEgo, *c["md"]))
          a_boost = 0.0 if esp_ss else float(np.interp(eff_ac - min_decel, *c["ab"]))
          target_accel = float(stop_feather + a_boost)
          down_cond = (eff_ac > min_decel + 0.02) or (CS.out.aEgo > min_decel + 0.04)
          down_step = 0.005 if down_cond else 0.0
          up_step = float(np.interp(eff_ac - min_decel, *c["us"])) if CS.out.vEgo > c["us_v"] else c["us_def"]
          accel = float(np.clip(target_accel, prev_accel - down_step, prev_accel + up_step))
      else:
        cc.stop_latch_frames = getattr(cc, "stop_latch_frames", 0) + 1
        hold_step = 0.0 if cc.stop_latch_frames <= c["hold_wait"] else c["hold_step"]
        accel = float(max(min(accel, -0.50), prev_accel - hold_step)) if actuators.aTarget > -1.0 else float(min(accel, -0.50))
      cc.accel_feather_last = float(accel)
      return accel, stopping

    if stopping and not feather_hold:
      _reset_state(cc, accel)
      return accel, stopping

    prev_was_latched = bool(getattr(cc, "stop_req_latched", False))
    cc.stop_req_latched = False
    cc.standstill_count = 0
    cc.accel_latch_count = 0
    cc.stop_latch_frames = 0
    prev_accel = float(getattr(cc, "accel_feather_last", accel))

    blend_x = c["blend_x"]
    w_x = c["w_x"]
    cr_end = c["cr"][0][-1]
    if actuators.longControlState == LongCtrlState.pid and CS.out.vEgo < cr_end + 0.05 and actuators.aTarget < -0.05:
      t_fade = float(np.interp(actuators.aTarget, [-1.05, -0.80], [0.0, 1.0]))
      if t_fade > 0.0 and accel < actuators.aTarget - 0.14:
        blend = float(np.interp(CS.out.vEgo, blend_x, [0.35, 0.35, 0.0]) * t_fade)
        accel = float(accel * (1.0 - blend) + (actuators.aTarget - 0.14) * blend)
      creep_comp = float(np.interp(CS.out.vEgo, *c["cr"]))
      fade_by_target = float(np.interp(actuators.aTarget, *c["ft"]))
      fade_by_accel = float(np.interp(accel, *c["fa"]))
      accel = float(np.clip(accel + creep_comp * fade_by_target * fade_by_accel, CarControllerParams.ACCEL_MIN, CarControllerParams.ACCEL_MAX))

      w = float(np.interp(CS.out.vEgo, w_x, [1.0, 0.0]) * t_fade)
      if w > 0.0:
        up_step = float(np.interp(eff_ac - actuators.aTarget, [-0.05, 0.12], [0.0040, 0.0012])) if eff_ac > actuators.aTarget - 0.05 else 0.0045
        down_step = 0.0045 if eff_ac < min(actuators.aTarget - 0.05, -0.35) else 0.0120
        limited = float(np.clip(accel, prev_accel - down_step, prev_accel + up_step))
        accel = float(accel * (1.0 - w) + limited * w)
      elif prev_was_latched or (actuators.aTarget > -0.25 and prev_accel - accel > 0.025):
        accel = float(max(accel, prev_accel - 0.025))
    elif actuators.longControlState == LongCtrlState.pid and CS.out.vEgo < cr_end + 0.05 and (prev_was_latched or (actuators.aTarget > -0.25 and prev_accel - accel > 0.025)):
      accel = float(max(accel, prev_accel - 0.025))

    cc.accel_feather_last = float(accel)
    return accel, stopping

  # v11 (preserved baseline)
  if stopping and feather_hold:
    raw_ss = bool(esp_ss or CS.out.vEgoRaw < 0.05 or CS.out.vEgo < 0.05)
    cc.standstill_count = getattr(cc, "standstill_count", 0) + 1 if raw_ss else 0
    real_ss = bool(cc.standstill_count >= c["ss_frames"])
    if real_ss or actuators.aTarget <= -1.0 or (CS.out.vEgo > 0.14 and eff_ac > 0.04) or CS.out.aEgo > 0.06:
      cc.stop_req_latched = True

    if not getattr(cc, "stop_req_latched", False):
      stopping = False
      stop_feather = float(np.interp(CS.out.vEgo, *c["sf"]))
      min_decel = float(np.interp(CS.out.vEgo, *c["md"]))
      a_boost = float(np.interp(eff_ac - min_decel, *c["ab"]))
      target_accel = float(stop_feather + a_boost)
      prev_accel = float(getattr(cc, "accel_feather_last", accel))
      down_cond = (CS.out.vEgo > 0.14 and eff_ac > -0.02) or prev_accel > stop_feather + 0.02
      down_step = 0.005 if down_cond else 0.0
      up_step = float(np.interp(eff_ac - min_decel, *c["us"])) if CS.out.vEgo > c["us_v"] else c["us_def"]
      accel = float(np.clip(target_accel, prev_accel - down_step, prev_accel + up_step))
    else:
      prev_accel = float(getattr(cc, "accel_feather_last", accel))
      accel = float(max(min(accel, -0.50), prev_accel - c["hold_step"])) if actuators.aTarget > -1.0 else float(min(accel, -0.50))
    cc.accel_feather_last = float(accel)
    return accel, stopping

  if stopping and not feather_hold:
    _reset_state(cc, accel)
    return accel, stopping

  cc.stop_req_latched = False
  cc.standstill_count = 0
  if actuators.longControlState == LongCtrlState.pid and CS.out.vEgo < 1.5 and actuators.aTarget < -0.05:
    if CS.out.vEgo < 1.05 and actuators.aTarget > -0.80 and accel < actuators.aTarget - 0.12:
      blend = float(np.interp(CS.out.vEgo, [0.50, 1.05], [0.55, 0.0]))
      accel = float(accel * (1.0 - blend) + (actuators.aTarget - 0.12) * blend)
    creep_comp = float(np.interp(CS.out.vEgo, *c["cr"]))
    fade_by_target = float(np.interp(actuators.aTarget, *c["ft"]))
    fade_by_accel = float(np.interp(accel, *c["fa"]))
    accel = float(np.clip(accel + creep_comp * fade_by_target * fade_by_accel, CarControllerParams.ACCEL_MIN, CarControllerParams.ACCEL_MAX))
    prev_accel = float(getattr(cc, "accel_feather_last", accel))
    if CS.out.vEgo < 0.95 and actuators.aTarget > -0.80 and eff_ac < -0.18:
      accel = float(max(accel, prev_accel))

  cc.accel_feather_last = float(accel)
  return accel, stopping


def apply_jerk(hj, CP, CS, accel, actuators, jerk_max_l, version=None):
  """Apply legacy CAN jerk shaping and optional zero ComfortBand at 50 Hz."""
  ver, c = _get_runtime_cfg(hj, actuators, version=version)
  hj.jerk_l = min(max(1.0, -hj.jerk * 4.0), jerk_max_l)
  if ver == "off":
    hj.cb_upper = np.clip(0.9 + accel * 0.2, 0, 1.2)
    hj.cb_lower = np.clip(0.8 + accel * 0.2, 0, 1.2)
    return

  if CS.out.vEgo < c["jv"]:
    hj.jerk_u = max(hj.jerk_u, float(np.interp(CS.out.vEgo, *c["ju"])))
    if c["jl"] is not None:
      hj.jerk_l = max(hj.jerk_l, float(np.interp(CS.out.vEgo, *c["jl"])))

  if c.get("zero_cb", True):
    base_u = float(np.clip(0.9 + accel * 0.2, 0.0, 1.2))
    base_l = float(np.clip(0.8 + accel * 0.2, 0.0, 1.2))
    speed_kph = float(CS.out.vEgo) * 3.6
    split_kph = float(c.get("cb_split_kph", 10))
    low_s = float(c.get("cb_low_pct", 0)) * 0.01
    high_s = float(c.get("cb_high_pct", 0)) * 0.01
    cb_scale = float(np.interp(speed_kph, [max(0.0, split_kph - 2.0), split_kph + 2.0], [low_s, high_s]))
    hj.cb_upper = float(np.clip(base_u * cb_scale, 0.0, 1.26))
    hj.cb_lower = float(np.clip(base_l * cb_scale, 0.0, 1.26))
  else:
    hj.cb_upper = float(np.clip(0.9 + accel * 0.2, 0.0, 1.2))
    hj.cb_lower = float(np.clip(0.8 + accel * 0.2, 0.0, 1.2))
