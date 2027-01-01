#!/usr/bin/env python3
"""Optional low-priority Jetson auxiliary vision feeder for Reality View (UDP 7708).

Design constraints protecting the primary driving big model (`Light speed 2`, 50 ms budget):
- Never modifies `/opt/carrot-jetlink/current` or any cooling fan settings.
- Polls comma (`UDP 7708`, `jetson_rv_ping`) at 1 Hz and runs at 0 Hz when no
  Android viewer is subscribed.
- Runs under `os.nice(10)` and applies thermal hysteresis:
    < 75 C        : up to 10 Hz
    75 .. < 82 C  : throttled to 5 Hz
    >= 82 C       : paused (0 Hz) until cooled below 78 C
- Also auto-throttles 10 Hz -> 5 Hz if consecutive inference calls exceed 14 ms.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socket
import time
from typing import Any, Callable

DEFAULT_COMMA_PORT = 7708
DEFAULT_STATUS_PATH = Path("/run/carrot-data/carrot-admin/state/reality_view_aux_status.json")
THROTTLE_TEMP_C = 75.0
PAUSE_TEMP_C = 82.0
RESUME_TEMP_C = 78.0
MAX_INFER_BUDGET_MS = 14.0


def compute_target_hz(temp_c: float | None, paused: bool, *, demand_active: bool = True,
                      slow_infer: bool = False) -> tuple[int, bool]:
  """Return `(target_hz, new_paused)` with safe thermal hysteresis."""
  if temp_c is not None:
    if paused:
      if temp_c >= RESUME_TEMP_C:
        return 0, True
      paused = False
    elif temp_c >= PAUSE_TEMP_C:
      return 0, True

  if not demand_active:
    return 0, paused
  if temp_c is not None and temp_c >= THROTTLE_TEMP_C:
    return 5, paused
  if slow_infer:
    return 5, paused
  return 10, paused


def read_jetson_temp_c(thermal_root: Path = Path("/sys/class/thermal")) -> float | None:
  temps: list[float] = []
  try:
    for z in thermal_root.glob("thermal_zone*/temp"):
      try:
        raw = float(z.read_text(encoding="ascii").strip())
        if 1000.0 <= raw <= 130000.0:
          temps.append(raw / 1000.0)
      except (OSError, ValueError):
        continue
  except OSError:
    return None
  return round(max(temps), 1) if temps else None


def _write_status(path: Path, state: dict[str, Any]) -> None:
  try:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)
  except OSError:
    pass


def build_aux_packet(objs: list[dict[str, Any]], arrows: list[dict[str, Any]] | None = None,
                     signals: list[dict[str, Any]] | None = None,
                     stoplines: list[float] | None = None,
                     *, temp_c: float | None = None, hz: int = 10,
                     infer_ms: float | None = None) -> dict[str, Any]:
  return {
    "type": "jetson_rv_aux",
    "ver": 1,
    "ts": round(time.monotonic(), 3),
    "hz": int(hz),
    "temp_c": temp_c,
    "infer_ms": round(infer_ms, 2) if infer_ms is not None else None,
    "o": objs[:24],
    "ar": (arrows or [])[:20],
    "sg": (signals or [])[:6],
    "sl": (stoplines or [])[:4],
  }


def run_loop(comma_ip: str, comma_port: int = DEFAULT_COMMA_PORT,
             status_path: Path = DEFAULT_STATUS_PATH,
             infer_fn: Callable[[], dict[str, Any]] | None = None) -> None:
  if hasattr(os, "nice"):
    try:
      os.nice(10)
    except OSError:
      pass

  sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
  sock.settimeout(0.25)
  dest = (comma_ip, comma_port)
  demand_active = False
  paused = False
  slow_streak = 0
  next_ping = 0.0
  next_step = 0.0
  last_status = 0.0

  while True:
    now = time.monotonic()
    if now >= next_ping:
      next_ping = now + 1.0
      try:
        sock.sendto(b'{"type":"jetson_rv_ping"}', dest)
        resp, _ = sock.recvfrom(1024)
        data = json.loads(resp.decode("utf-8"))
        if isinstance(data, dict) and data.get("type") == "jetson_rv_demand":
          demand_active = bool(data.get("active", False))
      except (OSError, ValueError):
        demand_active = False

    temp_c = read_jetson_temp_c()
    target_hz, paused = compute_target_hz(
      temp_c, paused, demand_active=demand_active, slow_infer=(slow_streak >= 3),
    )

    last_infer_ms: float | None = None
    if target_hz > 0 and now >= next_step:
      next_step = now + (1.0 / target_hz)
      t0 = time.monotonic()
      if infer_fn is not None:
        result = infer_fn() or {}
      else:
        # Standby mode when no TensorRT auxiliary engine is mounted yet.
        result = {"o": [], "ar": [], "sg": [], "sl": []}
      last_infer_ms = (time.monotonic() - t0) * 1000.0
      if last_infer_ms > MAX_INFER_BUDGET_MS:
        slow_streak = min(10, slow_streak + 1)
      elif slow_streak > 0 and last_infer_ms < MAX_INFER_BUDGET_MS * 0.7:
        slow_streak -= 1

      pkt = build_aux_packet(
        result.get("o") or [],
        result.get("ar"),
        result.get("sg"),
        result.get("sl"),
        temp_c=temp_c,
        hz=target_hz,
        infer_ms=last_infer_ms,
      )
      try:
        sock.sendto(json.dumps(pkt, separators=(",", ":")).encode("utf-8"), dest)
      except OSError:
        pass
    elif target_hz == 0:
      time.sleep(0.25)

    if now >= last_status + 1.0:
      last_status = now
      _write_status(status_path, {
        "state": "paused_thermal" if paused else ("running" if target_hz > 0 else "idle"),
        "updated": int(time.time()),
        "temp_c": temp_c,
        "target_hz": target_hz,
        "demand_active": demand_active,
        "infer_ms": round(last_infer_ms, 2) if last_infer_ms is not None else None,
        "engine_loaded": infer_fn is not None,
        "comma_ip": comma_ip,
      })


def main() -> None:
  ap = argparse.ArgumentParser()
  ap.add_argument("--comma-ip", required=True)
  ap.add_argument("--comma-port", type=int, default=DEFAULT_COMMA_PORT)
  args = ap.parse_args()
  run_loop(args.comma_ip, args.comma_port)


if __name__ == "__main__":
  main()
