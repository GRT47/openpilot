import json
import math
import numpy as np
import os
import re
import time
import wave


from openpilot.cereal import car, messaging
from openpilot.common.basedir import BASEDIR
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.params import Params
from openpilot.common.realtime import Ratekeeper
from openpilot.common.utils import retry
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.car.openpilot_toggle import CruiseMainOpenpilotToggle

from openpilot.system import micd
from openpilot.system.hardware import HARDWARE

SAMPLE_RATE = 48000
SAMPLE_BUFFER = 4096 # (approx 100ms)
MAX_VOLUME = 1.0
MIN_VOLUME = 0.1
SELFDRIVE_STATE_TIMEOUT = 5 # 5 seconds
FILTER_DT = 1. / (micd.SAMPLE_RATE / micd.FFT_SAMPLES)

AMBIENT_DB = 24 # DB where MIN_VOLUME is applied
DB_SCALE = 30 # AMBIENT_DB + DB_SCALE is where MAX_VOLUME is applied

VOLUME_BASE = 20
if HARDWARE.get_device_type() == "tizi":
  AMBIENT_DB = 30
  VOLUME_BASE = 10

AudibleAlert = car.CarControl.HUDControl.AudibleAlert
ButtonType = car.CarState.ButtonEvent.Type
ENGAGE_VOLUME_ALERTS = (AudibleAlert.engage, AudibleAlert.disengage, AudibleAlert.reverseGear)
ENGAGE_VOLUME_FILES = frozenset({
  "engage.wav",
  "disengage.wav",
  "engage_tizi.wav",
  "disengage_tizi.wav",
  "reverse_gear.wav",
})
_PREVIEW_REQ_PATH = "/tmp/grt_sound_preview.json"
_PREVIEW_ACK_PATH = "/tmp/grt_sound_preview_ack.json"
_AMBIENT_CACHE_PATH = "/tmp/grt_sound_ambient.json"
_PREVIEW_SAFE_WAV_RE = re.compile(r"^[A-Za-z0-9_-]+\.wav$")
_PREVIEW_MAX_AGE_S = 5.0
_PREVIEW_FILENAME_TO_ALERT = {meta[0]: alert for alert, meta in {
  AudibleAlert.engage: ("engage.wav",),
  AudibleAlert.disengage: ("disengage.wav",),
  AudibleAlert.refuse: ("refuse.wav",),
  AudibleAlert.prompt: ("prompt.wav",),
  AudibleAlert.promptDistracted: ("prompt_distracted.wav",),
  AudibleAlert.warningSoft: ("warning_soft.wav",),
  AudibleAlert.warningImmediate: ("warning_immediate.wav",),
  AudibleAlert.longEngaged: ("tici_engaged.wav",),
  AudibleAlert.longDisengaged: ("tici_disengaged.wav",),
  AudibleAlert.trafficSignGreen: ("traffic_sign_green.wav",),
  AudibleAlert.trafficSignChanged: ("traffic_sign_changed.wav",),
  AudibleAlert.trafficError: ("audio_traffic_error.wav",),
  AudibleAlert.bsdWarning: ("audio_car_watchout.wav",),
  AudibleAlert.laneChange: ("audio_lane_change.wav",),
  AudibleAlert.stopStop: ("audio_stopstop.wav",),
  AudibleAlert.stopping: ("audio_stopping.wav",),
  AudibleAlert.autoHold: ("audio_auto_hold.wav",),
  AudibleAlert.engage2: ("audio_engage.wav",),
  AudibleAlert.disengage2: ("audio_disengage.wav",),
  AudibleAlert.speedDown: ("audio_speed_down.wav",),
  AudibleAlert.audioTurn: ("audio_turn.wav",),
  AudibleAlert.reverseGear: ("reverse_gear.wav",),
  AudibleAlert.audio1: ("audio_1.wav",),
  AudibleAlert.audio2: ("audio_2.wav",),
  AudibleAlert.audio3: ("audio_3.wav",),
  AudibleAlert.audio4: ("audio_4.wav",),
  AudibleAlert.audio5: ("audio_5.wav",),
  AudibleAlert.audio6: ("audio_6.wav",),
  AudibleAlert.audio7: ("audio_7.wav",),
  AudibleAlert.audio8: ("audio_8.wav",),
  AudibleAlert.audio9: ("audio_9.wav",),
  AudibleAlert.audio10: ("audio_10.wav",),
}.items()}


sound_list: dict[int, tuple[str, int | None, float]] = {
  # AudibleAlert, file name, play count (none for infinite)
  AudibleAlert.engage: ("engage.wav", 1, MAX_VOLUME),
  AudibleAlert.disengage: ("disengage.wav", 1, MAX_VOLUME),
  AudibleAlert.refuse: ("refuse.wav", 1, MAX_VOLUME),

  AudibleAlert.prompt: ("prompt.wav", 1, MAX_VOLUME),
  AudibleAlert.promptRepeat: ("prompt.wav", None, MAX_VOLUME),
  AudibleAlert.promptDistracted: ("prompt_distracted.wav", None, MAX_VOLUME),

  AudibleAlert.warningSoft: ("warning_soft.wav", None, MAX_VOLUME),
  AudibleAlert.warningImmediate: ("warning_immediate.wav", None, MAX_VOLUME),

  AudibleAlert.longEngaged: ("tici_engaged.wav", None, MAX_VOLUME),
  AudibleAlert.longDisengaged: ("tici_disengaged.wav", None, MAX_VOLUME),
  AudibleAlert.trafficSignGreen: ("traffic_sign_green.wav", None, MAX_VOLUME),
  AudibleAlert.trafficSignChanged: ("traffic_sign_changed.wav", None, MAX_VOLUME),
  AudibleAlert.trafficError: ("audio_traffic_error.wav", None, MAX_VOLUME),
  AudibleAlert.bsdWarning: ("audio_car_watchout.wav", None, MAX_VOLUME),
  AudibleAlert.laneChange: ("audio_lane_change.wav", None, MAX_VOLUME),
  AudibleAlert.stopStop: ("audio_stopstop.wav", None, MAX_VOLUME),
  AudibleAlert.stopping: ("audio_stopping.wav", None, MAX_VOLUME),
  AudibleAlert.autoHold: ("audio_auto_hold.wav", None, MAX_VOLUME),
  AudibleAlert.engage2: ("audio_engage.wav", None, MAX_VOLUME),
  AudibleAlert.disengage2:  ("audio_disengage.wav", None, MAX_VOLUME),
  AudibleAlert.speedDown:  ("audio_speed_down.wav", None, MAX_VOLUME),
  AudibleAlert.audioTurn: ("audio_turn.wav", None, MAX_VOLUME),
  AudibleAlert.reverseGear: ("reverse_gear.wav", 1, MAX_VOLUME),
  AudibleAlert.audio1: ("audio_1.wav", None, MAX_VOLUME),
  AudibleAlert.audio2: ("audio_2.wav", None, MAX_VOLUME),
  AudibleAlert.audio3: ("audio_3.wav", None, MAX_VOLUME),
  AudibleAlert.audio4: ("audio_4.wav", None, MAX_VOLUME),
  AudibleAlert.audio5: ("audio_5.wav", None, MAX_VOLUME),
  AudibleAlert.audio6: ("audio_6.wav", None, MAX_VOLUME),
  AudibleAlert.audio7: ("audio_7.wav", None, MAX_VOLUME),
  AudibleAlert.audio8: ("audio_8.wav", None, MAX_VOLUME),
  AudibleAlert.audio9: ("audio_9.wav", None, MAX_VOLUME),
  AudibleAlert.audio10: ("audio_10.wav", None, MAX_VOLUME),
  AudibleAlert.radarCutin: ("prompt.wav", 1, MAX_VOLUME),
  AudibleAlert.systemReady: ("prompt.wav", 1, MAX_VOLUME),
}
if HARDWARE.get_device_type() == "tizi":
  sound_list.update({
    AudibleAlert.engage: ("engage_tizi.wav", 1, MAX_VOLUME),
    AudibleAlert.disengage: ("disengage_tizi.wav", 1, MAX_VOLUME),
  })

def _param_string(value) -> str:
  if isinstance(value, (bytes, bytearray, memoryview)):
    return bytes(value).decode("utf-8", errors="replace")
  return str(value or "")

def read_sound_language_setting(params: Params) -> str:
  sound_lang = _param_string(params.get("SoundLanguageSetting", return_default=True)).strip()
  if sound_lang and sound_lang.lower() != "auto":
    return sound_lang
  return _param_string(params.get("LanguageSetting", return_default=True)).strip() or "en"

def sound_asset_dir_for_language(lang: str | bytes | None) -> str:
  if isinstance(lang, (bytes, bytearray, memoryview)):
    raw = bytes(lang).decode("utf-8", errors="replace")
  else:
    raw = str(lang or "")
  normalized = raw.strip().replace("_", "-").lower()
  if normalized.startswith("main-"):
    normalized = normalized[5:]
  if normalized == "ko" or normalized.startswith("ko-"):
    return "sounds"
  if normalized in ("zh-chs", "zh-hans") or normalized.startswith("zh"):
    return "sounds_chs"
  return "sounds_eng"

def resolve_sound_path(sound_dir: str, fallback_dir: str, filename: str) -> str:
  path = os.path.join(sound_dir, filename)
  if os.path.exists(path):
    return path

  fallback_path = os.path.join(fallback_dir, filename)
  if os.path.exists(fallback_path):
    return fallback_path

  prompt_path = os.path.join(fallback_dir, "prompt.wav")
  if os.path.exists(prompt_path):
    cloudlog.error(f"soundd missing asset {filename}, using prompt.wav")
    return prompt_path

  raise FileNotFoundError(f"soundd missing assets: {path}, {fallback_path}, and {prompt_path}")

def check_selfdrive_timeout_alert(sm):
  ss_missing = time.monotonic() - sm.recv_time['selfdriveState']

  if ss_missing > SELFDRIVE_STATE_TIMEOUT:
    if sm['selfdriveState'].enabled and (ss_missing - SELFDRIVE_STATE_TIMEOUT) < 10:
      return True

  return False


def dm_warning_volume(alert, alert_type, volume):
  """Protect DM's two audible stages at the final PCM gain, not its shared asset.

  Event stage 1 is visual-only; stage 2 is the first sound and stage 3 is final.
  Other events (including navigation) reuse these sounds without DM's gain rule.
  """
  if alert_type in ('driverDistracted3/permanent', 'driverUnresponsive3/permanent') and alert == AudibleAlert.warningImmediate:
    return MAX_VOLUME
  if alert_type in ('driverDistracted2/permanent', 'driverUnresponsive2/permanent') and alert == AudibleAlert.promptDistracted:
    return max(0.7, volume)
  return volume

def linear_resample(samples, original_rate, new_rate):
    if original_rate == new_rate:
        return samples

    # Calculate the resampling factor and the number of samples in the resampled signal
    resampling_factor = float(new_rate) / original_rate
    num_resampled_samples = int(len(samples) * resampling_factor)

    # Create the resampled signal array
    resampled = np.zeros(num_resampled_samples, dtype=np.float32)

    for i in range(num_resampled_samples):
        # Calculate the original sample index
        orig_index = i / resampling_factor

        # Find the two nearest original samples
        lower_index = int(orig_index)
        upper_index = min(lower_index + 1, len(samples) - 1)

        # Perform linear interpolation
        resampled[i] = (samples[lower_index] * (upper_index - orig_index) +
                        samples[upper_index] * (orig_index - lower_index))

    return resampled


class Soundd:
  def __init__(self):
    self.params = Params()
    self.ambient_volume = MIN_VOLUME
    self.update_volume_settings()
    self.carrot_count_down = 0

    self.lang = read_sound_language_setting(self.params)
    self.next_language_check_time = 0.0
    self.load_sounds()

    self.current_alert = AudibleAlert.none
    self.current_alert_type = ""
    self.current_sound_frame = 0

    self._preview_active = False
    self._preview_data: np.ndarray | None = None
    self._preview_frame = 0
    self._preview_gain = 0.0
    self._preview_file = ""
    self._preview_req_mtime_ns: int | None = None
    self._preview_last_seq: object = None
    self._ambient_saved_at = 0.0

    self.selfdrive_timeout_alert = False

    self.spl_filter_weighted = FirstOrderFilter(0, 2.5, FILTER_DT, initialized=False)

  def update_volume_settings(self) -> None:
    # The manager imports soundd before forking. Keep user gains out of the cached WAVs
    # and read Params on the control thread, never in the audio callback.
    master = self.params.get("SoundVolumeAdjust", return_default=True)
    engage = self.params.get("SoundVolumeAdjustEngage", return_default=True)
    self.current_volume = self.ambient_volume * (100 if master is None else float(master)) / 100.
    self.engage_volume = (10 if engage is None else float(engage)) / 100.

  def load_sounds(self):
    self.loaded_sounds: dict[int, np.ndarray] = {}
    sound_dir = os.path.join(BASEDIR, "openpilot", "selfdrive", "assets", sound_asset_dir_for_language(self.lang))
    fallback_dir = os.path.join(BASEDIR, "openpilot", "selfdrive", "assets", "sounds_eng")

    # Load all sounds
    for sound in sound_list:
      filename, play_count, volume = sound_list[sound]
      path = resolve_sound_path(sound_dir, fallback_dir, filename)
      wavefile = wave.open(path, 'r')

      #assert wavefile.getnchannels() == 1
      assert wavefile.getsampwidth() == 2
      #assert wavefile.getframerate() == SAMPLE_RATE

      actual_sample_rate = wavefile.getframerate()

      nchannels = wavefile.getnchannels()
      #print("nchannels=", nchannels, ",sound=", sound_list[sound])
      assert nchannels in [1,2]
      #print("loading...")

      length = wavefile.getnframes()
      frames = wavefile.readframes(length)
      samples = np.frombuffer(frames, dtype=np.int16)

      if nchannels == 2:
        samples = samples[0::2] / 2 + samples[1::2] / 2

      resampled_samples = linear_resample(samples, actual_sample_rate, SAMPLE_RATE) * volume

      self.loaded_sounds[sound] = resampled_samples.astype(np.float32) / (2**16/2)

  def update_language(self) -> None:
    now = time.monotonic()
    if now < self.next_language_check_time:
      return
    self.next_language_check_time = now + 1.0

    lang = read_sound_language_setting(self.params)
    if lang == self.lang:
      return
    self.lang = lang
    self.load_sounds()
    self.current_sound_frame = 0
    cloudlog.info(f"soundd language changed: {self.lang} ({sound_asset_dir_for_language(self.lang)})")

  def get_sound_data(self, frames): # get "frames" worth of data from the current alert sound, looping when required

    ret = np.zeros(frames, dtype=np.float32)
    alert, alert_type, volume = self.current_alert, self.current_alert_type, self.current_volume

    if alert != AudibleAlert.none:
      # Real driving alerts always preempt preview playback immediately.
      if getattr(self, "_preview_active", False):
        self._preview_active = False
        self._preview_data = None
      if alert in ENGAGE_VOLUME_ALERTS:
        volume *= self.engage_volume
      num_loops = sound_list[alert][1]
      sound_data = self.loaded_sounds[alert]
      written_frames = 0

      current_sound_frame = self.current_sound_frame % len(sound_data)
      loops = self.current_sound_frame // len(sound_data)

      while written_frames < frames and (num_loops is None or loops < num_loops):
        available_frames = sound_data.shape[0] - current_sound_frame
        frames_to_write = min(available_frames, frames - written_frames)
        ret[written_frames:written_frames+frames_to_write] = sound_data[current_sound_frame:current_sound_frame+frames_to_write]
        written_frames += frames_to_write
        self.current_sound_frame += frames_to_write

      return ret * dm_warning_volume(alert, alert_type, volume)

    if getattr(self, "_preview_active", False) and getattr(self, "_preview_data", None) is not None:
      preview_data = self._preview_data
      start = self._preview_frame
      remaining = preview_data.shape[0] - start
      if remaining > 0:
        n = min(frames, remaining)
        ret[:n] = preview_data[start:start + n] * self._preview_gain
        self._preview_frame = start + n
      if self._preview_frame >= preview_data.shape[0]:
        self._preview_active = False
        self._preview_data = None
      return ret

    return ret

  def callback(self, data_out: np.ndarray, frames: int, time, status) -> None:
    if status:
      cloudlog.warning(f"soundd stream over/underflow: {status}")

    data_out[:frames, 0] = self.get_sound_data(frames)

  def update_alert(self, new_alert, alert_type=""):
    if new_alert != AudibleAlert.none and new_alert not in self.loaded_sounds:
      cloudlog.error(f"soundd received unsupported alert {new_alert}")
      new_alert = AudibleAlert.none

    current_alert_played_once = (
      self.current_alert == AudibleAlert.none or
      self.current_alert not in self.loaded_sounds or
      self.current_sound_frame >= len(self.loaded_sounds[self.current_alert])
    )
    if self.current_alert != new_alert and (new_alert != AudibleAlert.none or current_alert_played_once):
      self.current_alert = new_alert
      self.current_sound_frame = 0
      self.current_alert_type = alert_type
    elif self.current_alert == new_alert:
      # The same WAV may now belong to a different event; do not retain DM gain.
      self.current_alert_type = alert_type

  def update_carrot_alert(self, sm, new_alert):
    if new_alert == AudibleAlert.none:
      # The event lasts 0.2s, but the spoken lane announcement is longer.
      # Let it finish once before navigation countdown replaces it. Real
      # selfdrive alerts still interrupt immediately through the normal path.
      if (self.current_alert == AudibleAlert.laneChange and self.current_alert in self.loaded_sounds and
          self.current_sound_frame < len(self.loaded_sounds[self.current_alert])):
        return new_alert
      count_down = sm['carrotMan'].leftSec
      if self.carrot_count_down != count_down:
        self.carrot_count_down = count_down
        if count_down == 0:
          new_alert = AudibleAlert.longDisengaged
        elif 0 < count_down <= 10:
          new_alert = getattr(AudibleAlert, f'audio{count_down}')
        elif count_down == 11:
          new_alert = AudibleAlert.promptDistracted

    return new_alert

  def get_audible_alert(self, sm):
    if sm.updated['selfdriveState'] or sm.updated['carrotMan']:
      new_alert = sm['selfdriveState'].alertSound.raw
      alert_type = sm['selfdriveState'].alertType if new_alert != AudibleAlert.none else ""
      new_alert = self.update_carrot_alert(sm, new_alert)
      self.update_alert(new_alert, alert_type)
    elif check_selfdrive_timeout_alert(sm):
      self.update_alert(AudibleAlert.warningImmediate)
      self.selfdrive_timeout_alert = True
    elif self.selfdrive_timeout_alert:
      self.update_alert(AudibleAlert.none)
      self.selfdrive_timeout_alert = False

  def _write_json_atomic(self, path: str, payload: dict) -> None:
    tmp = f"{path}.tmp.{os.getpid()}"
    try:
      with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=True)
      os.replace(tmp, path)
    except OSError:
      try:
        os.unlink(tmp)
      except OSError:
        pass

  def _load_preview_pcm(self, filename: str) -> np.ndarray | None:
    if not _PREVIEW_SAFE_WAV_RE.match(filename):
      return None
    mapped_alert = _PREVIEW_FILENAME_TO_ALERT.get(filename)
    if mapped_alert is not None and mapped_alert in self.loaded_sounds:
      if sound_list[mapped_alert][0] == filename:
        return self.loaded_sounds[mapped_alert]
    sound_dir = os.path.join(BASEDIR, "openpilot", "selfdrive", "assets", sound_asset_dir_for_language(self.lang))
    fallback_dir = os.path.join(BASEDIR, "openpilot", "selfdrive", "assets", "sounds_eng")
    target = None
    for base in (sound_dir, fallback_dir):
      if not os.path.isdir(base):
        continue
      candidate = os.path.realpath(os.path.join(base, filename))
      if candidate.startswith(os.path.realpath(base) + os.sep) and os.path.isfile(candidate):
        target = candidate
        break
    if target is None:
      return None
    with wave.open(target, "r") as wavefile:
      if wavefile.getsampwidth() != 2:
        return None
      nchannels = wavefile.getnchannels()
      if nchannels not in (1, 2):
        return None
      actual_rate = wavefile.getframerate()
      samples = np.frombuffer(wavefile.readframes(wavefile.getnframes()), dtype=np.int16)
    if nchannels == 2:
      samples = samples[0::2] / 2 + samples[1::2] / 2
    resampled = linear_resample(samples, actual_rate, SAMPLE_RATE)
    return resampled.astype(np.float32) / (2**16 / 2)

  def _handle_preview_request(self) -> None:
    try:
      st = os.stat(_PREVIEW_REQ_PATH)
    except OSError:
      return
    if self._preview_req_mtime_ns == st.st_mtime_ns:
      return
    self._preview_req_mtime_ns = st.st_mtime_ns
    try:
      with open(_PREVIEW_REQ_PATH, "r", encoding="utf-8") as f:
        req = json.load(f)
    except (OSError, ValueError):
      return
    if not isinstance(req, dict):
      return
    seq = req.get("seq")
    if seq is None or seq == self._preview_last_seq:
      return
    self._preview_last_seq = seq
    ts = float(req.get("ts") or 0.0)
    if ts > 0 and (time.time() - ts) > _PREVIEW_MAX_AGE_S:
      return

    if req.get("stop"):
      self._preview_active = False
      self._preview_data = None
      self._write_json_atomic(_PREVIEW_ACK_PATH, {"seq": seq, "ok": True, "stopped": True, "via": "soundd"})
      return

    if self.current_alert != AudibleAlert.none:
      self._write_json_atomic(_PREVIEW_ACK_PATH, {
        "seq": seq,
        "ok": False,
        "status": 409,
        "error": "실제 주행 경고음 재생 중입니다. 잠시 후 다시 시도해 주세요.",
      })
      return

    filename = str(req.get("file") or "").strip()
    try:
      pcm = self._load_preview_pcm(filename)
    except Exception as exc:
      self._write_json_atomic(_PREVIEW_ACK_PATH, {"seq": seq, "ok": False, "status": 500, "error": f"음원 로드 실패 ({exc})"})
      return
    if pcm is None or pcm.size == 0:
      self._write_json_atomic(_PREVIEW_ACK_PATH, {"seq": seq, "ok": False, "status": 404, "error": "음원 파일을 찾을 수 없습니다."})
      return

    try:
      vol = max(0.0, min(300.0, float(req.get("volume", 100))))
      eng = max(0.0, min(300.0, float(req.get("engage_volume", 10))))
      use_live = bool(req.get("use_live_ambient", True))
      amb_vol = float(self.ambient_volume) if use_live else max(0.05, min(1.0, float(req.get("ambient_scale", 1.0))))
    except (TypeError, ValueError):
      self._write_json_atomic(_PREVIEW_ACK_PATH, {"seq": seq, "ok": False, "status": 400, "error": "볼륨 값을 확인해 주세요."})
      return

    is_eng = filename in ENGAGE_VOLUME_FILES
    gain = (vol / 100.0) * (eng / 100.0 if is_eng else 1.0) * amb_vol
    scaled = pcm * gain
    abs_scaled = np.abs(scaled)
    peak = float(np.max(abs_scaled)) if abs_scaled.size else 0.0
    clipped = int(np.sum(abs_scaled > 1.0))
    peak_db = round(20.0 * math.log10(peak), 1) if peak > 0.0 else -96.0
    ambient_db = round(float(self.spl_filter_weighted.x), 1) if self.spl_filter_weighted.initialized else None

    self._preview_data = pcm
    self._preview_frame = 0
    self._preview_gain = gain
    self._preview_file = filename
    self._preview_active = True

    self._write_json_atomic(_PREVIEW_ACK_PATH, {
      "seq": seq,
      "ok": True,
      "file": filename,
      "via": "soundd",
      "uses_engage_volume": is_eng,
      "ambient_volume": round(amb_vol, 4),
      "ambient_db": ambient_db,
      "ambient_live": bool(use_live and self.spl_filter_weighted.initialized),
      "gain": round(gain, 6),
      "peak_db": peak_db,
      "peak_pct": round(min(peak, 1.0) * 100.0, 1),
      "clipped_samples": clipped,
    })

  def calculate_volume(self, weighted_db):
    volume = ((weighted_db - AMBIENT_DB) / DB_SCALE) * (MAX_VOLUME - MIN_VOLUME) + MIN_VOLUME
    return math.pow(VOLUME_BASE, (np.clip(volume, MIN_VOLUME, MAX_VOLUME) - 1))

  @retry(attempts=10, delay=3)
  def get_stream(self, sd):
    # reload sounddevice to reinitialize portaudio
    sd._terminate()
    sd._initialize()
    return sd.OutputStream(channels=1, samplerate=SAMPLE_RATE, callback=self.callback, blocksize=SAMPLE_BUFFER)

  def soundd_thread(self):
    # sounddevice must be imported after forking processes
    import sounddevice as sd

    sm = messaging.SubMaster(['selfdriveState', 'soundPressure', 'carrotMan', 'carState'])
    cruise_main_toggle = CruiseMainOpenpilotToggle(ButtonType.mainCruise)

    with self.get_stream(sd) as stream:
      rk = Ratekeeper(20)

      cloudlog.info(f"soundd stream started: {stream.samplerate=} {stream.channels=} {stream.dtype=} {stream.device=}, {stream.blocksize=}")
      print(f"soundd stream started: {stream.samplerate=} {stream.channels=} {stream.dtype=} {stream.device=}, {stream.blocksize=}")
      while True:
        sm.update(0)
        self.update_language()

        if sm.updated['soundPressure'] and self.current_alert == AudibleAlert.none: # only update volume filter when not playing alert
          self.spl_filter_weighted.update(sm["soundPressure"].soundPressureWeightedDb)
          self.ambient_volume = self.calculate_volume(float(self.spl_filter_weighted.x))
          now_m = time.monotonic()
          if now_m - self._ambient_saved_at >= 5.0:
            self._ambient_saved_at = now_m
            self._write_json_atomic(_AMBIENT_CACHE_PATH, {
              "db": round(float(self.spl_filter_weighted.x), 1),
              "ambient_volume": round(float(self.ambient_volume), 4),
              "updated_at": time.time(),
            })
        self.update_volume_settings()

        if cruise_main_toggle.update(sm['carState'].buttonEvents, sm['selfdriveState'].enabled):
          self.update_alert(AudibleAlert.prompt)
        else:
          self.get_audible_alert(sm)

        self._handle_preview_request()

        rk.keep_time()

        assert stream.active


def main():
  s = Soundd()
  s.soundd_thread()


if __name__ == "__main__":
  main()
