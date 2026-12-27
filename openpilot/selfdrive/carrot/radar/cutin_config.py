"""Speed-split live configuration for dPath CUT-IN sensitivity (0=off, 1..5)."""

from __future__ import annotations

import json
import os
import time

CONFIG_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "state",
  "cutin_config.json",
)
DEFAULT_SENSITIVITY = 3
RELOAD_INTERVAL_S = 1.0

DEFAULT_CONFIG = {
  "enabled": False,
  "split_kph": 40,
  "low_sensitivity": 3,
  "high_sensitivity": 3,
  "hysteresis_kph": 3,
}

CONFIG_SPECS = (
  ("split_kph", 10, 100, 5, "km/h", 1.0, "저속 / 고속 기준 속도"),
  ("low_sensitivity", 0, 5, 1, "", 1.0, "기준 속도 이하 민감도 (0=끔)"),
  ("high_sensitivity", 0, 5, 1, "", 1.0, "기준 속도 이상 민감도 (0=끔)"),
  ("hysteresis_kph", 0, 10, 1, "km/h", 1.0, "경계 흔들림 방지 폭"),
)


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
  return out


def _read_config_file() -> dict:
  try:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
      return normalize_config(json.load(f))
  except Exception:
    return dict(DEFAULT_CONFIG)


class CutInSensitivitySelector:
  """Selects cut-in sensitivity (0..5) by ego speed with hysteresis and 1s live reload."""

  def __init__(self) -> None:
    self._last_check_t = -RELOAD_INTERVAL_S
    self._last_mtime_ns: int | None = None
    self._cfg = dict(DEFAULT_CONFIG)
    self._is_high = False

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
      self._cfg = _read_config_file() if mtime_ns > 0 else dict(DEFAULT_CONFIG)

  def resolve(self, speed_kph: float, now: float | None = None) -> int:
    self._maybe_reload(time.monotonic() if now is None else now)
    if not self._cfg["enabled"]:
      self._is_high = False
      return DEFAULT_SENSITIVITY

    split = float(self._cfg["split_kph"])
    hyst = float(self._cfg["hysteresis_kph"])
    spd = float(speed_kph)
    if not self._is_high and spd >= split + hyst:
      self._is_high = True
    elif self._is_high and spd <= split - hyst:
      self._is_high = False
    return int(self._cfg["high_sensitivity"] if self._is_high else self._cfg["low_sensitivity"])
