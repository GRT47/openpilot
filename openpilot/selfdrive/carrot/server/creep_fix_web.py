#!/usr/bin/env python3
"""Zero-dependency HTTP server for live Hyundai creep_fix tuning (works alongside Modern Carrot Web)."""

from __future__ import annotations

import argparse
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import math
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import urllib.parse

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_THIS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_ROOT_DIR)))
if _REPO_ROOT not in sys.path:
  sys.path.insert(0, _REPO_ROOT)
if _THIS_DIR not in sys.path:
  sys.path.insert(0, _THIS_DIR)
import agent_gateway
import bt_joystick_manager
import cellular_status
import jetson_admin_bridge
import pairing_manager
import sms_manager
import sound_preview
from tailscale_manager import TailscaleManager
import tailscale_web_proxy
import trajectory_compare
import wifi_metered

_CARROT_DIR = os.path.dirname(_THIS_DIR)
if _CARROT_DIR not in sys.path:
  sys.path.insert(0, _CARROT_DIR)
import reality_view  # noqa: E402

_TAILSCALE = TailscaleManager()
_BT_JOYSTICK = bt_joystick_manager.BtJoystickManager()
_WEB_HTML_PATH = os.path.join(_ROOT_DIR, "web", "grt_config.html")
_PARAMS_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "state",
  "creep_fix_params.json",
)
_LANE_BIAS_CONFIG_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "state",
  "lane_bias_config.json",
)
_LANE_BIAS_STATE_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "state",
  "lane_bias_state.json",
)
_STEER_DELTA_CONFIG_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "state",
  "steer_delta_config.json",
)
_CUTIN_CONFIG_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "state",
  "cutin_config.json",
)
_TURN_LIMIT_CONFIG_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "state",
  "turn_limit_config.json",
)
_API_TOKEN_PATH = os.environ.get(
  "CARROT_API_TOKEN_PATH",
  os.path.join(os.environ.get("CARROT_DATA_DIR", "/data/carrot"), "state", "agent_api_token"),
)
_AUTO_ISSUE_API_TOKEN = os.environ.get("CARROT_API_AUTO_ISSUE", "1").strip().lower() not in ("0", "false", "no", "off")
_MIN_API_TOKEN_LEN = 24
# Direct home/hotspot LAN only. Intentionally excludes 127.0.0.0/8 & ::1 (Tailscale Funnel
# proxies through 127.0.0.1), 10.0.0.0/8 (LTE ppp0 uses carrier NAT 10.x), and 100.64.0.0/10.
_LAN_BYPASS_NETS = (
  ipaddress.ip_network("192.168.0.0/16"),
  ipaddress.ip_network("172.16.0.0/12"),
  ipaddress.ip_network("fe80::/10"),
)
_PROXY_HEADERS = (
  "Tailscale-Funnel-Request",
  "X-Forwarded-For",
  "Forwarded",
  "X-Real-Ip",
  "X-Forwarded-Host",
  "X-Forwarded-Proto",
)
_API_TOKEN_LOCK = threading.Lock()
_TOKEN_CACHE: dict[str, object] = {"mtime": None, "size": None, "token": ""}


def _mask_api_token(tok: str) -> str:
  if not tok:
    return "-"
  if len(tok) < 12:
    return "*" * len(tok)
  return f"{tok[:4]}••••{tok[-4:]}"


def _write_api_token_atomic(tok: str) -> float:
  parent = os.path.dirname(_API_TOKEN_PATH)
  if parent:
    os.makedirs(parent, mode=0o700, exist_ok=True)
  tmp = f"{_API_TOKEN_PATH}.tmp.{os.getpid()}"
  fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
      f.write(tok + "\n")
      f.flush()
      os.fsync(f.fileno())
    os.replace(tmp, _API_TOKEN_PATH)
  except Exception:
    try:
      os.unlink(tmp)
    except OSError:
      pass
    raise
  try:
    os.chmod(_API_TOKEN_PATH, 0o600)
  except OSError:
    pass
  st = os.stat(_API_TOKEN_PATH)
  _TOKEN_CACHE.update({"mtime": st.st_mtime_ns, "size": st.st_size, "token": tok})
  return st.st_mtime


def _load_api_token() -> str:
  with _API_TOKEN_LOCK:
    try:
      st = os.stat(_API_TOKEN_PATH)
    except OSError:
      _TOKEN_CACHE.update({"mtime": None, "size": None, "token": ""})
      return ""
    if _TOKEN_CACHE["mtime"] == st.st_mtime_ns and _TOKEN_CACHE["size"] == st.st_size:
      return str(_TOKEN_CACHE["token"])
    try:
      with open(_API_TOKEN_PATH, "r", encoding="utf-8") as f:
        tok = f.read().strip()
    except OSError:
      return ""
    if len(tok) < _MIN_API_TOKEN_LEN:
      tok = ""
    _TOKEN_CACHE.update({"mtime": st.st_mtime_ns, "size": st.st_size, "token": tok})
    return tok


def _generate_and_save_api_token() -> tuple[str, float]:
  tok = secrets.token_urlsafe(32)
  with _API_TOKEN_LOCK:
    mtime = _write_api_token_atomic(tok)
  return tok, mtime


def ensure_api_token() -> tuple[str, bool, float | None]:
  existing = _load_api_token()
  if existing:
    try:
      os.chmod(_API_TOKEN_PATH, 0o600)
      mtime = os.stat(_API_TOKEN_PATH).st_mtime
    except OSError:
      mtime = None
    return existing, False, mtime
  tok, mtime = _generate_and_save_api_token()
  return tok, True, mtime


def _get_api_token_meta() -> dict[str, object]:
  tok = _load_api_token()
  mtime: float | None = None
  try:
    mtime = os.stat(_API_TOKEN_PATH).st_mtime
  except OSError:
    pass
  return {
    "configured": bool(tok),
    "length": len(tok),
    "preview": _mask_api_token(tok),
    "updated_at": round(mtime, 3) if mtime is not None else None,
    "path": _API_TOKEN_PATH,
    "auto_issue": _AUTO_ISSUE_API_TOKEN,
  }
_MODELS_DIR = os.environ.get(
  "CARROT_BIG_MODEL_DIR",
  "/data/media/0/carrot/models" if os.path.exists("/TICI") else os.path.expanduser("~/.comma/models"),
)
_JETLINK_MODEL_STATUS_PATH = os.environ.get(
  "CARROT_JETLINK_MODEL_STATUS_PATH",
  "/dev/shm/carrot-jetlink-model.json",
)
_JETLINK_STATUS_TTL_S = 3.0
_JETLINK_HASH_SUFFIX_RE = re.compile(r"\s*\([0-9a-fA-F]{6,}\)\s*$")
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_PARAMS_DIR = os.environ.get("PARAMS_ROOT", "/data/params/d")

DEFAULT_LANE_BIAS_CONFIG = {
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

LANE_BIAS_SPECS = (
  ("max_bias_cm", 5, 30, 1, "cm", 1.0, "최대 보정 범위"),
  ("tau_sec", 15, 120, 5, "초", 1.0, "보정 학습 속도"),
  ("min_speed_kph", 20, 70, 5, "km/h", 1.0, "보정 시작 최소 속도"),
  ("min_lane_prob", 50, 90, 5, "%", 1.0, "차선 인식 신뢰도 기준"),
  ("lookahead_sec", 5, 15, 1, "초", 0.1, "미리 보는 앞 시간"),
  ("single_lane_dist_cm", 140, 200, 5, "cm", 1.0, "한쪽 차선 유지 거리 (차량 중심 기준)"),
  ("single_lane_max_cm", 5, 30, 1, "cm", 1.0, "한쪽 차선 최대 보정 폭"),
)

DEFAULT_STEER_PARAMS = {
  "LateralTorqueAccelFactor": 2500,
  "CustomSteerDeltaUp": 0,
  "CustomSteerDeltaDown": 0,
  "LateralTorqueKf": 100,
  "SteerRatioRate": 100,
  "CustomSteerMax": 0,
}

STEER_SPECS = (
  ("LateralTorqueAccelFactor", 1000, 6000, 50, "", 0.001, "커브 버티는 힘 (낮을수록 강함)"),
  ("CustomSteerDeltaUp", 0, 10, 1, "", 1.0, "회전 시 핸들 감는 속도 (0=기본 3)"),
  ("CustomSteerDeltaDown", 0, 10, 1, "", 1.0, "회전 후 핸들 푸는 속도 (0=기본 7)"),
  ("LateralTorqueKf", 0, 200, 1, "", 0.01, "커브/회전 진입 선제 토크"),
  ("SteerRatioRate", 50, 150, 1, "%", 1.0, "조향비 배율"),
  ("CustomSteerMax", 0, 512, 1, "", 1.0, "최대 조향 토크 상한 (0=기본 409)"),
)

_STEER_CONTEXT_KEYS = (
  "LateralTorqueCustom",
  "LateralTorqueAccelFactor",
  "LateralTorqueKpV",
  "LateralTorqueKiV",
  "LateralTorqueFriction",
  "MaxAngleFrames",
)

DEFAULT_STEER_DELTA_CONFIG = {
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

STEER_DELTA_SPECS = (
  ("straight_delta_up", 1, 10, 1, "", 1.0, "직진 핸들 감는 속도"),
  ("straight_delta_down", 1, 10, 1, "", 1.0, "직진 핸들 푸는 속도"),
  ("turn_delta_up", 1, 10, 1, "", 1.0, "큰 회전 핸들 감는 속도"),
  ("turn_delta_down", 1, 10, 1, "", 1.0, "큰 회전 핸들 푸는 속도"),
  ("straight_angle_deg", 5, 45, 1, "°", 1.0, "직진 판정 최대 각도"),
  ("turn_angle_deg", 10, 80, 1, "°", 1.0, "큰 회전 판정 각도"),
  ("straight_torque_pct", 10, 70, 5, "%", 1.0, "직진 판정 목표 힘"),
  ("turn_torque_pct", 25, 100, 5, "%", 1.0, "큰 회전 판정 목표 힘"),
)

DEFAULT_CUTIN_CONFIG = {
  "enabled": False,
  "split_kph": 40,
  "low_sensitivity": 3,
  "high_sensitivity": 3,
  "hysteresis_kph": 3,
}

CUTIN_SPECS = (
  ("split_kph", 10, 100, 5, "km/h", 1.0, "저속 / 고속 기준 속도"),
  ("low_sensitivity", 0, 5, 1, "", 1.0, "기준 속도 이하 민감도 (0=끔)"),
  ("high_sensitivity", 0, 5, 1, "", 1.0, "기준 속도 이상 민감도 (0=끔)"),
  ("hysteresis_kph", 0, 10, 1, "km/h", 1.0, "경계 흔들림 방지 폭"),
)

DEFAULT_TURN_LIMIT_CONFIG = {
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

TURN_LIMIT_SPECS = (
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

if _REPO_ROOT not in sys.path:
  sys.path.insert(0, _REPO_ROOT)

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

_ALIASES = {"v12": "v12a"}


def normalize_params(raw) -> dict:
  src = raw if isinstance(raw, dict) else {}
  raw_mode = str(src.get("mode", DEFAULT_PARAMS["mode"])).strip().lower()
  raw_mode = _ALIASES.get(raw_mode, raw_mode)
  mode = raw_mode if raw_mode in VERSION_LABELS else DEFAULT_PARAMS["mode"]
  out = dict(PRESETS.get(mode, DEFAULT_PARAMS))
  out["mode"] = mode
  if "zero_cb" in src:
    out["zero_cb"] = bool(src["zero_cb"])
  if "feather_hold" in src:
    out["feather_hold"] = bool(src["feather_hold"])
  for key, lo, hi, *_ in PARAM_SPECS:
    if key in src and not isinstance(src[key], bool):
      try:
        out[key] = max(lo, min(hi, int(round(float(src[key])))))
      except (TypeError, ValueError):
        pass
  return out


def _read_saved() -> tuple[dict, float | None]:
  try:
    st = os.stat(_PARAMS_PATH)
    with open(_PARAMS_PATH, "r", encoding="utf-8") as f:
      return normalize_params(json.load(f)), round(st.st_mtime, 3)
  except Exception:
    return dict(DEFAULT_PARAMS), None


def _write_atomic(params: dict) -> float:
  parent = os.path.dirname(_PARAMS_PATH)
  os.makedirs(parent, exist_ok=True)
  payload = json.dumps(params, ensure_ascii=False, indent=2) + "\n"
  fd, tmp_path = tempfile.mkstemp(prefix=".creep_fix_", suffix=".tmp", dir=parent)
  try:
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
      f.write(payload)
      f.flush()
      os.fsync(f.fileno())
    os.replace(tmp_path, _PARAMS_PATH)
  finally:
    if os.path.exists(tmp_path):
      try:
        os.unlink(tmp_path)
      except OSError:
        pass
  return round(os.stat(_PARAMS_PATH).st_mtime, 3)


def _read_param_file(key: str) -> str | None:
  path = os.path.join(_PARAMS_DIR, key)
  try:
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
      val = f.read().strip()
      return val or None
  except OSError:
    return None


def _write_param_file_atomic(key: str, value: int) -> None:
  if key not in DEFAULT_STEER_PARAMS:
    raise ValueError(f"unsupported param key: {key}")
  os.makedirs(_PARAMS_DIR, exist_ok=True)
  target = os.path.join(_PARAMS_DIR, key)
  fd, tmp_path = tempfile.mkstemp(prefix=f".{key}_", suffix=".tmp", dir=_PARAMS_DIR)
  try:
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
      f.write(str(int(value)))
      f.flush()
      os.fsync(f.fileno())
    os.chmod(tmp_path, 0o644)
    os.replace(tmp_path, target)
  finally:
    if os.path.exists(tmp_path):
      try:
        os.unlink(tmp_path)
      except OSError:
        pass


def normalize_steer_params(raw, base: dict | None = None) -> dict:
  src = raw if isinstance(raw, dict) else {}
  out = dict(DEFAULT_STEER_PARAMS if base is None else base)
  for key, lo, hi, *_ in STEER_SPECS:
    if key in src and not isinstance(src[key], bool):
      try:
        v = max(lo, min(hi, int(round(float(src[key])))))
      except (TypeError, ValueError):
        continue
      # Avoid unsafe near-zero steering cap that disables torque control
      if key == "CustomSteerMax" and 0 < v < 200:
        v = 0 if v < 100 else 200
      out[key] = v
  return out


def _read_steer_params() -> dict:
  out = dict(DEFAULT_STEER_PARAMS)
  for key, lo, hi, *_ in STEER_SPECS:
    raw = _read_param_file(key)
    if raw is not None:
      try:
        v = max(lo, min(hi, int(round(float(raw)))))
        out[key] = v
      except ValueError:
        pass
  return out


def _read_steer_context() -> dict:
  return {key: _read_param_file(key) for key in _STEER_CONTEXT_KEYS}


def normalize_steer_delta_config(raw) -> dict:
  src = raw if isinstance(raw, dict) else {}
  out = dict(DEFAULT_STEER_DELTA_CONFIG)
  out["enabled"] = bool(src.get("enabled", DEFAULT_STEER_DELTA_CONFIG["enabled"]))
  for key, lo, hi, *_ in STEER_DELTA_SPECS:
    if key in src and not isinstance(src[key], bool):
      try:
        out[key] = max(lo, min(hi, int(round(float(src[key])))))
      except (TypeError, ValueError):
        pass
  if out["turn_angle_deg"] < out["straight_angle_deg"] + 5:
    out["turn_angle_deg"] = min(80, out["straight_angle_deg"] + 5)
    if out["turn_angle_deg"] <= out["straight_angle_deg"]:
      out["straight_angle_deg"] = max(5, out["turn_angle_deg"] - 5)
  if out["turn_torque_pct"] < out["straight_torque_pct"] + 5:
    out["turn_torque_pct"] = min(100, out["straight_torque_pct"] + 5)
    if out["turn_torque_pct"] <= out["straight_torque_pct"]:
      out["straight_torque_pct"] = max(10, out["turn_torque_pct"] - 5)
  return out


def normalize_cutin_config(raw) -> dict:
  src = raw if isinstance(raw, dict) else {}
  out = dict(DEFAULT_CUTIN_CONFIG)
  out["enabled"] = bool(src.get("enabled", DEFAULT_CUTIN_CONFIG["enabled"]))
  for key, lo, hi, *_ in CUTIN_SPECS:
    if key in src and not isinstance(src[key], bool):
      try:
        out[key] = max(lo, min(hi, int(round(float(src[key])))))
      except (TypeError, ValueError):
        pass
  return out


def normalize_turn_limit_config(raw) -> dict:
  src = raw if isinstance(raw, dict) else {}
  out = dict(DEFAULT_TURN_LIMIT_CONFIG)
  out["enabled"] = bool(src.get("enabled", DEFAULT_TURN_LIMIT_CONFIG["enabled"]))
  out["speed_drop_enabled"] = bool(src.get("speed_drop_enabled", DEFAULT_TURN_LIMIT_CONFIG["speed_drop_enabled"]))
  out["pre_decel_enabled"] = bool(src.get("pre_decel_enabled", DEFAULT_TURN_LIMIT_CONFIG["pre_decel_enabled"]))
  for key, lo, hi, *_ in TURN_LIMIT_SPECS:
    if key in src and not isinstance(src[key], bool):
      try:
        v = float(src[key])
        if math.isfinite(v):
          out[key] = max(lo, min(hi, int(round(v))))
      except (TypeError, ValueError):
        pass
  if out["factor_full_angle_deg"] < out["factor_start_angle_deg"] + 10:
    out["factor_full_angle_deg"] = min(200, out["factor_start_angle_deg"] + 10)
    if out["factor_full_angle_deg"] < out["factor_start_angle_deg"] + 10:
      out["factor_start_angle_deg"] = out["factor_full_angle_deg"] - 10
  return out


def _read_cutin_context() -> dict:
  return {
    "EnableRadarTracks": _read_param_file("EnableRadarTracks"),
    "EnableCornerRadar": _read_param_file("EnableCornerRadar"),
    "EnableRadarTracksResult": _read_param_file("EnableRadarTracksResult"),
  }


def normalize_lane_bias_config(raw) -> dict:
  src = raw if isinstance(raw, dict) else {}
  out = {
    "enabled": bool(src.get("enabled", DEFAULT_LANE_BIAS_CONFIG["enabled"])),
    "max_bias_cm": DEFAULT_LANE_BIAS_CONFIG["max_bias_cm"],
    "tau_sec": DEFAULT_LANE_BIAS_CONFIG["tau_sec"],
    "min_speed_kph": DEFAULT_LANE_BIAS_CONFIG["min_speed_kph"],
    "min_lane_prob": DEFAULT_LANE_BIAS_CONFIG["min_lane_prob"],
    "lookahead_sec": DEFAULT_LANE_BIAS_CONFIG["lookahead_sec"],
    "single_lane_enabled": bool(src.get("single_lane_enabled", DEFAULT_LANE_BIAS_CONFIG["single_lane_enabled"])),
    "single_lane_dist_cm": DEFAULT_LANE_BIAS_CONFIG["single_lane_dist_cm"],
    "single_lane_max_cm": DEFAULT_LANE_BIAS_CONFIG["single_lane_max_cm"],
    "model_overrides": {},
  }
  for key, lo, hi, *_ in LANE_BIAS_SPECS:
    if key in src and not isinstance(src[key], bool):
      try:
        out[key] = max(lo, min(hi, int(round(float(src[key])))))
      except (TypeError, ValueError):
        pass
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


def _read_json_file(path: str) -> tuple[dict, float | None]:
  try:
    st = os.stat(path)
    with open(path, "r", encoding="utf-8") as f:
      data = json.load(f)
      return (data if isinstance(data, dict) else {}), round(st.st_mtime, 3)
  except Exception:
    return {}, None


def _write_json_atomic(path: str, data: dict) -> float:
  parent = os.path.dirname(path)
  os.makedirs(parent, exist_ok=True)
  payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
  fd, tmp_path = tempfile.mkstemp(prefix=".grt_cfg_", suffix=".tmp", dir=parent)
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


def _detect_jetlink_model_key(
  status_path: str = _JETLINK_MODEL_STATUS_PATH,
  now: float | None = None,
) -> str | None:
  data, _ = _read_json_file(status_path)
  if not isinstance(data, dict) or not bool(data.get("active")):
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


def _detect_active_model(learned_models: dict | None = None) -> dict:
  usbgpu_raw = _read_param_file("UsbGpuActive")
  usbgpu_active = usbgpu_raw in ("1", "true", "True")
  boot_sel, _ = _read_json_file(os.path.join(_MODELS_DIR, "boot-selection.json"))
  sel = boot_sel.get("selected") if isinstance(boot_sel.get("selected"), str) else None
  internal = boot_sel.get("internal") if isinstance(boot_sel.get("internal"), str) else "cd210"
  jetlink_key = _detect_jetlink_model_key(status_path=_JETLINK_MODEL_STATUS_PATH)
  if jetlink_key:
    return {
      "key": jetlink_key,
      "source": "live_jetlink",
      "usbgpu_active": usbgpu_active,
      "jetlink_active": True,
      "selected": sel,
      "internal": internal,
    }
  if usbgpu_active and sel:
    return {
      "key": f"egpu:{sel}",
      "source": "live_egpu",
      "usbgpu_active": True,
      "jetlink_active": False,
      "selected": sel,
      "internal": internal,
    }
  if usbgpu_active:
    st, _ = _read_json_file(os.path.join(_MODELS_DIR, "state.json"))
    active = st.get("active") if isinstance(st.get("active"), dict) else {}
    mid = active.get("model_id") if isinstance(active.get("model_id"), str) else "default"
    return {
      "key": f"egpu:{mid}",
      "source": "live_egpu",
      "usbgpu_active": True,
      "jetlink_active": False,
      "selected": sel,
      "internal": internal,
    }

  # Offroad fallback: prefer most recently learned model matching selected model (or overall most recent)
  best_key = None
  best_ts = -1.0
  sel_slug = _SLUG_RE.sub("-", sel.lower()).strip("-") if sel else ""
  if isinstance(learned_models, dict):
    candidates: list[tuple[float, str]] = []
    for k, v in learned_models.items():
      if not isinstance(k, str) or not isinstance(v, dict):
        continue
      try:
        ts = float(v.get("updated_at") or 0.0)
      except (TypeError, ValueError):
        ts = 0.0
      if not math.isfinite(ts):
        ts = 0.0
      candidates.append((ts, k))
    if sel_slug:
      matched = [(ts, k) for ts, k in candidates if sel_slug in k.lower()]
      if matched:
        matched.sort(reverse=True)
        best_ts, best_key = matched[0]
    if best_key is None and sel_slug:
      # User switched boot-selection.json to a model with no learned entry yet
      return {
        "key": f"selected:{sel}",
        "source": "selected",
        "usbgpu_active": False,
        "jetlink_active": False,
        "selected": sel,
        "internal": internal,
      }
    if best_key is None and candidates:
      candidates.sort(reverse=True)
      best_ts, best_key = candidates[0]

  if best_key:
    return {
      "key": best_key,
      "source": "last_learned",
      "last_updated_at": best_ts if best_ts > 0 else None,
      "usbgpu_active": False,
      "jetlink_active": False,
      "selected": sel,
      "internal": internal,
    }
  return {
    "key": f"internal:{internal}",
    "source": "internal",
    "usbgpu_active": False,
    "jetlink_active": False,
    "selected": sel,
    "internal": internal,
  }


def _device_meta() -> dict:
  return {
    "VEgoStopping": _read_param_file("VEgoStopping"),
    "StoppingAccel": _read_param_file("StoppingAccel"),
    "PathOffset": _read_param_file("PathOffset"),
    "AdjustLaneOffset": _read_param_file("AdjustLaneOffset"),
    "UseLaneLineSpeed": _read_param_file("UseLaneLineSpeed"),
    "CarName": "configured" if os.path.exists(os.path.join(_PARAMS_DIR, "CarParamsPersistent")) else None,
  }


def _serialize_specs(specs=PARAM_SPECS) -> list[dict]:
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
    for key, lo, hi, step, unit, scale, label in specs
  ]


class CreepFixWebHandler(BaseHTTPRequestHandler):
  def log_message(self, format, *args):
    pass

  def _send_json(self, obj: dict, status: int = 200, extra_headers: dict[str, str] | None = None) -> None:
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    self.send_response(status)
    self.send_header("Content-Type", "application/json; charset=utf-8")
    self.send_header("Content-Length", str(len(body)))
    self.send_header("Cache-Control", "no-store")
    if extra_headers:
      for k, v in extra_headers.items():
        self.send_header(k, v)
    self.end_headers()
    self.wfile.write(body)

  def _send_json_bytes(self, raw: bytes, gz: bytes | None = None, status: int = 200) -> None:
    accept_enc = (self.headers.get("Accept-Encoding") or "").lower()
    use_gz = gz is not None and "gzip" in accept_enc
    body = gz if use_gz else raw
    self.send_response(status)
    self.send_header("Content-Type", "application/json; charset=utf-8")
    self.send_header("Content-Length", str(len(body)))
    self.send_header("Cache-Control", "no-store")
    if use_gz:
      self.send_header("Content-Encoding", "gzip")
      self.send_header("Vary", "Accept-Encoding")
    self.end_headers()
    self.wfile.write(body)

  def _send_file_range(self, file_path: str, content_type: str) -> None:
    try:
      file_size = os.path.getsize(file_path)
    except OSError:
      self._send_json({"ok": False, "error": "video file not found"}, status=404)
      return

    range_hdr = (self.headers.get("Range") or "").strip()
    start = 0
    end = file_size - 1
    status = 200
    if range_hdr and file_size > 0:
      m = re.match(r"^bytes=(\d*)-(\d*)$", range_hdr)
      if not m:
        self.send_response(416)
        self.send_header("Content-Range", f"bytes */{file_size}")
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        return
      s_raw, e_raw = m.group(1), m.group(2)
      if s_raw == "" and e_raw == "":
        self.send_response(416)
        self.send_header("Content-Range", f"bytes */{file_size}")
        self.end_headers()
        return
      if s_raw == "":
        suffix = int(e_raw)
        start = max(0, file_size - suffix)
        end = file_size - 1
      else:
        start = int(s_raw)
        end = int(e_raw) if e_raw != "" else file_size - 1
      if start >= file_size or start > end:
        self.send_response(416)
        self.send_header("Content-Range", f"bytes */{file_size}")
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        return
      end = min(end, file_size - 1)
      status = 206

    length = max(0, end - start + 1) if file_size > 0 else 0
    self.send_response(status)
    self.send_header("Content-Type", content_type)
    self.send_header("Accept-Ranges", "bytes")
    self.send_header("Content-Length", str(length))
    self.send_header("Cache-Control", "no-store")
    if status == 206:
      self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
    self.end_headers()

    try:
      with open(file_path, "rb") as f:
        if start > 0:
          f.seek(start)
        remaining = length
        while remaining > 0:
          chunk = f.read(min(65536, remaining))
          if not chunk:
            break
          self.wfile.write(chunk)
          remaining -= len(chunk)
    except (BrokenPipeError, ConnectionResetError):
      pass

  def _is_direct_lan_request(self) -> bool:
    for hdr in _PROXY_HEADERS:
      if self.headers.get(hdr):
        return False
    host_hdr = (self.headers.get("Host") or "").strip().lower()
    host_only = host_hdr[1:].split("]", 1)[0] if host_hdr.startswith("[") else host_hdr.split(":", 1)[0]
    if host_only.endswith(".ts.net"):
      return False
    origin_hdr = (self.headers.get("Origin") or "").strip()
    if origin_hdr:
      if urllib.parse.urlsplit(origin_hdr).netloc.lower() != host_hdr:
        return False
    raw_ip = self.client_address[0] if self.client_address else ""
    try:
      ip = ipaddress.ip_address(raw_ip)
    except ValueError:
      return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
      ip = ip.ipv4_mapped
    return any(ip in net for net in _LAN_BYPASS_NETS)

  def _require_bearer_auth(self) -> bool:
    if self._is_direct_lan_request():
      return True
    expected = _load_api_token()
    if not expected:
      self._send_json({"ok": False, "error": "api token not configured"}, status=503)
      return False
    auth = self.headers.get("Authorization", "")
    parts = auth.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
      self._send_json(
        {"ok": False, "error": "unauthorized"},
        status=401,
        extra_headers={"WWW-Authenticate": "Bearer"},
      )
      return False
    provided = parts[1].strip()
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
      self._send_json(
        {"ok": False, "error": "unauthorized"},
        status=401,
        extra_headers={"WWW-Authenticate": "Bearer"},
      )
      return False
    return True

  def _send_html(self) -> None:
    if not os.path.isfile(_WEB_HTML_PATH):
      self.send_error(404, "grt_config.html not found")
      return
    with open(_WEB_HTML_PATH, "rb") as f:
      body = f.read()
    self.send_response(200)
    self.send_header("Content-Type", "text/html; charset=utf-8")
    self.send_header("Content-Length", str(len(body)))
    self.send_header("Cache-Control", "no-store")
    self.end_headers()
    self.wfile.write(body)

  def _handle_proxy_if_matched(self) -> bool:
    parsed = agent_gateway.parse_proxy_path(self.path)
    if parsed is None:
      return False
    if not self._require_bearer_auth():
      return True
    port, upstream_path, query = parsed
    agent_gateway.proxy_http_request(
      self,
      port=port,
      upstream_path=upstream_path,
      query=query,
      self_port=self.server.server_port,
    )
    return True

  def _handle_proxy_only_method(self) -> None:
    if not self._handle_proxy_if_matched():
      if not self._require_bearer_auth():
        return
      self.send_error(404, "Not Found")

  def do_PUT(self) -> None:
    self._handle_proxy_only_method()

  def do_PATCH(self) -> None:
    self._handle_proxy_only_method()

  def do_DELETE(self) -> None:
    self._handle_proxy_only_method()

  def do_OPTIONS(self) -> None:
    self._handle_proxy_only_method()

  def do_HEAD(self) -> None:
    self._handle_proxy_only_method()

  def do_GET(self) -> None:
    if self._handle_proxy_if_matched():
      return
    parsed_url = urllib.parse.urlsplit(self.path)
    path = parsed_url.path
    if path in ("/creep_fix", "/creep_fix/"):
      self.send_response(302)
      self.send_header("Location", "/grt_config")
      self.send_header("Cache-Control", "no-store")
      self.end_headers()
      return
    if path in ("/", "/grt_config", "/grt_config/"):
      self._send_html()
      return
    if path in ("/api/ports", "/api/tunnel"):
      if not self._require_bearer_auth():
        return
      if path == "/api/ports":
        ports = agent_gateway.list_listening_ports(self_port=self.server.server_port)
        self._send_json({"ok": True, "self_port": self.server.server_port, "ports": ports})
        return
      qs = urllib.parse.parse_qs(parsed_url.query)
      raw_port = (qs.get("port") or [""])[0].strip()
      if not raw_port.isdigit():
        self._send_json({"ok": False, "error": "valid port query param required"}, status=400)
        return
      agent_gateway.tunnel_tcp_socket(self, port=int(raw_port), self_port=self.server.server_port)
      return
    if path.startswith("/api/") and not self._require_bearer_auth():
      return
    if path == "/api/creep_fix":
      saved, mtime = _read_saved()
      self._send_json({
        "ok": True,
        "params": saved,
        "defaults": DEFAULT_PARAMS,
        "presets": PRESETS,
        "labels": VERSION_LABELS,
        "specs": _serialize_specs(PARAM_SPECS),
        "path": _PARAMS_PATH,
        "updated_at": mtime,
        "device": _device_meta(),
        "server_ts": round(time.time(), 3),
      })
      return
    if path == "/api/lane_bias":
      raw_cfg, mtime = _read_json_file(_LANE_BIAS_CONFIG_PATH)
      cfg = normalize_lane_bias_config(raw_cfg) if mtime is not None else dict(DEFAULT_LANE_BIAS_CONFIG)
      raw_state, st_mtime = _read_json_file(_LANE_BIAS_STATE_PATH)
      models = raw_state.get("models") if isinstance(raw_state.get("models"), dict) else {}
      self._send_json({
        "ok": True,
        "config": cfg,
        "defaults": DEFAULT_LANE_BIAS_CONFIG,
        "specs": _serialize_specs(LANE_BIAS_SPECS),
        "config_path": _LANE_BIAS_CONFIG_PATH,
        "state_path": _LANE_BIAS_STATE_PATH,
        "updated_at": mtime,
        "state_updated_at": st_mtime,
        "active_model": _detect_active_model(models),
        "learned_models": models,
        "device": _device_meta(),
        "server_ts": round(time.time(), 3),
      })
      return
    if path == "/api/steer":
      self._send_json({
        "ok": True,
        "params": _read_steer_params(),
        "defaults": DEFAULT_STEER_PARAMS,
        "specs": _serialize_specs(STEER_SPECS),
        "context": _read_steer_context(),
        "params_dir": _PARAMS_DIR,
        "server_ts": round(time.time(), 3),
      })
      return
    if path == "/api/steer_delta":
      raw_cfg, mtime = _read_json_file(_STEER_DELTA_CONFIG_PATH)
      cfg = normalize_steer_delta_config(raw_cfg) if mtime is not None else dict(DEFAULT_STEER_DELTA_CONFIG)
      self._send_json({
        "ok": True,
        "config": cfg,
        "defaults": DEFAULT_STEER_DELTA_CONFIG,
        "specs": _serialize_specs(STEER_DELTA_SPECS),
        "config_path": _STEER_DELTA_CONFIG_PATH,
        "updated_at": mtime,
        "server_ts": round(time.time(), 3),
      })
      return
    if path == "/api/cutin":
      raw_cfg, mtime = _read_json_file(_CUTIN_CONFIG_PATH)
      cfg = normalize_cutin_config(raw_cfg) if mtime is not None else dict(DEFAULT_CUTIN_CONFIG)
      self._send_json({
        "ok": True,
        "config": cfg,
        "defaults": DEFAULT_CUTIN_CONFIG,
        "specs": _serialize_specs(CUTIN_SPECS),
        "context": _read_cutin_context(),
        "config_path": _CUTIN_CONFIG_PATH,
        "updated_at": mtime,
        "server_ts": round(time.time(), 3),
      })
      return
    if path == "/api/turn_limit":
      raw_cfg, mtime = _read_json_file(_TURN_LIMIT_CONFIG_PATH)
      cfg = normalize_turn_limit_config(raw_cfg) if mtime is not None else dict(DEFAULT_TURN_LIMIT_CONFIG)
      self._send_json({
        "ok": True,
        "config": cfg,
        "defaults": DEFAULT_TURN_LIMIT_CONFIG,
        "specs": _serialize_specs(TURN_LIMIT_SPECS),
        "config_path": _TURN_LIMIT_CONFIG_PATH,
        "updated_at": mtime,
        "server_ts": round(time.time(), 3),
      })
      return
    if path == "/api/bt_joystick":
      try:
        self._send_json(_BT_JOYSTICK.get_status())
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc) or exc.__class__.__name__}, status=500)
      return
    if path == "/api/tailscale":
      self._send_json({"ok": True, **_TAILSCALE.get_status()})
      return
    if path == "/api/wifi_metered":
      try:
        self._send_json({"ok": True, **wifi_metered.get_state()})
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
      return
    if path == "/api/agent_token":
      self._send_json({"ok": True, **_get_api_token_meta()})
      return
    if path == "/api/agent_token/reveal":
      tok = _load_api_token()
      if not tok:
        self._send_json({"ok": False, "error": "api token not configured"}, status=503)
        return
      self._send_json({"ok": True, "token": tok, **_get_api_token_meta()})
      return
    if path == "/api/sound":
      try:
        self._send_json({"ok": True, **sound_preview.get_sound_state()})
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
      return
    if path == "/api/cellular":
      try:
        self._send_json({"ok": True, **cellular_status.get_cellular_state()})
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
      return
    if path == "/jetson_admin":
      self.send_response(302)
      self.send_header("Location", "/jetson_admin/")
      self.end_headers()
      return
    if path.startswith("/jetson_admin/"):
      sub = path[len("/jetson_admin"):] or "/"
      if sub.startswith("/api/") and sub != "/api/health" and not self._require_bearer_auth():
        return
      status, ctype, data = jetson_admin_bridge.proxy_jetson_admin(
        "GET", sub, parsed_url.query, is_direct_lan=self._is_direct_lan_request(),
      )
      self.send_response(status)
      self.send_header("Content-Type", ctype)
      self.send_header("Content-Length", str(len(data)))
      self.send_header("Cache-Control", "no-store")
      self.end_headers()
      self.wfile.write(data)
      return
    if path == "/api/jetson/status":
      qs = urllib.parse.parse_qs(parsed_url.query)
      check_admin = (qs.get("check_admin") or ["1"])[0] != "0"
      self._send_json(jetson_admin_bridge.get_status(check_admin=check_admin))
      return
    if path == "/api/reality_view/snapshot":
      qs = urllib.parse.parse_qs(parsed_url.query)
      wake = (qs.get("wake") or ["0"])[0] == "1"
      if wake:
        reality_view.touch_reality_view_demand()
        prev = reality_view.read_reality_view_snapshot()
        prev_seq = prev.get("seq") if isinstance(prev, dict) else None
        deadline = time.monotonic() + 0.14
        while time.monotonic() < deadline:
          cur = reality_view.read_reality_view_snapshot()
          if isinstance(cur, dict) and cur.get("seq") != prev_seq:
            prev = cur
            break
          time.sleep(0.02)
        snap = prev
      else:
        snap = reality_view.read_reality_view_snapshot()
      if snap is None:
        self._send_json({
          "ok": True,
          "ver": reality_view.RV_VERSION,
          "rv_port": reality_view.RV_UDP_PORT,
          "jetson": False,
          "scene": None,
        })
      else:
        self._send_json({"ok": True, "ver": reality_view.RV_VERSION, "rv_port": reality_view.RV_UDP_PORT, "scene": snap})
      return
    if path == "/api/reality_view/stream":
      qs = urllib.parse.parse_qs(parsed_url.query)
      try:
        hz = max(1, min(reality_view.RV_MAX_HZ, int((qs.get("hz") or ["20"])[0])))
      except ValueError:
        hz = reality_view.RV_DEFAULT_HZ
      interval = 1.0 / hz
      self.send_response(200)
      self.send_header("Content-Type", "text/event-stream; charset=utf-8")
      self.send_header("Cache-Control", "no-cache, no-store")
      self.send_header("Connection", "keep-alive")
      self.send_header("X-Accel-Buffering", "no")
      self.end_headers()
      last_seq = None
      last_touch = 0.0
      try:
        while True:
          now = time.monotonic()
          if now - last_touch >= 1.0:
            reality_view.touch_reality_view_demand()
            last_touch = now
          snap = reality_view.read_reality_view_snapshot()
          if isinstance(snap, dict) and snap.get("seq") != last_seq:
            last_seq = snap.get("seq")
            msg = f"data: {json.dumps(snap, separators=(',', ':'), ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(msg)
            self.wfile.flush()
          time.sleep(interval)
      except (BrokenPipeError, ConnectionResetError, OSError):
        pass
      return
    if path == "/api/jetson/ssh/setup_json":
      qs = urllib.parse.parse_qs(parsed_url.query)
      source = (qs.get("source") or ["generated"])[0]
      hostname = (qs.get("hostname") or [""])[0]
      status, result = jetson_admin_bridge.build_setup_json_bytes(source=source, hostname=hostname)
      if status != 200:
        self._send_json(result, status=status)
        return
      body = result
      self.send_response(200)
      self.send_header("Content-Type", "application/json; charset=utf-8")
      self.send_header("Content-Disposition", 'attachment; filename="setup.json"')
      self.send_header("Content-Length", str(len(body)))
      self.send_header("Cache-Control", "no-store")
      self.end_headers()
      self.wfile.write(body)
      return
    if path == "/api/sms":
      try:
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        refresh = (qs.get("refresh") or ["1"])[0] != "0"
        self._send_json({"ok": True, **sms_manager.get_sms_state(refresh_modem=refresh)})
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
      return
    if path == "/api/trajectory/segments":
      try:
        qs = urllib.parse.parse_qs(parsed_url.query)
        raw_limit = (qs.get("limit") or ["3000"])[0]
        try:
          limit = max(1, min(5000, int(raw_limit)))
        except ValueError:
          limit = 3000
        raw, gz = trajectory_compare.list_segments_encoded(limit=limit)
        self._send_json_bytes(raw, gz, status=200)
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
      return
    if path == "/api/trajectory/thumb":
      qs = urllib.parse.parse_qs(parsed_url.query)
      seg = (qs.get("name") or [""])[0].strip()
      if not seg:
        self._send_json({"ok": False, "error": "세그먼트 이름(name)이 필요합니다."}, status=400)
        return
      try:
        jpg_path = trajectory_compare.ensure_thumbnail_jpg(seg)
        with open(jpg_path, "rb") as f:
          data = f.read()
      except ValueError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=400)
        return
      except FileNotFoundError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=404)
        return
      except RuntimeError as exc:
        msg = str(exc)
        status = 409 if "녹화 중" in msg else 500
        self._send_json({"ok": False, "error": msg}, status=status)
        return
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self.send_response(200)
      self.send_header("Content-Type", "image/jpeg")
      self.send_header("Content-Length", str(len(data)))
      self.send_header("Cache-Control", "private, max-age=86400")
      self.end_headers()
      self.wfile.write(data)
      return
    if path == "/api/trajectory/segment":
      qs = urllib.parse.parse_qs(parsed_url.query)
      seg = (qs.get("name") or [""])[0].strip()
      if not seg:
        self._send_json({"ok": False, "error": "세그먼트 이름(name)이 필요합니다."}, status=400)
        return
      try:
        raw, gz = trajectory_compare.load_trajectory_segment_encoded(seg)
      except ValueError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=400)
        return
      except FileNotFoundError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=404)
        return
      except RuntimeError as exc:
        msg = str(exc)
        status = 409 if "녹화 중" in msg else 500
        self._send_json({"ok": False, "error": msg}, status=status)
        return
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json_bytes(raw, gz, status=200)
      return
    if path == "/api/trajectory/video":
      qs = urllib.parse.parse_qs(parsed_url.query)
      seg = (qs.get("name") or [""])[0].strip()
      if not seg:
        self._send_json({"ok": False, "error": "세그먼트 이름(name)이 필요합니다."}, status=400)
        return
      try:
        mp4_path = trajectory_compare.ensure_video_mp4(seg)
      except ValueError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=400)
        return
      except FileNotFoundError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=404)
        return
      except RuntimeError as exc:
        msg = str(exc)
        status = 409 if "녹화 중" in msg else 500
        self._send_json({"ok": False, "error": msg}, status=status)
        return
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_file_range(mp4_path, "video/mp4")
      return
    if path.startswith("/api/sound/file/"):
      fname = urllib.parse.unquote(path[len("/api/sound/file/"):])
      wav_path = sound_preview.resolve_wav_path(fname)
      if not wav_path:
        self._send_json({"ok": False, "error": "sound file not found"}, status=404)
        return
      try:
        with open(wav_path, "rb") as f:
          data = f.read()
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self.send_response(200)
      self.send_header("Content-Type", "audio/wav")
      self.send_header("Content-Length", str(len(data)))
      self.send_header("Cache-Control", "no-store")
      self.end_headers()
      self.wfile.write(data)
      return
    self.send_error(404, "Not Found")

  def _read_json_body(self) -> dict | None:
    try:
      length = int(self.headers.get("Content-Length", "0"))
    except ValueError:
      self._send_json({"ok": False, "error": "invalid content-length"}, status=400)
      return None
    if length < 0 or length > 65536:
      self._send_json({"ok": False, "error": "payload too large"}, status=400)
      return None
    if length == 0:
      return {}
    try:
      raw_body = self.rfile.read(length).decode("utf-8")
      body = json.loads(raw_body)
    except Exception:
      self._send_json({"ok": False, "error": "invalid json"}, status=400)
      return None
    if not isinstance(body, dict):
      self._send_json({"ok": False, "error": "json object required"}, status=400)
      return None
    return body

  def do_POST(self) -> None:
    if self._handle_proxy_if_matched():
      return
    path = urllib.parse.urlsplit(self.path).path
    if path == "/api/pairing/exchange":
      body = self._read_json_body()
      if body is None:
        return
      client_ip = str(self.client_address[0]) if self.client_address else "unknown"
      status, payload = pairing_manager.exchange_pairing_code(body.get("code"), client_ip=client_ip)
      self._send_json(payload, status=status)
      return
    if path == "/api/exec":
      if not self._require_bearer_auth():
        return
      body = self._read_json_body()
      if body is None:
        return
      status, payload = agent_gateway.exec_command(body)
      self._send_json(payload, status=status)
      return
    if not self._require_bearer_auth():
      return
    if path == "/api/creep_fix/reset":
      params = normalize_params(DEFAULT_PARAMS)
      try:
        mtime = _write_atomic(params)
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": True, "params": params, "path": _PARAMS_PATH, "updated_at": mtime})
      return

    if path == "/api/creep_fix":
      body = self._read_json_body()
      if body is None:
        return
      params = normalize_params(body)
      try:
        mtime = _write_atomic(params)
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": True, "params": params, "path": _PARAMS_PATH, "updated_at": mtime})
      return

    if path == "/api/lane_bias/reset":
      cfg = normalize_lane_bias_config(DEFAULT_LANE_BIAS_CONFIG)
      try:
        mtime = _write_json_atomic(_LANE_BIAS_CONFIG_PATH, cfg)
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": True, "config": cfg, "config_path": _LANE_BIAS_CONFIG_PATH, "updated_at": mtime})
      return

    if path == "/api/lane_bias/clear":
      body = self._read_json_body()
      if body is None:
        return
      target_model = body.get("model")
      raw_state, _ = _read_json_file(_LANE_BIAS_STATE_PATH)
      models = dict(raw_state.get("models")) if isinstance(raw_state.get("models"), dict) else {}
      if isinstance(target_model, str) and target_model:
        models.pop(target_model, None)
      else:
        models = {}
      try:
        mtime = _write_json_atomic(_LANE_BIAS_STATE_PATH, {"models": models})
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": True, "learned_models": models, "state_updated_at": mtime})
      return

    if path == "/api/lane_bias":
      body = self._read_json_body()
      if body is None:
        return
      cfg = normalize_lane_bias_config(body)
      try:
        mtime = _write_json_atomic(_LANE_BIAS_CONFIG_PATH, cfg)
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": True, "config": cfg, "config_path": _LANE_BIAS_CONFIG_PATH, "updated_at": mtime})
      return

    if path == "/api/steer/reset":
      params = dict(DEFAULT_STEER_PARAMS)
      try:
        for key, val in params.items():
          _write_param_file_atomic(key, val)
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": True, "params": params, "context": _read_steer_context(), "params_dir": _PARAMS_DIR})
      return

    if path == "/api/steer":
      body = self._read_json_body()
      if body is None:
        return
      current = _read_steer_params()
      params = normalize_steer_params(body, base=current)
      try:
        for key, val in params.items():
          _write_param_file_atomic(key, val)
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": True, "params": params, "context": _read_steer_context(), "params_dir": _PARAMS_DIR})
      return

    if path == "/api/steer_delta/reset":
      cfg = dict(DEFAULT_STEER_DELTA_CONFIG)
      try:
        mtime = _write_json_atomic(_STEER_DELTA_CONFIG_PATH, cfg)
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": True, "config": cfg, "config_path": _STEER_DELTA_CONFIG_PATH, "updated_at": mtime})
      return

    if path == "/api/steer_delta":
      body = self._read_json_body()
      if body is None:
        return
      cfg = normalize_steer_delta_config(body)
      try:
        mtime = _write_json_atomic(_STEER_DELTA_CONFIG_PATH, cfg)
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": True, "config": cfg, "config_path": _STEER_DELTA_CONFIG_PATH, "updated_at": mtime})
      return

    if path == "/api/cutin/reset":
      cfg = dict(DEFAULT_CUTIN_CONFIG)
      try:
        mtime = _write_json_atomic(_CUTIN_CONFIG_PATH, cfg)
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": True, "config": cfg, "context": _read_cutin_context(), "config_path": _CUTIN_CONFIG_PATH, "updated_at": mtime})
      return

    if path == "/api/cutin":
      body = self._read_json_body()
      if body is None:
        return
      cfg = normalize_cutin_config(body)
      try:
        mtime = _write_json_atomic(_CUTIN_CONFIG_PATH, cfg)
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": True, "config": cfg, "context": _read_cutin_context(), "config_path": _CUTIN_CONFIG_PATH, "updated_at": mtime})
      return

    if path == "/api/turn_limit/reset":
      cfg = dict(DEFAULT_TURN_LIMIT_CONFIG)
      try:
        mtime = _write_json_atomic(_TURN_LIMIT_CONFIG_PATH, cfg)
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": True, "config": cfg, "config_path": _TURN_LIMIT_CONFIG_PATH, "updated_at": mtime})
      return

    if path == "/api/turn_limit":
      body = self._read_json_body()
      if body is None:
        return
      cfg = normalize_turn_limit_config(body)
      try:
        mtime = _write_json_atomic(_TURN_LIMIT_CONFIG_PATH, cfg)
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": True, "config": cfg, "config_path": _TURN_LIMIT_CONFIG_PATH, "updated_at": mtime})
      return

    if path == "/api/bt_joystick/config":
      body = self._read_json_body()
      if body is None:
        return
      try:
        cfg, mtime = _BT_JOYSTICK.save_config(body)
        self._send_json({"ok": True, "config": cfg, "updated_at": mtime})
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc) or exc.__class__.__name__}, status=500)
      return

    if path == "/api/bt_joystick/reset":
      try:
        cfg, mtime = _BT_JOYSTICK.reset_config()
        self._send_json({"ok": True, "config": cfg, "updated_at": mtime})
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc) or exc.__class__.__name__}, status=500)
      return

    if path == "/api/bt_joystick/mode":
      body = self._read_json_body()
      if body is None:
        return
      try:
        res = _BT_JOYSTICK.set_joystick_mode(bool(body.get("enabled", False)))
        self._send_json({"ok": True, **res})
      except RuntimeError as exc:
        self._send_json({"ok": False, "error": str(exc) or exc.__class__.__name__}, status=409)
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc) or exc.__class__.__name__}, status=500)
      return

    if path == "/api/bt_joystick/scan":
      try:
        self._send_json(_BT_JOYSTICK.start_scan())
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc) or exc.__class__.__name__}, status=500)
      return

    if path == "/api/bt_joystick/pair":
      body = self._read_json_body()
      if body is None:
        return
      try:
        self._send_json(_BT_JOYSTICK.pair_and_connect(str(body.get("address", ""))))
      except ValueError as exc:
        self._send_json({"ok": False, "error": str(exc) or exc.__class__.__name__}, status=400)
      except RuntimeError as exc:
        self._send_json({"ok": False, "error": str(exc) or exc.__class__.__name__}, status=409)
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc) or exc.__class__.__name__}, status=500)
      return

    if path == "/api/bt_joystick/remote_session":
      if not self._require_bearer_auth():
        return
      body = self._read_json_body()
      if body is None:
        return
      client_ip = str(self.client_address[0]) if self.client_address else ""
      try:
        self._send_json(_BT_JOYSTICK.create_remote_session(client_ip, body))
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc) or exc.__class__.__name__}, status=500)
      return

    if path == "/api/bt_joystick/camera":
      body = self._read_json_body()
      if body is not None:
        _BT_JOYSTICK.serve_camera(self, body)
      return

    if path == "/api/bt_joystick/remote_input":
      if not self._require_bearer_auth():
        return
      body = self._read_json_body()
      if body is None:
        return
      client_ip = str(self.client_address[0]) if self.client_address else ""
      try:
        status, payload = _BT_JOYSTICK.handle_remote_input(client_ip, body)
        self._send_json(payload, status=status)
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc) or exc.__class__.__name__}, status=500)
      return

    if path == "/api/bt_joystick/action":
      body = self._read_json_body()
      if body is None:
        return
      try:
        self._send_json(_BT_JOYSTICK.device_action(str(body.get("address", "")), str(body.get("action", ""))))
      except ValueError as exc:
        self._send_json({"ok": False, "error": str(exc) or exc.__class__.__name__}, status=400)
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc) or exc.__class__.__name__}, status=500)
      return

    if path == "/api/tailscale/install":
      ok, msg = _TAILSCALE.start_install()
      self._send_json({"ok": ok, "notice": msg, **_TAILSCALE.get_status()}, status=200 if ok else 409)
      return

    if path == "/api/tailscale/up":
      body = self._read_json_body()
      if body is None:
        return
      ok, msg = _TAILSCALE.start_up(body)
      status = 200 if ok else (409 if "진행 중" in msg else 400)
      self._send_json({"ok": ok, "notice": msg, **_TAILSCALE.get_status()}, status=status)
      return

    if path == "/api/tailscale/down":
      ok, msg = _TAILSCALE.down()
      self._send_json({"ok": ok, "notice": msg, **_TAILSCALE.get_status()}, status=200 if ok else 500)
      return

    if path == "/api/tailscale/logout":
      ok, msg = _TAILSCALE.logout()
      self._send_json({"ok": ok, "notice": msg, **_TAILSCALE.get_status()}, status=200 if ok else 500)
      return

    if path == "/api/tailscale/funnel":
      body = self._read_json_body()
      if body is None:
        return
      if not isinstance(body.get("enabled"), bool):
        self._send_json({"ok": False, "error": "enabled boolean required"}, status=400)
        return
      ok, msg = _TAILSCALE.set_funnel(body["enabled"])
      status = 200 if ok else 400
      self._send_json({"ok": ok, "notice": msg, **_TAILSCALE.get_status()}, status=status)
      return

    if path == "/api/wifi_metered":
      body = self._read_json_body()
      if body is None:
        return
      try:
        if "gsm_metered" in body:
          if not isinstance(body.get("gsm_metered"), bool):
            self._send_json({"ok": False, "error": "gsm_metered boolean required"}, status=400)
            return
          ok, msg, state = wifi_metered.set_gsm_metered(body["gsm_metered"])
        elif "mode" in body:
          ok, msg, state = wifi_metered.set_wifi_mode(body.get("uuid", ""), body.get("mode", ""))
        else:
          if not isinstance(body.get("metered"), bool):
            self._send_json({"ok": False, "error": "mode or metered boolean required"}, status=400)
            return
          ok, msg, state = wifi_metered.set_wifi_metered(body.get("uuid", ""), body["metered"])
      except Exception as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": ok, "notice": msg, **state}, status=200 if ok else 400)
      return

    if path == "/api/agent_token/rotate":
      try:
        tok, _mtime = _generate_and_save_api_token()
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": True, "rotated": True, "token": tok, **_get_api_token_meta()})
      return

    if path == "/api/sound":
      body = self._read_json_body()
      if body is None:
        return
      try:
        ok, msg, state = sound_preview.update_sound_params(body)
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": ok, "notice": msg, **state}, status=200 if ok else 400)
      return

    if path == "/api/sound/play":
      body = self._read_json_body()
      if body is None:
        return
      status, payload = sound_preview.play_on_device(body)
      self._send_json(payload, status=status)
      return

    if path == "/api/sound/stop":
      sound_preview.stop_playback()
      self._send_json({"ok": True})
      return

    if path == "/api/cellular/config":
      body = self._read_json_body()
      if body is None:
        return
      try:
        ok, msg, state = cellular_status.update_cellular_config(body)
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": ok, "notice": msg, **state}, status=200 if ok else 400)
      return

    if path == "/api/cellular/reset":
      body = self._read_json_body()
      if body is None:
        return
      scope = str(body.get("scope") or "cycle")
      try:
        ok, msg, state = cellular_status.reset_cellular_usage(scope)
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": ok, "notice": msg, **state}, status=200 if ok else 400)
      return

    if path == "/api/sms/send":
      body = self._read_json_body()
      if body is None:
        return
      status, payload = sms_manager.send_sms(body)
      self._send_json(payload, status=status)
      return

    if path == "/api/sms/delete":
      body = self._read_json_body()
      if body is None:
        return
      try:
        ok, msg, state = sms_manager.delete_sms(body)
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": ok, "notice": msg, **state}, status=200 if ok else 400)
      return

    if path == "/api/jetson/ssh/generate":
      body = self._read_json_body()
      if body is None:
        return
      status, payload = jetson_admin_bridge.generate_ssh_key(overwrite=bool(body.get("overwrite", False)))
      self._send_json(payload, status=status)
      return

    if path == "/api/jetson/ssh/use_public_key":
      body = self._read_json_body()
      if body is None:
        return
      status, payload = jetson_admin_bridge.save_custom_public_key(str(body.get("public_key") or ""))
      self._send_json(payload, status=status)
      return

    if path == "/api/jetson/ssh/test":
      body = self._read_json_body()
      if body is None:
        return
      status, payload = jetson_admin_bridge.test_ssh_connection(str(body.get("ip") or ""))
      self._send_json(payload, status=status)
      return

    if path == "/api/jetson/admin/deploy":
      body = self._read_json_body()
      if body is None:
        return
      status, payload = jetson_admin_bridge.deploy_admin_to_jetson(str(body.get("ip") or ""))
      self._send_json(payload, status=status)
      return

    if path.startswith("/jetson_admin/"):
      sub = path[len("/jetson_admin"):] or "/"
      try:
        length = int(self.headers.get("Content-Length", "0"))
      except ValueError:
        self._send_json({"ok": False, "error": "invalid Content-Length"}, status=400)
        return
      if length < 0 or length > 16 * 1024:
        self._send_json({"ok": False, "error": "request body too large"}, status=413)
        return
      raw_body = self.rfile.read(length) if length > 0 else b""
      status, ctype, data = jetson_admin_bridge.proxy_jetson_admin(
        "POST", sub, "", raw_body, is_direct_lan=self._is_direct_lan_request(),
      )
      self.send_response(status)
      self.send_header("Content-Type", ctype)
      self.send_header("Content-Length", str(len(data)))
      self.send_header("Cache-Control", "no-store")
      self.end_headers()
      self.wfile.write(data)
      return

    if path == "/api/jetson/auto_deploy":
      body = self._read_json_body()
      if body is None:
        return
      if "enabled" in body:
        status, payload = jetson_admin_bridge.set_auto_deploy_enabled(bool(body.get("enabled")))
        self._send_json(payload, status=status)
        return
      if body.get("trigger_now"):
        self._send_json({"ok": True, "auto_deploy": jetson_admin_bridge.trigger_auto_deploy_now()})
        return
      self._send_json({"ok": True, "auto_deploy": jetson_admin_bridge.get_auto_deploy_state()})
      return

    self.send_error(404, "Not Found")


def main() -> None:
  parser = argparse.ArgumentParser(description="Standalone Hyundai creep_fix tuning web server")
  parser.add_argument("--host", default="0.0.0.0")
  parser.add_argument("--port", type=int, default=7001)
  args = parser.parse_args()

  if _AUTO_ISSUE_API_TOKEN:
    try:
      tok, created, _ = ensure_api_token()
      state_label = "created" if created else "existing"
      print(f"[grt_config] api token {state_label}: {_API_TOKEN_PATH} (len={len(tok)})", flush=True)
    except OSError as exc:
      print(f"[grt_config] WARNING: failed to auto-issue api token: {exc}", flush=True)

  cellular_status.start_background_sampler(30.0)
  jetson_admin_bridge.start_auto_deploy_watcher(12.0)
  lan_joy_ok = _BT_JOYSTICK.start_lan_server()
  print(f"[grt_config] lan_joystick udp server: {'listening' if lan_joy_ok else 'bind failed'}", flush=True)
  ts_proxy = tailscale_web_proxy.start_background_proxy(target_port=7000, self_port=args.port)
  funnel_proxy = tailscale_web_proxy.start_background_funnel_proxy(listen_port=7002, target_port=7000, self_port=args.port)
  server = ThreadingHTTPServer((args.host, args.port), CreepFixWebHandler)
  print(f"[grt_config] serving {_WEB_HTML_PATH} on {args.host}:{args.port}", flush=True)
  try:
    server.serve_forever()
  except KeyboardInterrupt:
    pass
  finally:
    jetson_admin_bridge.stop_auto_deploy_watcher()
    _BT_JOYSTICK.stop_lan_server()
    server.server_close()
    if funnel_proxy is not None:
      funnel_proxy.stop()
    if ts_proxy is not None:
      ts_proxy.stop()


if __name__ == "__main__":
  main()
