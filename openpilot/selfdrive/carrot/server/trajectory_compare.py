"""Parse openpilot rlog.zst segments to compare model-intended vs actual trajectories."""

from __future__ import annotations

from collections import OrderedDict
import datetime
import gzip
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_THIS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_ROOT_DIR)))

DEFAULT_REALDATA_DIR = os.environ.get("CARROT_REALDATA_DIR", "/data/media/0/realdata")
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+--\d+$")
_MODEL_IDX = (0, 2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 22, 24, 26, 28, 30, 32)
_LANE_IDX = (0, 4, 8, 12, 16, 20, 24, 28, 32)
_HORIZONS = (("1.0", 1.0), ("1.5", 1.5), ("2.0", 2.0))
_MIN_STATS_SPEED_MPS = 3.0
_MIN_STATS_DIST_M = 3.0
_MAX_CACHE_ITEMS = 4
_MAX_VIDEO_CACHE_FILES = 12
_VIDEO_CACHE_DIR = os.path.join(tempfile.gettempdir(), "grt_traj_video_cache")
_VIDEO_LOCK = threading.Lock()
_MAX_THUMB_CACHE_FILES = 400
_THUMB_CACHE_DIR = os.path.join(tempfile.gettempdir(), "grt_traj_thumb_cache")
_THUMB_SEM = threading.Semaphore(3)
_WEEKDAYS_KO = ("월", "화", "수", "목", "금", "토", "일")

_CACHE_LOCK = threading.Lock()
_LIST_CACHE_LOCK = threading.Lock()
_LIST_CACHE: dict[str, Any] = {"key": None, "ts": 0.0, "raw": b"", "gz": b""}
_SEGMENT_CACHE: OrderedDict[tuple[str, str, int, int], tuple[dict[str, Any], bytes, bytes]] = OrderedDict()


def _safe_float(value: Any, default: float = 0.0) -> float:
  try:
    v = float(value)
  except (TypeError, ValueError):
    return default
  return v if math.isfinite(v) else default


def _realdata_root(root: str | None = None) -> str:
  return os.path.realpath(root or DEFAULT_REALDATA_DIR)


def is_valid_segment_name(segment: str) -> bool:
  return bool(_SEGMENT_RE.match(segment or ""))


def _resolve_rlog_path(segment: str, root: str | None = None) -> tuple[str, str]:
  seg = (segment or "").strip()
  if not is_valid_segment_name(seg):
    raise ValueError("잘못된 세그먼트 이름입니다.")
  base = _realdata_root(root)
  seg_dir = os.path.realpath(os.path.join(base, seg))
  if not seg_dir.startswith(base + os.sep):
    raise ValueError("허용되지 않은 경로입니다.")
  if not os.path.isdir(seg_dir):
    raise FileNotFoundError(f"세그먼트를 찾을 수 없습니다: {seg}")
  rlog_path = os.path.join(seg_dir, "rlog.zst")
  if not os.path.isfile(rlog_path):
    raise FileNotFoundError(f"rlog.zst 파일이 없습니다: {seg}")
  if os.path.isfile(os.path.join(seg_dir, "rlog.lock")):
    raise RuntimeError(f"현재 녹화 중인 세그먼트입니다: {seg}")
  return seg, rlog_path


def _route_and_index(segment: str) -> tuple[str, int]:
  parts = segment.rsplit("--", 1)
  if len(parts) == 2 and parts[1].isdigit():
    return parts[0], int(parts[1])
  return segment, 0


def _resolve_qcamera_path(segment: str, root: str | None = None) -> tuple[str, str]:
  seg = (segment or "").strip()
  if not is_valid_segment_name(seg):
    raise ValueError("잘못된 세그먼트 이름입니다.")
  base = _realdata_root(root)
  seg_dir = os.path.realpath(os.path.join(base, seg))
  if not seg_dir.startswith(base + os.sep):
    raise ValueError("허용되지 않은 경로입니다.")
  if not os.path.isdir(seg_dir):
    raise FileNotFoundError(f"세그먼트를 찾을 수 없습니다: {seg}")
  if os.path.isfile(os.path.join(seg_dir, "rlog.lock")):
    raise RuntimeError(f"현재 녹화 중인 세그먼트입니다: {seg}")
  src_path = os.path.join(seg_dir, "qcamera.ts")
  if not os.path.isfile(src_path):
    raise FileNotFoundError(f"qcamera.ts 파일이 없습니다: {seg}")
  return seg, src_path


def list_segments(limit: int = 3000, root: str | None = None) -> dict[str, Any]:
  base = _realdata_root(root)
  if not os.path.isdir(base):
    return {
      "ok": True,
      "root": base,
      "total_segments": 0,
      "default_segment": None,
      "dates": [],
      "routes": [],
      "segments": [],
    }

  items: list[dict[str, Any]] = []
  try:
    with os.scandir(base) as entries:
      for entry in entries:
        name = entry.name
        if name == "boot" or not is_valid_segment_name(name):
          continue
        try:
          if not entry.is_dir(follow_symlinks=False):
            continue
        except OSError:
          continue
        seg_path = entry.path
        rlog_path = os.path.join(seg_path, "rlog.zst")
        if not os.path.isfile(rlog_path):
          continue
        if os.path.isfile(os.path.join(seg_path, "rlog.lock")):
          continue
        try:
          st = os.stat(rlog_path)
        except OSError:
          continue
        if st.st_size <= 0:
          continue
        route, idx = _route_and_index(name)
        items.append({
          "name": name,
          "route": route,
          "index": idx,
          "mtime": int(st.st_mtime),
          "size_mb": round(st.st_size / (1024 * 1024), 1),
          "has_video": os.path.isfile(os.path.join(seg_path, "qcamera.ts")),
        })
  except OSError as exc:
    return {
      "ok": False,
      "error": str(exc),
      "root": base,
      "total_segments": 0,
      "default_segment": None,
      "dates": [],
      "routes": [],
      "segments": [],
    }

  # Sort newest first across routes, ascending inside each route for navigation links.
  by_route: dict[str, list[dict[str, Any]]] = {}
  for item in items:
    by_route.setdefault(item["route"], []).append(item)

  route_list: list[dict[str, Any]] = []
  for route, segs in by_route.items():
    segs.sort(key=lambda s: s["index"])
    for i, s in enumerate(segs):
      s["prev"] = segs[i - 1]["name"] if i > 0 else None
      s["next"] = segs[i + 1]["name"] if i + 1 < len(segs) else None
    latest_mt = max(s["mtime"] for s in segs)
    start_mt = min(s["mtime"] for s in segs)
    dt_latest = datetime.datetime.fromtimestamp(latest_mt)
    video_segs = [s for s in segs if s["has_video"]]
    cover = video_segs[len(video_segs) // 2]["name"] if video_segs else segs[0]["name"]
    route_list.append({
      "route": route,
      "date": dt_latest.strftime("%Y-%m-%d"),
      "latest_mtime": latest_mt,
      "start_mtime": start_mt,
      "segment_count": len(segs),
      "total_mb": round(sum(s["size_mb"] for s in segs), 1),
      "cover_segment": cover,
      "has_video": any(s["has_video"] for s in segs),
      "segments": segs,
    })

  route_list.sort(key=lambda r: (r["latest_mtime"], r["route"]), reverse=True)

  flat: list[dict[str, Any]] = []
  kept_routes: list[dict[str, Any]] = []
  for r in route_list:
    if len(flat) >= limit:
      break
    remaining = max(1, limit - len(flat))
    segs = r["segments"]
    if len(segs) > remaining:
      segs = segs[-remaining:]
    kept = dict(r)
    kept["segments"] = segs
    kept_routes.append(kept)
    flat.extend(reversed(segs))

  by_date: dict[str, list[dict[str, Any]]] = {}
  for r in kept_routes:
    by_date.setdefault(r["date"], []).append(r)

  date_list: list[dict[str, Any]] = []
  for d_key in sorted(by_date.keys(), reverse=True):
    r_group = by_date[d_key]
    try:
      wd = _WEEKDAYS_KO[datetime.date.fromisoformat(d_key).weekday()]
    except ValueError:
      wd = ""
    cover_route = max(
      (rg for rg in r_group if rg["has_video"]),
      key=lambda rg: rg["segment_count"],
      default=r_group[0],
    )
    date_list.append({
      "date": d_key,
      "weekday": wd,
      "route_count": len(r_group),
      "segment_count": sum(rg["segment_count"] for rg in r_group),
      "total_mb": round(sum(rg["total_mb"] for rg in r_group), 1),
      "first_mtime": min(rg["start_mtime"] for rg in r_group),
      "latest_mtime": max(rg["latest_mtime"] for rg in r_group),
      "cover_segment": cover_route["cover_segment"],
      "has_video": any(rg["has_video"] for rg in r_group),
      "routes": r_group,
    })

  default_seg = flat[0]["name"] if flat else None
  return {
    "ok": True,
    "root": base,
    "total_segments": len(items),
    "default_segment": default_seg,
    "dates": date_list,
    "routes": kept_routes,
    "segments": flat,
  }


def list_segments_encoded(limit: int = 3000, root: str | None = None) -> tuple[bytes, bytes]:
  base = _realdata_root(root)
  try:
    dir_mtime = os.stat(base).st_mtime_ns
  except OSError:
    dir_mtime = 0
  key = (base, dir_mtime, limit)
  now = time.monotonic()
  with _LIST_CACHE_LOCK:
    if _LIST_CACHE["key"] == key and (now - _LIST_CACHE["ts"]) < 15.0:
      return _LIST_CACHE["raw"], _LIST_CACHE["gz"]
  payload = list_segments(limit=limit, root=base)
  raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
  gz = gzip.compress(raw, compresslevel=5)
  with _LIST_CACHE_LOCK:
    _LIST_CACHE.update({"key": key, "ts": now, "raw": raw, "gz": gz})
  return raw, gz


def _interp_y_at_x(mx: list[float], my: list[float], x_target: float) -> float | None:
  n = len(mx)
  if n < 2 or n != len(my):
    return None
  if x_target < mx[0] - 1e-6 or x_target > mx[-1] + 1e-6:
    return None
  for k in range(n - 1):
    x0 = mx[k]
    x1 = mx[k + 1]
    if x1 <= x0:
      continue
    if x0 - 1e-6 <= x_target <= x1 + 1e-6:
      alpha = (x_target - x0) / (x1 - x0)
      if alpha < 0.0:
        alpha = 0.0
      elif alpha > 1.0:
        alpha = 1.0
      return my[k] + (my[k + 1] - my[k]) * alpha
  return None


def _sample_xy_list(line: Any, indices: tuple[int, ...]) -> tuple[list[float], list[float]]:
  xs_raw = list(line.x)
  ys_raw = list(line.y)
  n = min(len(xs_raw), len(ys_raw))
  if n == 0:
    return [], []
  xs: list[float] = []
  ys: list[float] = []
  for idx in indices:
    if idx < n:
      xs.append(round(_safe_float(xs_raw[idx]), 2))
      ys.append(round(_safe_float(ys_raw[idx]), 2))
  return xs, ys


def _pearson(xs: list[float], ys: list[float]) -> float | None:
  n = len(xs)
  if n < 10 or n != len(ys):
    return None
  mx = sum(xs) / n
  my = sum(ys) / n
  sxx = 0.0
  syy = 0.0
  sxy = 0.0
  for x, y in zip(xs, ys):
    dx = x - mx
    dy = y - my
    sxx += dx * dx
    syy += dy * dy
    sxy += dx * dy
  denom = math.sqrt(sxx * syy)
  if denom <= 1e-12:
    return None
  return round(max(-1.0, min(1.0, sxy / denom)), 4)


def _percentile(vals_sorted: list[float], q: float) -> float:
  if not vals_sorted:
    return 0.0
  pos = (len(vals_sorted) - 1) * q
  lo = int(math.floor(pos))
  hi = min(len(vals_sorted) - 1, lo + 1)
  frac = pos - lo
  return vals_sorted[lo] + (vals_sorted[hi] - vals_sorted[lo]) * frac


def _nearest_future_index(times: list[float], start_idx: int, target_t: float, max_gap: float = 0.14) -> int | None:
  n = len(times)
  lo = start_idx + 1
  hi = n - 1
  if lo > hi or times[hi] < target_t - max_gap:
    return None
  while lo < hi:
    mid = (lo + hi) // 2
    if times[mid] < target_t:
      lo = mid + 1
    else:
      hi = mid
  best = lo
  if best > start_idx + 1 and abs(times[best - 1] - target_t) <= abs(times[best] - target_t):
    best -= 1
  if abs(times[best] - target_t) > max_gap:
    return None
  return best


def _find_prev_next(segment: str, root: str | None = None) -> tuple[str | None, str | None]:
  route, idx = _route_and_index(segment)
  base = _realdata_root(root)
  prev_name = None
  next_name = None
  for delta, is_prev in ((-1, True), (1, False)):
    cand_idx = idx + delta
    if cand_idx < 0:
      continue
    cand = f"{route}--{cand_idx}"
    cand_dir = os.path.join(base, cand)
    if os.path.isfile(os.path.join(cand_dir, "rlog.zst")) and not os.path.isfile(os.path.join(cand_dir, "rlog.lock")):
      if is_prev:
        prev_name = cand
      else:
        next_name = cand
  return prev_name, next_name


def _import_log_reader():
  if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
  from openpilot.tools.lib.logreader import LogReader
  return LogReader


def _parse_rlog_file(segment: str, rlog_path: str, root: str | None = None) -> dict[str, Any]:
  t_start_wall = time.monotonic()
  LogReader = _import_log_reader()

  init_meta: dict[str, Any] = {"git_commit": "", "git_branch": "", "wall_time": None}
  car_meta: dict[str, Any] = {"fingerprint": "", "wheelbase": 2.7, "steer_ratio": 13.6}
  model_t: list[float] | None = None

  # Latest state snapshots from higher-rate services.
  last_v = 0.0
  last_a = 0.0
  last_steer = 0.0
  last_pressed = False
  last_blinker = 0
  last_yaw_rate = 0.0
  has_cs = False

  last_curv = 0.0
  last_dc_ctrl = 0.0
  last_sat = False
  last_lat_act = 0.0
  last_lat_des = 0.0
  has_ctrl = False

  last_enabled = False
  has_sd = False

  last_lp_wz = 0.0
  last_lp_ok = False
  last_lp_t = -1.0

  # Integration state (global 2D plane starting at first modelV2 frame pose 0,0,0).
  odom_x = 0.0
  odom_y = 0.0
  odom_psi = 0.0
  odom_t: float | None = None
  odom_v_prev = 0.0
  odom_wz_prev = 0.0

  frames_t: list[float] = []
  t0_mono: float | None = None

  ox: list[float] = []
  oy: list[float] = []
  opsi: list[float] = []
  v_list: list[float] = []
  a_list: list[float] = []
  wz_list: list[float] = []
  steer_list: list[float] = []
  curv_list: list[float] = []
  dc_ctrl_list: list[float] = []
  dc_model_list: list[float] = []
  lat_act_list: list[float] = []
  lat_des_list: list[float] = []
  en_list: list[int] = []
  pr_list: list[int] = []
  sat_list: list[int] = []
  bl_list: list[int] = []
  lp_ok_list: list[int] = []
  mv_frame_ids: list[int] = []
  qroad_map: dict[int, int] = {}
  qroad_fallback_map: dict[int, int] = {}
  _, target_seg_idx = _route_and_index(segment)

  mpx_list: list[list[float]] = []
  mpy_list: list[list[float]] = []
  ll_x_list: list[list[float]] = []
  ll_y_list: list[list[float]] = []
  lr_x_list: list[list[float]] = []
  lr_y_list: list[list[float]] = []
  ll_p_list: list[float] = []
  lr_p_list: list[float] = []
  el_x_list: list[list[float]] = []
  el_y_list: list[list[float]] = []
  er_x_list: list[list[float]] = []
  er_y_list: list[list[float]] = []

  lp_frames = 0
  curv_fallback_frames = 0
  raw_event_count = 0

  def step_odom(t_now: float, v_now: float, wz_now: float) -> None:
    nonlocal odom_x, odom_y, odom_psi, odom_t, odom_v_prev, odom_wz_prev
    if odom_t is None:
      odom_t = t_now
      odom_v_prev = v_now
      odom_wz_prev = wz_now
      return
    dt = t_now - odom_t
    if 0.0 < dt <= 0.5:
      v_mid = 0.5 * (odom_v_prev + v_now)
      w_mid = 0.5 * (odom_wz_prev + wz_now)
      psi_mid = odom_psi + 0.5 * w_mid * dt
      odom_x += v_mid * math.cos(psi_mid) * dt
      odom_y += v_mid * math.sin(psi_mid) * dt
      odom_psi += w_mid * dt
    odom_t = t_now
    odom_v_prev = v_now
    odom_wz_prev = wz_now

  def current_wz(t_now: float) -> tuple[float, bool]:
    if last_lp_ok and last_lp_t > 0.0 and (t_now - last_lp_t) <= 0.35:
      return last_lp_wz, True
    if has_ctrl:
      return last_curv * last_v, False
    if has_cs:
      return -math.radians(last_yaw_rate), False
    return 0.0, False

  for ev in LogReader(rlog_path):
    raw_event_count += 1
    try:
      w = ev.which()
    except Exception:
      continue
    t_mono = ev.logMonoTime * 1e-9

    if w == "initData":
      try:
        idata = ev.initData
        init_meta["git_commit"] = str(getattr(idata, "gitCommit", "") or "")[:8]
        init_meta["git_branch"] = str(getattr(idata, "gitBranch", "") or "")
        wn = int(getattr(idata, "wallTimeNanos", 0) or 0)
        if wn > 0:
          init_meta["wall_time"] = int(wn // 1_000_000_000)
      except Exception:
        pass
      continue

    if w == "carParams":
      try:
        cp = ev.carParams
        car_meta["fingerprint"] = str(getattr(cp, "carFingerprint", "") or "")
        car_meta["wheelbase"] = round(_safe_float(getattr(cp, "wheelbase", 2.7), 2.7), 3)
        car_meta["steer_ratio"] = round(_safe_float(getattr(cp, "steerRatio", 13.6), 13.6), 2)
      except Exception:
        pass
      continue

    if w == "carState":
      cs = ev.carState
      last_v = _safe_float(cs.vEgo)
      last_a = _safe_float(cs.aEgo)
      last_steer = _safe_float(cs.steeringAngleDeg)
      last_pressed = bool(cs.steeringPressed)
      last_yaw_rate = _safe_float(cs.yawRate)
      last_blinker = (1 if bool(cs.leftBlinker) else 0) | (2 if bool(cs.rightBlinker) else 0)
      has_cs = True
      if t0_mono is not None:
        wz_now, _ = current_wz(t_mono)
        step_odom(t_mono, last_v, wz_now)
      continue

    if w == "controlsState":
      ctrl = ev.controlsState
      last_curv = _safe_float(ctrl.curvature)
      last_dc_ctrl = _safe_float(ctrl.desiredCurvature)
      has_ctrl = True
      last_sat = False
      last_lat_act = 0.0
      last_lat_des = 0.0
      try:
        lcs = ctrl.lateralControlState
        which_lat = lcs.which()
        if which_lat == "torqueState":
          ts = lcs.torqueState
          last_sat = bool(ts.saturated)
          last_lat_act = _safe_float(ts.actualLateralAccel)
          last_lat_des = _safe_float(ts.desiredLateralAccel)
      except Exception:
        pass
      continue

    if w == "selfdriveState":
      last_enabled = bool(ev.selfdriveState.enabled)
      has_sd = True
      continue

    if w == "livePose":
      lp = ev.livePose
      last_lp_ok = bool(lp.posenetOK and lp.inputsOK)
      last_lp_wz = _safe_float(lp.angularVelocityDevice.z)
      last_lp_t = t_mono
      continue

    if w == "qRoadEncodeIdx":
      try:
        qi = ev.qRoadEncodeIdx
        fid = int(qi.frameId)
        sid = int(qi.segmentId)
        snum = int(qi.segmentNum)
        if sid >= 0:
          if snum == target_seg_idx:
            qroad_map[fid] = sid
          else:
            qroad_fallback_map[fid] = sid
      except Exception:
        pass
      continue

    if w == "modelV2":
      if not has_cs:
        continue
      m = ev.modelV2
      pos_x_raw = m.position.x
      if len(pos_x_raw) < 16:
        continue
      if t0_mono is None:
        t0_mono = t_mono
        odom_x = 0.0
        odom_y = 0.0
        odom_psi = 0.0
        odom_t = t_mono
        wz_now, is_lp = current_wz(t_mono)
        odom_v_prev = last_v
        odom_wz_prev = wz_now
      else:
        wz_now, is_lp = current_wz(t_mono)
        step_odom(t_mono, last_v, wz_now)

      if is_lp:
        lp_frames += 1
      else:
        curv_fallback_frames += 1

      if model_t is None:
        mt_raw = list(m.position.t)
        if len(mt_raw) >= len(_MODEL_IDX):
          model_t = [round(_safe_float(mt_raw[idx]), 2) for idx in _MODEL_IDX if idx < len(mt_raw)]
        else:
          model_t = [round(((idx / 32.0) ** 2) * 10.0, 2) for idx in _MODEL_IDX]

      px, py = _sample_xy_list(m.position, _MODEL_IDX)
      llx, lly = ([], [])
      lrx, lry = ([], [])
      llp = 0.0
      lrp = 0.0
      if len(m.laneLines) >= 3:
        llx, lly = _sample_xy_list(m.laneLines[1], _LANE_IDX)
        lrx, lry = _sample_xy_list(m.laneLines[2], _LANE_IDX)
      if len(m.laneLineProbs) >= 3:
        llp = round(_safe_float(m.laneLineProbs[1]), 2)
        lrp = round(_safe_float(m.laneLineProbs[2]), 2)

      elx, ely = ([], [])
      erx, ery = ([], [])
      if len(m.roadEdges) >= 2:
        elx, ely = _sample_xy_list(m.roadEdges[0], _LANE_IDX)
        erx, ery = _sample_xy_list(m.roadEdges[1], _LANE_IDX)

      dc_model = 0.0
      try:
        dc_model = _safe_float(m.action.desiredCurvature)
      except Exception:
        dc_model = 0.0

      frames_t.append(round(t_mono - t0_mono, 3))
      ox.append(round(odom_x, 3))
      oy.append(round(odom_y, 3))
      opsi.append(round(odom_psi, 5))
      v_list.append(round(last_v, 2))
      a_list.append(round(last_a, 2))
      wz_list.append(round(wz_now, 5))
      steer_list.append(round(last_steer, 1))
      curv_list.append(round(last_curv, 6))
      dc_ctrl_list.append(round(last_dc_ctrl, 6))
      dc_model_list.append(round(dc_model, 6))
      lat_act_list.append(round(last_lat_act, 3))
      lat_des_list.append(round(last_lat_des, 3))
      en_list.append(1 if (has_sd and last_enabled) else 0)
      pr_list.append(1 if last_pressed else 0)
      sat_list.append(1 if last_sat else 0)
      bl_list.append(last_blinker)
      lp_ok_list.append(1 if is_lp else 0)
      try:
        mv_frame_ids.append(int(m.frameId))
      except Exception:
        mv_frame_ids.append(-1)

      mpx_list.append(px)
      mpy_list.append(py)
      ll_x_list.append(llx)
      ll_y_list.append(lly)
      lr_x_list.append(lrx)
      lr_y_list.append(lry)
      ll_p_list.append(llp)
      lr_p_list.append(lrp)
      el_x_list.append(elx)
      el_y_list.append(ely)
      er_x_list.append(erx)
      er_y_list.append(ery)

  n = len(frames_t)
  if n == 0:
    raise RuntimeError(f"유효한 modelV2 프레임이 없습니다: {segment}")

  # Compute per-frame lateral tracking error (actual - model at same longitudinal x in t0 ego frame).
  errors_cm: dict[str, list[float | None]] = {}
  horizon_stats: dict[str, dict[str, Any]] = {}
  for label, horizon_s in _HORIZONS:
    err_arr: list[float | None] = [None] * n
    clean_errs: list[float] = []
    max_abs = -1.0
    max_idx = -1
    max_signed = 0.0
    for i in range(n):
      j = _nearest_future_index(frames_t, i, frames_t[i] + horizon_s)
      if j is None:
        continue
      dx = ox[j] - ox[i]
      dy = oy[j] - oy[i]
      c = math.cos(opsi[i])
      s = math.sin(opsi[i])
      xa = dx * c + dy * s
      ya = -dx * s + dy * c
      if xa < 0.5:
        continue
      ym = _interp_y_at_x(mpx_list[i], mpy_list[i], xa)
      if ym is None:
        continue
      e_cm = round((ya - ym) * 100.0, 1)
      err_arr[i] = e_cm
      if en_list[i] and not pr_list[i] and v_list[i] >= _MIN_STATS_SPEED_MPS and xa >= _MIN_STATS_DIST_M:
        clean_errs.append(e_cm)
        if abs(e_cm) > max_abs:
          max_abs = abs(e_cm)
          max_idx = i
          max_signed = e_cm
    errors_cm[label] = err_arr
    if clean_errs:
      abs_sorted = sorted(abs(e) for e in clean_errs)
      rms = math.sqrt(sum(e * e for e in clean_errs) / len(clean_errs))
      mean_e = sum(clean_errs) / len(clean_errs)
      mae = sum(abs_sorted) / len(abs_sorted)
      horizon_stats[label] = {
        "count": len(clean_errs),
        "rms_cm": round(rms, 1),
        "mean_cm": round(mean_e, 1),
        "mae_cm": round(mae, 1),
        "p90_cm": round(_percentile(abs_sorted, 0.90), 1),
        "max_abs_cm": round(max_abs, 1),
        "max_signed_cm": round(max_signed, 1),
        "max_idx": max_idx,
        "max_t": frames_t[max_idx] if max_idx >= 0 else None,
      }
    else:
      horizon_stats[label] = {
        "count": 0,
        "rms_cm": None,
        "mean_cm": None,
        "mae_cm": None,
        "p90_cm": None,
        "max_abs_cm": None,
        "max_signed_cm": None,
        "max_idx": -1,
        "max_t": None,
      }

  # Top distinct divergence peaks at default 1.5s horizon (clean autonomous driving frames).
  default_errs = errors_cm["1.5"]
  candidates: list[tuple[float, int]] = []
  for i in range(n):
    e = default_errs[i]
    if e is None or not en_list[i] or pr_list[i] or v_list[i] < _MIN_STATS_SPEED_MPS:
      continue
    candidates.append((abs(e), i))
  candidates.sort(key=lambda item: item[0], reverse=True)
  top_errors: list[dict[str, Any]] = []
  used_times: list[float] = []
  for _, idx in candidates:
    t_cur = frames_t[idx]
    if any(abs(t_cur - ut) < 2.2 for ut in used_times):
      continue
    used_times.append(t_cur)
    top_errors.append({
      "idx": idx,
      "t": t_cur,
      "dy_cm": default_errs[idx],
      "v_kph": round(v_list[idx] * 3.6, 1),
      "steer_deg": steer_list[idx],
      "sat": bool(sat_list[idx]),
    })
    if len(top_errors) >= 8:
      break

  # Curvature & engagement stats.
  active_indices = [i for i in range(n) if en_list[i]]
  clean_curv_idx = [i for i in active_indices if not pr_list[i] and v_list[i] >= _MIN_STATS_SPEED_MPS]
  override_events = 0
  for i in range(1, n):
    if en_list[i] and pr_list[i] and not pr_list[i - 1]:
      override_events += 1
  sat_frames = sum(sat_list[i] for i in active_indices)
  curv_corr = _pearson([dc_model_list[i] for i in clean_curv_idx], [curv_list[i] for i in clean_curv_idx])
  mc_mae = (
    round(sum(abs(dc_ctrl_list[i] - dc_model_list[i]) for i in clean_curv_idx) / len(clean_curv_idx), 5)
    if clean_curv_idx else None
  )
  ca_mae = (
    round(sum(abs(curv_list[i] - dc_ctrl_list[i]) for i in clean_curv_idx) / len(clean_curv_idx), 5)
    if clean_curv_idx else None
  )
  total_dist_m = 0.0
  for i in range(1, n):
    total_dist_m += math.hypot(ox[i] - ox[i - 1], oy[i] - oy[i - 1])

  prev_seg, next_seg = _find_prev_next(segment, root=root)
  route, seg_idx = _route_and_index(segment)
  parse_ms = int((time.monotonic() - t_start_wall) * 1000)

  active_qmap = qroad_map if qroad_map else qroad_fallback_map
  video_matched = 0
  vt_list: list[float] = []
  for idx_f, fid in enumerate(mv_frame_ids):
    if fid in active_qmap:
      vt_list.append(round(active_qmap[fid] / 20.0, 3))
      video_matched += 1
    else:
      vt_list.append(frames_t[idx_f])
  seg_dir = os.path.dirname(rlog_path)
  has_video = os.path.isfile(os.path.join(seg_dir, "qcamera.ts"))

  summary = {
    "duration_s": round(frames_t[-1], 2),
    "distance_m": round(total_dist_m, 1),
    "frame_count": n,
    "active_pct": round(100.0 * len(active_indices) / n, 1),
    "override_events": override_events,
    "sat_pct": round(100.0 * sat_frames / len(active_indices), 1) if active_indices else 0.0,
    "max_speed_kph": round(max(v_list) * 3.6, 1),
    "max_abs_steer_deg": round(max(abs(s) for s in steer_list), 1),
    "horizons": horizon_stats,
    "curv_corr": curv_corr,
    "model_vs_ctrl_dc_mae": mc_mae,
    "ctrl_vs_actual_curv_mae": ca_mae,
    "yaw_source": "livePose" if lp_frames >= curv_fallback_frames else "curvature",
    "lp_frames": lp_frames,
    "curv_fallback_frames": curv_fallback_frames,
    "top_errors": top_errors,
  }

  return {
    "ok": True,
    "segment": segment,
    "route": route,
    "index": seg_idx,
    "prev": prev_seg,
    "next": next_seg,
    "meta": {
      **init_meta,
      **car_meta,
      "parse_ms": parse_ms,
      "raw_events": raw_event_count,
      "has_video": has_video,
      "video_matched_frames": video_matched,
    },
    "model_t": model_t or [],
    "summary": summary,
    "frames": {
      "t": frames_t,
      "vt": vt_list,
      "ox": ox,
      "oy": oy,
      "opsi": opsi,
      "v": v_list,
      "a": a_list,
      "wz": wz_list,
      "steer": steer_list,
      "curv": curv_list,
      "dc_ctrl": dc_ctrl_list,
      "dc_model": dc_model_list,
      "lat_act": lat_act_list,
      "lat_des": lat_des_list,
      "en": en_list,
      "pr": pr_list,
      "sat": sat_list,
      "bl": bl_list,
      "lp_ok": lp_ok_list,
      "mpx": mpx_list,
      "mpy": mpy_list,
      "ll_x": ll_x_list,
      "ll_y": ll_y_list,
      "lr_x": lr_x_list,
      "lr_y": lr_y_list,
      "ll_p": ll_p_list,
      "lr_p": lr_p_list,
      "el_x": el_x_list,
      "el_y": el_y_list,
      "er_x": er_x_list,
      "er_y": er_y_list,
      "err": errors_cm,
    },
  }


def load_trajectory_segment_encoded(segment: str, root: str | None = None) -> tuple[bytes, bytes]:
  """Return (raw_json_bytes, gzip_json_bytes) for a segment with LRU caching."""
  base = _realdata_root(root)
  seg, rlog_path = _resolve_rlog_path(segment, root=base)
  st = os.stat(rlog_path)
  cache_key = (base, seg, st.st_mtime_ns, st.st_size)

  with _CACHE_LOCK:
    hit = _SEGMENT_CACHE.get(cache_key)
    if hit is not None:
      _SEGMENT_CACHE.move_to_end(cache_key)
      return hit[1], hit[2]

  payload = _parse_rlog_file(seg, rlog_path, root=base)
  raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
  gz = gzip.compress(raw, compresslevel=5)

  with _CACHE_LOCK:
    _SEGMENT_CACHE[cache_key] = (payload, raw, gz)
    _SEGMENT_CACHE.move_to_end(cache_key)
    while len(_SEGMENT_CACHE) > _MAX_CACHE_ITEMS:
      _SEGMENT_CACHE.popitem(last=False)

  return raw, gz


def load_trajectory_segment(segment: str, root: str | None = None) -> dict[str, Any]:
  raw, _ = load_trajectory_segment_encoded(segment, root=root)
  return json.loads(raw.decode("utf-8"))


def _find_ffmpeg() -> str | None:
  found = shutil.which("ffmpeg")
  if found:
    return found
  for cand in ("/usr/local/venv/bin/ffmpeg", "/usr/bin/ffmpeg"):
    if os.path.isfile(cand) and os.access(cand, os.X_OK):
      return cand
  return None


def _prune_cache_dir(directory: str, ext: str, max_files: int) -> None:
  try:
    entries = []
    for entry in os.scandir(directory):
      if entry.is_file() and entry.name.endswith(ext):
        try:
          entries.append((entry.stat().st_mtime, entry.path))
        except OSError:
          pass
    if len(entries) <= max_files:
      return
    entries.sort(key=lambda item: item[0])
    for _, p in entries[: len(entries) - max_files]:
      try:
        os.unlink(p)
      except OSError:
        pass
  except OSError:
    pass


def ensure_video_mp4(segment: str, root: str | None = None) -> str:
  """Remux qcamera.ts into a cached faststart MP4 for smooth browser playback/seeking."""
  base = _realdata_root(root)
  seg, src_path = _resolve_qcamera_path(segment, root=base)

  st = os.stat(src_path)
  digest = hashlib.sha1(f"{base}|{seg}|{st.st_mtime_ns}|{st.st_size}".encode("utf-8")).hexdigest()[:20]
  out_path = os.path.join(_VIDEO_CACHE_DIR, f"{digest}.mp4")

  with _VIDEO_LOCK:
    if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
      try:
        os.utime(out_path, None)
      except OSError:
        pass
      return out_path

    ffmpeg_bin = _find_ffmpeg()
    if not ffmpeg_bin:
      raise RuntimeError("기기에 ffmpeg가 없어 영상을 변환할 수 없습니다.")

    os.makedirs(_VIDEO_CACHE_DIR, exist_ok=True)
    tmp_path = f"{out_path}.tmp.{os.getpid()}.{threading.get_ident()}.mp4"
    try:
      for extra in ([], ["-an"]):
        cmd = [
          ffmpeg_bin,
          "-hide_banner",
          "-loglevel", "error",
          "-y",
          "-i", src_path,
          "-c", "copy",
          *extra,
          "-movflags", "+faststart",
          tmp_path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60.0)
        if res.returncode == 0 and os.path.isfile(tmp_path) and os.path.getsize(tmp_path) > 0:
          os.replace(tmp_path, out_path)
          _prune_cache_dir(_VIDEO_CACHE_DIR, ".mp4", _MAX_VIDEO_CACHE_FILES)
          return out_path
        try:
          if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        except OSError:
          pass
      raise RuntimeError("qcamera.ts -> MP4 변환에 실패했습니다.")
    finally:
      try:
        if os.path.exists(tmp_path):
          os.unlink(tmp_path)
      except OSError:
        pass


def ensure_thumbnail_jpg(segment: str, root: str | None = None) -> str:
  """Extract a cached lightweight JPEG thumbnail from qcamera.ts."""
  base = _realdata_root(root)
  seg, src_path = _resolve_qcamera_path(segment, root=base)

  st = os.stat(src_path)
  digest = hashlib.sha1(f"thumb|{base}|{seg}|{st.st_mtime_ns}|{st.st_size}".encode("utf-8")).hexdigest()[:20]
  out_path = os.path.join(_THUMB_CACHE_DIR, f"{digest}.jpg")

  if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
    try:
      os.utime(out_path, None)
    except OSError:
      pass
    return out_path

  ffmpeg_bin = _find_ffmpeg()
  if not ffmpeg_bin:
    raise RuntimeError("기기에 ffmpeg가 없어 썸네일을 생성할 수 없습니다.")

  with _THUMB_SEM:
    if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
      return out_path
    os.makedirs(_THUMB_CACHE_DIR, exist_ok=True)
    tmp_path = f"{out_path}.tmp.{os.getpid()}.{threading.get_ident()}.jpg"
    try:
      for seek_sec in ("15", "3", "0.2"):
        cmd = [
          ffmpeg_bin,
          "-hide_banner",
          "-loglevel", "error",
          "-y",
          "-ss", seek_sec,
          "-i", src_path,
          "-vframes", "1",
          "-vf", "scale=240:-1",
          "-q:v", "5",
          tmp_path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=20.0)
        if res.returncode == 0 and os.path.isfile(tmp_path) and os.path.getsize(tmp_path) > 0:
          os.replace(tmp_path, out_path)
          _prune_cache_dir(_THUMB_CACHE_DIR, ".jpg", _MAX_THUMB_CACHE_FILES)
          return out_path
        try:
          if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        except OSError:
          pass
      raise RuntimeError("썸네일 추출에 실패했습니다.")
    finally:
      try:
        if os.path.exists(tmp_path):
          os.unlink(tmp_path)
      except OSError:
        pass
