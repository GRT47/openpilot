#!/usr/bin/env python3
"""Live volume adjustment and safe audio preview (ALSA aplay / browser WAV) for GRT Config."""

from __future__ import annotations

import array
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import wave
from contextlib import suppress

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_SELFDRIVE_DIR = os.path.dirname(os.path.dirname(_THIS_DIR))
_ASSETS_DIR = os.path.join(_SELFDRIVE_DIR, "assets")
_PARAMS_DIR = os.environ.get("PARAMS_ROOT", "/data/params/d")

_SAFE_WAV_RE = re.compile(r"^[A-Za-z0-9_-]+\.wav$")
_ENGAGE_FILES = frozenset({
  "engage.wav",
  "disengage.wav",
  "engage_tizi.wav",
  "disengage_tizi.wav",
  "reverse_gear.wav",
})
_SOUND_META: dict[str, tuple[str, str]] = {
  "engage.wav": ("engage", "크루즈 연결"),
  "disengage.wav": ("engage", "크루즈 해제"),
  "engage_tizi.wav": ("engage", "크루즈 연결 (tizi/C3X)"),
  "disengage_tizi.wav": ("engage", "크루즈 해제 (tizi/C3X)"),
  "reverse_gear.wav": ("engage", "후진 기어"),
  "warning_immediate.wav": ("alert", "즉시 경고 (긴급)"),
  "warning_soft.wav": ("alert", "주의 경고"),
  "prompt.wav": ("alert", "확인 알림 (프롬프트)"),
  "prompt_distracted.wav": ("alert", "운전자 주시 / 카운트 준비"),
  "refuse.wav": ("alert", "조작 불가 (거부)"),
  "nnff.wav": ("alert", "NNFF 알림"),
  "tici_engaged.wav": ("alert", "장기 연결 완료음"),
  "tici_disengaged.wav": ("alert", "장기 해제 / 카운트 0"),
  "audio_engage.wav": ("voice", "주행 시작 안내"),
  "audio_disengage.wav": ("voice", "주행 해제 안내"),
  "audio_lane_change.wav": ("voice", "차선 변경 안내"),
  "audio_lanechange.wav": ("voice", "차선 변경 안내 (보조)"),
  "audio_car_watchout.wav": ("voice", "측후방 차량 주의 (BSD)"),
  "audio_stopstop.wav": ("voice", "정지 안내 (강조)"),
  "audio_stopping.wav": ("voice", "감속 · 정차 중"),
  "audio_auto_hold.wav": ("voice", "오토 홀드"),
  "audio_speed_down.wav": ("voice", "감속 안내"),
  "audio_turn.wav": ("voice", "회전 안내"),
  "audio_turn2.wav": ("voice", "회전 안내 (짧음)"),
  "audio_traffic_error.wav": ("voice", "신호등 인식 오류"),
  "traffic_sign_changed.wav": ("voice", "신호 변경"),
  "traffic_sign_green.wav": ("voice", "초록불 출발"),
  "audio_1.wav": ("countdown", "카운트다운 1"),
  "audio_2.wav": ("countdown", "카운트다운 2"),
  "audio_3.wav": ("countdown", "카운트다운 3"),
  "audio_4.wav": ("countdown", "카운트다운 4"),
  "audio_5.wav": ("countdown", "카운트다운 5"),
  "audio_6.wav": ("countdown", "카운트다운 6"),
  "audio_7.wav": ("countdown", "카운트다운 7"),
  "audio_8.wav": ("countdown", "카운트다운 8"),
  "audio_9.wav": ("countdown", "카운트다운 9"),
  "audio_10.wav": ("countdown", "카운트다운 10"),
}

_STATS_CACHE: dict[tuple[str, int, int], dict[str, object]] = {}
_PARAM_LOCK = threading.RLock()
_PLAY_LOCK = threading.Lock()
_ACTIVE_PROC: subprocess.Popen | None = None
_ACTIVE_FILE: str = ""


def _read_param_text(key: str, default: str = "") -> str:
  path = os.path.join(_PARAMS_DIR, key)
  try:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
      return f.read().strip()
  except OSError:
    return default


def _read_param_int(key: str, default: int) -> int:
  raw = _read_param_text(key, "")
  if not raw:
    return default
  try:
    return max(0, min(200, int(float(raw))))
  except (ValueError, OverflowError):
    return default


def _write_param_atomic(key: str, value: int) -> None:
  os.makedirs(_PARAMS_DIR, exist_ok=True)
  path = os.path.join(_PARAMS_DIR, key)
  tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
  with open(tmp, "w", encoding="utf-8") as f:
    f.write(f"{int(value)}")
    f.flush()
    os.fsync(f.fileno())
  os.replace(tmp, path)


def _sound_dir_name() -> tuple[str, str]:
  sound_lang = _read_param_text("SoundLanguageSetting", "auto")
  if not sound_lang or sound_lang.lower() == "auto":
    sound_lang = _read_param_text("LanguageSetting", "en") or "en"
  normalized = sound_lang.replace("_", "-").lower()
  if normalized.startswith("main-"):
    normalized = normalized[5:]
  if normalized == "ko" or normalized.startswith("ko-"):
    return "sounds", sound_lang
  if normalized in ("zh-chs", "zh-hans") or normalized.startswith("zh"):
    return "sounds_chs", sound_lang
  return "sounds_eng", sound_lang


def _active_sound_dirs() -> tuple[str, str, str, str]:
  dir_name, lang = _sound_dir_name()
  primary = os.path.join(_ASSETS_DIR, dir_name)
  fallback = os.path.join(_ASSETS_DIR, "sounds_eng")
  if not os.path.isdir(primary):
    primary = fallback
  return primary, fallback, dir_name, lang


def resolve_wav_path(filename: str) -> str | None:
  if not _SAFE_WAV_RE.match(filename):
    return None
  primary, fallback, _, _ = _active_sound_dirs()
  for base in (primary, fallback):
    if not os.path.isdir(base):
      continue
    candidate = os.path.realpath(os.path.join(base, filename))
    base_real = os.path.realpath(base)
    if candidate.startswith(base_real + os.sep) and os.path.isfile(candidate):
      return candidate
  return None


def is_offroad() -> bool:
  raw = _read_param_text("IsOffroad", "1")
  return raw != "0"


def _wav_stats(path: str) -> dict[str, object]:
  st = os.stat(path)
  cache_key = (path, st.st_mtime_ns, st.st_size)
  cached = _STATS_CACHE.get(cache_key)
  if cached is not None:
    return cached
  with wave.open(path, "rb") as w:
    channels = w.getnchannels()
    sampwidth = w.getsampwidth()
    framerate = w.getframerate()
    nframes = w.getnframes()
    raw = w.readframes(nframes)
  duration_s = (nframes / framerate) if framerate > 0 else 0.0
  rms_db = None
  peak_db = None
  if sampwidth == 2 and raw:
    samples = array.array("h")
    samples.frombytes(raw)
    if sys.byteorder == "big":
      samples.byteswap()
    if samples:
      peak = 0
      sq_sum = 0
      for s in samples:
        a = -s if s < 0 else s
        if a > peak:
          peak = a
        sq_sum += s * s
      rms = math.sqrt(sq_sum / len(samples))
      peak_db = round(20.0 * math.log10(peak / 32768.0), 1) if peak > 0 else -96.0
      rms_db = round(20.0 * math.log10(rms / 32768.0), 1) if rms > 0 else -96.0
  info = {
    "channels": channels,
    "sample_rate": framerate,
    "sampwidth": sampwidth,
    "duration_s": round(duration_s, 2),
    "rms_db": rms_db,
    "peak_db": peak_db,
    "size": st.st_size,
  }
  _STATS_CACHE[cache_key] = info
  return info


def get_sound_state() -> dict[str, object]:
  primary, fallback, dir_name, lang = _active_sound_dirs()
  names: set[str] = set()
  for base in (primary, fallback):
    if os.path.isdir(base):
      for name in os.listdir(base):
        if _SAFE_WAV_RE.match(name) and os.path.isfile(os.path.join(base, name)):
          names.add(name)

  group_order = {"engage": 0, "alert": 1, "voice": 2, "countdown": 3}

  def sort_key(name: str) -> tuple[int, int, str]:
    grp = _SOUND_META.get(name, ("voice", name))[0]
    if grp == "countdown":
      m = re.match(r"audio_(\d+)\.wav$", name)
      return (group_order[grp], int(m.group(1)) if m else 99, name)
    return (group_order.get(grp, 9), 0, name)

  files: list[dict[str, object]] = []
  for name in sorted(names, key=sort_key):
    path = resolve_wav_path(name)
    if not path:
      continue
    try:
      stats = _wav_stats(path)
    except Exception:
      continue
    group, label = _SOUND_META.get(name, ("voice", name[:-4]))
    files.append({
      "name": name,
      "label": label,
      "group": group,
      "uses_engage_volume": name in _ENGAGE_FILES,
      **stats,
    })

  with _PLAY_LOCK:
    playing = _ACTIVE_FILE if (_ACTIVE_PROC is not None and _ACTIVE_PROC.poll() is None) else ""

  with _PARAM_LOCK:
    volume = _read_param_int("SoundVolumeAdjust", 100)
    engage_volume = _read_param_int("SoundVolumeAdjustEngage", 10)

  return {
    "sound_dir": dir_name,
    "language": lang,
    "volume": volume,
    "engage_volume": engage_volume,
    "is_offroad": is_offroad(),
    "aplay_available": shutil.which("aplay") is not None,
    "playing_file": playing,
    "files": files,
  }


def update_sound_params(body: dict) -> tuple[bool, str, dict[str, object]]:
  updates = {}
  for field, key in (("volume", "SoundVolumeAdjust"), ("engage_volume", "SoundVolumeAdjustEngage")):
    if field not in body:
      continue
    value = body[field]
    if type(value) not in (int, float) or (isinstance(value, float) and not math.isfinite(value)):
      return False, "볼륨은 숫자로 입력해 주세요.", get_sound_state()
    updates[key] = max(5, min(200, round(value)))
  if not updates:
    return False, "변경할 볼륨을 지정해 주세요.", get_sound_state()

  # Read back the committed pair before another request can change it.
  with _PARAM_LOCK:
    for key, value in updates.items():
      _write_param_atomic(key, value)
    return True, "저장됨", get_sound_state()


def scale_wav_to_temp(src_path: str, gain: float) -> tuple[str, dict[str, object]]:
  gain = max(0.0, min(4.0, float(gain)))
  with wave.open(src_path, "rb") as w:
    channels = w.getnchannels()
    sampwidth = w.getsampwidth()
    framerate = w.getframerate()
    raw = w.readframes(w.getnframes())
  if sampwidth != 2:
    raise ValueError("16-bit PCM WAV만 지원합니다.")

  samples = array.array("h")
  samples.frombytes(raw)
  if sys.byteorder == "big":
    samples.byteswap()

  clipped = 0
  peak = 0
  out_samples = array.array("h")
  if gain == 0.0:
    out_samples.extend(0 for _ in samples)
  else:
    for s in samples:
      v = int(round(s * gain))
      if v > 32767:
        v = 32767
        clipped += 1
      elif v < -32768:
        v = -32768
        clipped += 1
      a = -v if v < 0 else v
      if a > peak:
        peak = a
      out_samples.append(v)

  if sys.byteorder == "big":
    out_samples.byteswap()

  fd, tmp_path = tempfile.mkstemp(prefix="grt_snd_", suffix=".wav")
  os.close(fd)
  try:
    with wave.open(tmp_path, "wb") as out_w:
      out_w.setnchannels(channels)
      out_w.setsampwidth(2)
      out_w.setframerate(framerate)
      out_w.writeframes(out_samples.tobytes())
  except Exception:
    try:
      os.unlink(tmp_path)
    except OSError:
      pass
    raise

  peak_db = round(20.0 * math.log10(peak / 32768.0), 1) if peak > 0 else -96.0
  return tmp_path, {
    "gain": round(gain, 6),
    "peak_db": peak_db,
    "peak_pct": round((peak / 32768.0) * 100.0, 1),
    "clipped_samples": clipped,
  }


def _cleanup_proc_locked() -> None:
  global _ACTIVE_PROC, _ACTIVE_FILE
  if _ACTIVE_PROC is not None and _ACTIVE_PROC.poll() is None:
    _ACTIVE_PROC.terminate()
    try:
      _ACTIVE_PROC.wait(timeout=1.5)
    except subprocess.TimeoutExpired:
      _ACTIVE_PROC.kill()
      _ACTIVE_PROC.wait()
  _ACTIVE_PROC = None
  _ACTIVE_FILE = ""


def stop_playback() -> None:
  with _PLAY_LOCK:
    _cleanup_proc_locked()


def play_on_device(body: dict) -> tuple[int, dict[str, object]]:
  global _ACTIVE_PROC, _ACTIVE_FILE
  filename = str(body.get("file") or "").strip()
  src_path = resolve_wav_path(filename)
  if not src_path:
    return 404, {"ok": False, "error": "음원 파일을 찾을 수 없습니다."}
  if not is_offroad():
    return 409, {"ok": False, "error": "주행 중에는 기기 스피커 미리듣기가 차단됩니다. 브라우저 재생을 이용해 주세요."}
  aplay_bin = shutil.which("aplay")
  if not aplay_bin:
    return 500, {"ok": False, "error": "이 기기에서 재생 프로그램(aplay)을 찾을 수 없습니다."}

  raw_vol = body.get("volume", _read_param_int("SoundVolumeAdjust", 100))
  raw_eng = body.get("engage_volume", _read_param_int("SoundVolumeAdjustEngage", 10))
  raw_amb = body.get("ambient_scale", 1.0)
  try:
    vol, eng, amb = float(raw_vol), float(raw_eng), float(raw_amb)
    if not all(map(math.isfinite, (vol, eng, amb))):
      raise ValueError
  except (TypeError, ValueError, OverflowError):
    return 400, {"ok": False, "error": "볼륨 값을 확인해 주세요."}

  vol, eng = (max(0.0, min(200.0, v)) for v in (vol, eng))
  gain = (vol / 100.0) * (eng / 100.0 if filename in _ENGAGE_FILES else 1.0) * max(0.05, min(1.0, amb))
  tmp_path = None
  try:
    with _PLAY_LOCK:
      tmp_path, meta = scale_wav_to_temp(src_path, gain)
      if not is_offroad():
        return 409, {"ok": False, "error": "주행 중에는 기기 스피커 미리듣기가 차단됩니다."}
      _cleanup_proc_locked()
      proc = subprocess.Popen(
        [aplay_bin, "-q", tmp_path],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
      )
      _ACTIVE_PROC = proc
      _ACTIVE_FILE = filename

    # The threaded server can still stop or replace playback while this request waits.
    try:
      _, stderr = proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
      proc.kill()
      proc.communicate()
      return 504, {"ok": False, "error": "기기 스피커 재생 시간이 초과됐습니다."}
    finally:
      with _PLAY_LOCK:
        cancelled = _ACTIVE_PROC is not proc
        if not cancelled:
          _cleanup_proc_locked()

    if cancelled:
      return 200, {"ok": True, "cancelled": True, "file": filename}
    if proc.returncode:
      reason = stderr.decode("utf-8", errors="replace").strip()[:240] or f"aplay 종료 코드 {proc.returncode}"
      return 500, {"ok": False, "error": f"기기 스피커 재생 실패 ({reason})"}
    return 200, {"ok": True, "file": filename, "uses_engage_volume": filename in _ENGAGE_FILES, **meta}
  except (OSError, ValueError, EOFError, wave.Error) as exc:
    return 500, {"ok": False, "error": f"기기 스피커 재생 실패 ({exc})"}
  finally:
    if tmp_path:
      with suppress(OSError):
        os.unlink(tmp_path)
