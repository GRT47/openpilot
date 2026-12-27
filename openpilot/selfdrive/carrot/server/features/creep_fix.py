"""Carrot Web live tuning API and standalone page for Hyundai legacy-CAN creep_fix."""

from __future__ import annotations

import json
import os
import tempfile
import time
from aiohttp import web

from ..config import CARROT_CREEP_FIX_PARAMS_PATH, WEB_DIR
from ..services.params import HAS_PARAMS, Params

try:
  from opendbc.car.hyundai.creep_fix import (
    DEFAULT_PARAMS,
    PARAM_SPECS,
    PRESETS,
    VERSION_LABELS,
    normalize_params,
  )
except Exception:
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
      "hold_wait_ms": 0,
      "hold_ramp_rate": 25,
      "launch_tqi_thresh": 0,
    },
  }

  def normalize_params(raw):
    src = raw if isinstance(raw, dict) else {}
    mode = str(src.get("mode", DEFAULT_PARAMS["mode"])).strip().lower()
    if mode not in VERSION_LABELS:
      mode = DEFAULT_PARAMS["mode"]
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


_PAGE_PATH = os.path.join(WEB_DIR, "grt_config.html")


def _read_saved() -> tuple[dict, float | None]:
  try:
    st = os.stat(CARROT_CREEP_FIX_PARAMS_PATH)
    with open(CARROT_CREEP_FIX_PARAMS_PATH, "r", encoding="utf-8") as f:
      return normalize_params(json.load(f)), round(st.st_mtime, 3)
  except OSError:
    return dict(DEFAULT_PARAMS), None
  except Exception:
    return dict(DEFAULT_PARAMS), None


def _write_atomic(params: dict) -> float:
  parent = os.path.dirname(CARROT_CREEP_FIX_PARAMS_PATH)
  os.makedirs(parent, exist_ok=True)
  payload = json.dumps(params, ensure_ascii=False, indent=2) + "\n"
  fd, tmp_path = tempfile.mkstemp(prefix=".creep_fix_", suffix=".tmp", dir=parent)
  try:
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
      f.write(payload)
      f.flush()
      os.fsync(f.fileno())
    os.replace(tmp_path, CARROT_CREEP_FIX_PARAMS_PATH)
  finally:
    if os.path.exists(tmp_path):
      try:
        os.unlink(tmp_path)
      except OSError:
        pass
  return round(os.stat(CARROT_CREEP_FIX_PARAMS_PATH).st_mtime, 3)


def _device_meta() -> dict:
  meta = {
    "VEgoStopping": None,
    "StoppingAccel": None,
    "CarName": None,
  }
  if not HAS_PARAMS or Params is None:
    return meta
  try:
    p = Params()
    for key in ("VEgoStopping", "StoppingAccel"):
      v = p.get(key)
      meta[key] = v.decode("utf-8", errors="ignore") if isinstance(v, (bytes, bytearray)) else (str(v) if v is not None else None)
    cp = p.get("CarParamsPersistent")
    if cp is not None:
      meta["CarName"] = "configured"
  except Exception:
    pass
  return meta


def _serialize_specs() -> list[dict]:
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
    for key, lo, hi, step, unit, scale, label in PARAM_SPECS
  ]


async def handle_page(request: web.Request) -> web.Response:
  if not os.path.isfile(_PAGE_PATH):
    return web.Response(text="grt_config.html not found", status=404)
  with open(_PAGE_PATH, "r", encoding="utf-8") as f:
    html = f.read()
  return web.Response(text=html, content_type="text/html", charset="utf-8", headers={"Cache-Control": "no-store"})


async def api_get_creep_fix(request: web.Request) -> web.Response:
  saved, mtime = _read_saved()
  return web.json_response(
    {
      "ok": True,
      "params": saved,
      "defaults": DEFAULT_PARAMS,
      "presets": PRESETS,
      "labels": VERSION_LABELS,
      "specs": _serialize_specs(),
      "path": CARROT_CREEP_FIX_PARAMS_PATH,
      "updated_at": mtime,
      "device": _device_meta(),
      "server_ts": round(time.time(), 3),
    },
    headers={"Cache-Control": "no-store"},
  )


async def api_post_creep_fix(request: web.Request) -> web.Response:
  try:
    body = await request.json()
  except Exception:
    return web.json_response({"ok": False, "error": "invalid json"}, status=400)
  if not isinstance(body, dict):
    return web.json_response({"ok": False, "error": "json object required"}, status=400)
  params = normalize_params(body)
  try:
    mtime = _write_atomic(params)
  except OSError as exc:
    return web.json_response({"ok": False, "error": str(exc)}, status=500)
  return web.json_response(
    {
      "ok": True,
      "params": params,
      "path": CARROT_CREEP_FIX_PARAMS_PATH,
      "updated_at": mtime,
    },
    headers={"Cache-Control": "no-store"},
  )


async def api_reset_creep_fix(request: web.Request) -> web.Response:
  params = normalize_params(DEFAULT_PARAMS)
  try:
    mtime = _write_atomic(params)
  except OSError as exc:
    return web.json_response({"ok": False, "error": str(exc)}, status=500)
  return web.json_response(
    {
      "ok": True,
      "params": params,
      "path": CARROT_CREEP_FIX_PARAMS_PATH,
      "updated_at": mtime,
    },
    headers={"Cache-Control": "no-store"},
  )


def register(app: web.Application) -> None:
  app.router.add_get("/grt_config", handle_page)
  app.router.add_get("/creep_fix", handle_page)
  app.router.add_get("/api/creep_fix", api_get_creep_fix)
  app.router.add_post("/api/creep_fix", api_post_creep_fix)
  app.router.add_post("/api/creep_fix/reset", api_reset_creep_fix)
