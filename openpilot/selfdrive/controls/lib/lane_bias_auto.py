"""Per-model slow-learning straightaway lane-center DC offset bias correction."""

from __future__ import annotations

import json
import os
import tempfile
import time
import numpy as np

from openpilot.cereal import log
from openpilot.common.realtime import DT_MDL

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

DEFAULT_CONFIG = {
  "enabled": False,
  "max_bias_cm": 20,
  "tau_sec": 45,
  "min_speed_kph": 35,
  "min_lane_prob": 70,
  "lookahead_sec": 8,
  "model_overrides": {},
}

CONFIG_SPECS = (
  ("max_bias_cm", 5, 30, 1, "cm", 1.0, "최대 보정 범위"),
  ("tau_sec", 15, 120, 5, "초", 1.0, "보정 학습 속도"),
  ("min_speed_kph", 20, 70, 5, "km/h", 1.0, "보정 시작 최소 속도"),
  ("min_lane_prob", 50, 90, 5, "%", 1.0, "차선 인식 신뢰도 기준"),
  ("lookahead_sec", 5, 15, 1, "초", 0.1, "미리 보는 앞 시간"),
)

_RELOAD_FRAMES = max(1, int(round(1.0 / DT_MDL)))
_SAVE_INTERVAL_SEC = 30.0
_SAVE_MIN_DELTA_M = 0.005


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


def detect_active_model_key(params=None, models_dir: str = MODELS_DIR) -> str:
  """Identify the currently active driving model (eGPU vs internal) without capnp changes."""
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
    self._last_save_t = -_SAVE_INTERVAL_SEC
    self._reload_config(force=True)
    self._reload_state(force=True)
    self._refresh_model_key()

  def _reload_config(self, force: bool = False) -> None:
    try:
      mtime = os.stat(CONFIG_PATH).st_mtime_ns
    except OSError:
      mtime = -1
    if not force and mtime == self._cfg_mtime_ns:
      return
    self._cfg_mtime_ns = mtime
    self.cfg = normalize_config(_read_json(CONFIG_PATH)) if mtime > 0 else dict(DEFAULT_CONFIG)

  def _reload_state(self, force: bool = False) -> None:
    try:
      mtime = os.stat(STATE_PATH).st_mtime_ns
    except OSError:
      mtime = -1
    if not force and mtime == self._state_mtime_ns:
      return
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

  def _refresh_model_key(self) -> None:
    key = detect_active_model_key(self.params)
    if key != self.model_key:
      self.model_key = key
      entry = self.models.get(key)
      self.current_bias = float(entry["bias"]) if entry else 0.0
      self._saved_bias = self.current_bias

  def _maybe_persist(self, now: float, samples: int) -> None:
    if (now - self._last_save_t) < _SAVE_INTERVAL_SEC:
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
    now: float | None = None,
  ) -> float:
    """Return lateral path offset bias in meters (0.0 when disabled)."""
    self.frame += 1
    if self.frame % _RELOAD_FRAMES == 0:
      self._reload_config()
      self._reload_state()
      self._refresh_model_key()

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

    straight_ok = (
      bool(model_valid)
      and raw_model_y is not None
      and speed_kph >= float(self.cfg["min_speed_kph"])
      and l_prob >= min_prob
      and r_prob >= min_prob
      and 2.8 <= lane_width <= 3.8
      and abs(float(curvature)) < 0.002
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
          self.models[self.model_key] = {
            "bias": round(self.current_bias, 4),
            "samples": samples,
            "updated_at": entry.get("updated_at"),
          }
          self._maybe_persist(time.monotonic() if now is None else now, samples)

    return float(np.clip(self.current_bias, -max_bias_m, max_bias_m))
