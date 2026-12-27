#!/usr/bin/env python3
"""Zero-dependency HTTP server for live Hyundai creep_fix tuning (works alongside Modern Carrot Web)."""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sys
import tempfile
import time
import urllib.parse

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_THIS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_ROOT_DIR)))
_WEB_HTML_PATH = os.path.join(_ROOT_DIR, "web", "creep_fix.html")
_PARAMS_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "state",
  "creep_fix_params.json",
)
_PARAMS_DIR = os.environ.get("PARAMS_ROOT", "/data/params/d")

if _REPO_ROOT not in sys.path:
  sys.path.insert(0, _REPO_ROOT)

DEFAULT_PARAMS = {
  "mode": "v12a",
  "zero_cb": True,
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
)

VERSION_LABELS = {
  "off": "Off (순정 동작)",
  "v12a": "v12a 홀드 분리+정차안정 (12f + 0.28s 평탄 + -0.0018/f)",
  "v12b": "v12b 홀드 분리+늦은SR+정차안정 (16f + 0.28s 평탄 + -0.0018/f)",
  "v11": "v11 정지충격 100% 소멸 (기존 보존)",
  "custom": "Custom (사용자 튜닝)",
}

PRESETS = {
  "off": {**DEFAULT_PARAMS, "mode": "off", "zero_cb": False, "feather_hold": False},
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


def _device_meta() -> dict:
  return {
    "VEgoStopping": _read_param_file("VEgoStopping"),
    "StoppingAccel": _read_param_file("StoppingAccel"),
    "CarName": "configured" if os.path.exists(os.path.join(_PARAMS_DIR, "CarParamsPersistent")) else None,
  }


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


class CreepFixWebHandler(BaseHTTPRequestHandler):
  def log_message(self, format, *args):
    pass

  def _send_json(self, obj: dict, status: int = 200) -> None:
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    self.send_response(status)
    self.send_header("Content-Type", "application/json; charset=utf-8")
    self.send_header("Content-Length", str(len(body)))
    self.send_header("Cache-Control", "no-store")
    self.end_headers()
    self.wfile.write(body)

  def _send_html(self) -> None:
    if not os.path.isfile(_WEB_HTML_PATH):
      self.send_error(404, "creep_fix.html not found")
      return
    with open(_WEB_HTML_PATH, "rb") as f:
      body = f.read()
    self.send_response(200)
    self.send_header("Content-Type", "text/html; charset=utf-8")
    self.send_header("Content-Length", str(len(body)))
    self.send_header("Cache-Control", "no-store")
    self.end_headers()
    self.wfile.write(body)

  def do_GET(self) -> None:
    path = urllib.parse.urlsplit(self.path).path
    if path in ("/", "/creep_fix", "/creep_fix/"):
      self._send_html()
      return
    if path == "/api/creep_fix":
      saved, mtime = _read_saved()
      self._send_json({
        "ok": True,
        "params": saved,
        "defaults": DEFAULT_PARAMS,
        "presets": PRESETS,
        "labels": VERSION_LABELS,
        "specs": _serialize_specs(),
        "path": _PARAMS_PATH,
        "updated_at": mtime,
        "device": _device_meta(),
        "server_ts": round(time.time(), 3),
      })
      return
    self.send_error(404, "Not Found")

  def do_POST(self) -> None:
    path = urllib.parse.urlsplit(self.path).path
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
      try:
        length = int(self.headers.get("Content-Length", "0"))
      except ValueError:
        self._send_json({"ok": False, "error": "invalid content-length"}, status=400)
        return
      if length < 0 or length > 65536:
        self._send_json({"ok": False, "error": "payload too large"}, status=400)
        return
      try:
        raw_body = self.rfile.read(length).decode("utf-8")
        body = json.loads(raw_body)
      except Exception:
        self._send_json({"ok": False, "error": "invalid json"}, status=400)
        return
      if not isinstance(body, dict):
        self._send_json({"ok": False, "error": "json object required"}, status=400)
        return
      params = normalize_params(body)
      try:
        mtime = _write_atomic(params)
      except OSError as exc:
        self._send_json({"ok": False, "error": str(exc)}, status=500)
        return
      self._send_json({"ok": True, "params": params, "path": _PARAMS_PATH, "updated_at": mtime})
      return

    self.send_error(404, "Not Found")


def main() -> None:
  parser = argparse.ArgumentParser(description="Standalone Hyundai creep_fix tuning web server")
  parser.add_argument("--host", default="0.0.0.0")
  parser.add_argument("--port", type=int, default=7001)
  args = parser.parse_args()

  server = ThreadingHTTPServer((args.host, args.port), CreepFixWebHandler)
  print(f"[creep_fix_web] serving {_WEB_HTML_PATH} on {args.host}:{args.port}", flush=True)
  try:
    server.serve_forever()
  except KeyboardInterrupt:
    pass
  finally:
    server.server_close()


if __name__ == "__main__":
  main()
