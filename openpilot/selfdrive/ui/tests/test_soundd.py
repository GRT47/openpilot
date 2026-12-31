from openpilot.cereal import car
from openpilot.cereal import messaging
from openpilot.cereal.messaging import SubMaster, PubMaster
from openpilot.selfdrive.ui.soundd import (
  MIN_VOLUME,
  SELFDRIVE_STATE_TIMEOUT,
  Soundd,
  check_selfdrive_timeout_alert,
  resolve_sound_path,
  sound_list,
  dm_warning_volume,
)

import os
import logging
import time
import wave
import numpy as np
import pytest
from types import SimpleNamespace

from openpilot.common.basedir import BASEDIR

AudibleAlert = car.CarControl.HUDControl.AudibleAlert


class _SoundSubMaster:
  def __init__(self, countdown, *, selfdrive_updated=False, carrot_updated=True):
    self.updated = {"selfdriveState": selfdrive_updated, "carrotMan": carrot_updated}
    self.services = {
      "selfdriveState": SimpleNamespace(alertSound=SimpleNamespace(raw=AudibleAlert.none), alertType=""),
      "carrotMan": SimpleNamespace(leftSec=countdown),
    }

  def __getitem__(self, service):
    return self.services[service]


class TestSoundd:
  @pytest.fixture(autouse=True)
  def local_logging(self, monkeypatch):
    monkeypatch.setattr('openpilot.selfdrive.ui.soundd.cloudlog', logging.getLogger('test.soundd'))

  def test_live_engage_volume_uses_cached_pcm_once(self, monkeypatch, tmp_path):
    settings = {"SoundLanguageSetting": "ko", "SoundVolumeAdjust": 50, "SoundVolumeAdjustEngage": 0}
    params = SimpleNamespace(get=lambda key, **kwargs: settings.get(key))
    monkeypatch.setattr("openpilot.selfdrive.ui.soundd.Params", lambda: params)
    path = str(tmp_path / "sound.wav")
    with wave.open(path, "wb") as wav:
      wav.setparams((1, 2, 48000, 0, "NONE", ""))
      wav.writeframes(np.full(16, 16384, dtype="<i2").tobytes())
    monkeypatch.setattr("openpilot.selfdrive.ui.soundd.resolve_sound_path", lambda *args: path)

    soundd = Soundd()
    soundd.update_alert(AudibleAlert.engage)
    np.testing.assert_allclose(soundd.get_sound_data(4), 0.)
    settings["SoundVolumeAdjustEngage"] = 80
    soundd.update_volume_settings()
    # The same playing sound and subsequent chimes use the new gain without reloading.
    for alert in (AudibleAlert.engage, AudibleAlert.disengage, AudibleAlert.reverseGear):
      soundd.update_alert(alert)
      np.testing.assert_allclose(soundd.get_sound_data(4), .5 * MIN_VOLUME * .5 * .8)
    for alert in (AudibleAlert.engage2, AudibleAlert.disengage2, AudibleAlert.prompt, AudibleAlert.warningSoft):
      soundd.update_alert(alert)
      np.testing.assert_allclose(soundd.get_sound_data(4), .5 * MIN_VOLUME * .5)

    settings.clear()
    soundd.update_volume_settings()
    soundd.update_alert(AudibleAlert.engage)
    np.testing.assert_allclose(soundd.get_sound_data(4), .5 * MIN_VOLUME * .1)

  @pytest.mark.parametrize('name', ['driverDistracted', 'driverUnresponsive'])
  @pytest.mark.parametrize('volume', [0., 0.05, 0.69, 0.7, 0.85, 1., 1.5])
  @pytest.mark.parametrize('stage', [2, 3])
  def test_dm_warning_gain_reaches_pcm_even_with_user_mute(self, name, volume, stage):
    soundd = Soundd.__new__(Soundd)
    alert = AudibleAlert.promptDistracted if stage == 2 else AudibleAlert.warningImmediate
    soundd.current_alert = AudibleAlert.none
    soundd.current_alert_type = ''
    soundd.current_sound_frame = 0
    soundd.current_volume = volume
    samples = np.array([0.1, -0.3, 0.2, -0.4], dtype=np.float32)
    soundd.loaded_sounds = {alert: samples}
    sm = _SoundSubMaster(0, selfdrive_updated=True)
    sm['selfdriveState'].alertSound.raw = alert
    sm['selfdriveState'].alertType = f'{name}{stage}/permanent'
    soundd.get_audible_alert(sm)
    expected = max(0.7, volume) if stage == 2 else 1.
    np.testing.assert_allclose(soundd.get_sound_data(4), samples * expected)

  @pytest.mark.parametrize('volume', [0., 0.2, 0.9, 1.5])
  @pytest.mark.parametrize('alert', [AudibleAlert.promptDistracted, AudibleAlert.warningImmediate, AudibleAlert.prompt])
  def test_non_dm_sounds_keep_normal_volume(self, volume, alert):
    assert dm_warning_volume(alert, '', volume) == volume
    assert dm_warning_volume(alert, 'controlsMismatch/immediateDisable', volume) == volume
    assert dm_warning_volume(alert, 'driverDistracted1/permanent', volume) == volume

  def test_reused_wav_and_navigation_do_not_inherit_dm_gain(self):
    soundd = Soundd.__new__(Soundd)
    soundd.current_alert = AudibleAlert.none
    soundd.current_alert_type = ''
    soundd.current_sound_frame = 0
    soundd.loaded_sounds = {AudibleAlert.promptDistracted: np.ones(4, dtype=np.float32)}
    soundd.current_volume = 0.1
    soundd.carrot_count_down = 100
    soundd.update_alert(AudibleAlert.promptDistracted, 'driverDistracted2/permanent')
    soundd.update_alert(AudibleAlert.none)
    # Still finish the existing sound using its original DM floor.
    np.testing.assert_allclose(soundd.get_sound_data(4), .7)
    sm = _SoundSubMaster(11)
    sm['selfdriveState'].alertType = 'driverDistracted2/permanent'
    soundd.get_audible_alert(sm)
    assert soundd.current_alert_type == ''
    np.testing.assert_allclose(soundd.get_sound_data(4), .1)

  def test_countdown_reacts_to_carrot_man_update_without_selfdrive_update(self):
    soundd = Soundd.__new__(Soundd)
    soundd.carrot_count_down = 100
    soundd.current_alert = AudibleAlert.none
    soundd.current_sound_frame = 0
    soundd.loaded_sounds = {AudibleAlert.audio10: [0] * 10}

    soundd.get_audible_alert(_SoundSubMaster(10))

    assert soundd.carrot_count_down == 10
    assert soundd.current_alert == AudibleAlert.audio10

  def test_countdown_reset_allows_same_number_for_next_camera(self):
    soundd = Soundd.__new__(Soundd)
    soundd.carrot_count_down = 5
    soundd.current_alert = AudibleAlert.audio5
    soundd.current_sound_frame = 10
    soundd.loaded_sounds = {AudibleAlert.audio5: [0] * 10}

    soundd.get_audible_alert(_SoundSubMaster(100))
    assert soundd.carrot_count_down == 100
    assert soundd.current_alert == AudibleAlert.none

    soundd.get_audible_alert(_SoundSubMaster(5))
    assert soundd.carrot_count_down == 5
    assert soundd.current_alert == AudibleAlert.audio5

  def test_missing_sound_asset_falls_back_to_english_prompt(self, tmp_path):
    sound_dir = tmp_path / "sounds"
    fallback_dir = tmp_path / "sounds_eng"
    sound_dir.mkdir()
    fallback_dir.mkdir()
    prompt_path = fallback_dir / "prompt.wav"
    prompt_path.touch()

    assert resolve_sound_path(str(sound_dir), str(fallback_dir), "missing.wav") == str(prompt_path)

  def test_radar_alert_sound_assets(self):
    expected = {
      AudibleAlert.radarCutin: ("prompt.wav", 1.506),
      AudibleAlert.systemReady: ("prompt.wav", 1.506),
    }
    sound_dir = os.path.join(BASEDIR, "openpilot", "selfdrive", "assets", "sounds_eng")

    for alert, (filename, duration) in expected.items():
      assert sound_list[alert][:2] == (filename, 1)
      with wave.open(os.path.join(sound_dir, filename), "rb") as sound:
        assert sound.getnchannels() == 1
        assert sound.getsampwidth() == 2
        assert sound.getframerate() == 48000
        assert abs(sound.getnframes() / sound.getframerate() - duration) < 0.001

  def test_ready_chime_plays_once_and_warning_interrupts_it(self):
    soundd = Soundd.__new__(Soundd)
    soundd.current_alert = AudibleAlert.none
    soundd.current_alert_type = ''
    soundd.current_sound_frame = 0
    soundd.current_volume = 0.2
    soundd.loaded_sounds = {
      AudibleAlert.systemReady: np.ones(4, dtype=np.float32),
      AudibleAlert.warningImmediate: np.ones(4, dtype=np.float32),
    }
    soundd.update_alert(AudibleAlert.systemReady, 'systemReady/permanent')
    soundd.update_alert(AudibleAlert.none)
    np.testing.assert_allclose(soundd.get_sound_data(4), .2)
    np.testing.assert_allclose(soundd.get_sound_data(4), 0.)
    soundd.update_alert(AudibleAlert.none)
    soundd.update_alert(AudibleAlert.systemReady, 'systemReady/permanent')
    soundd.get_sound_data(1)
    soundd.update_alert(AudibleAlert.warningImmediate, 'driverDistracted3/permanent')
    np.testing.assert_allclose(soundd.get_sound_data(4), 1.)

  def test_completed_one_shot_alert_returns_to_none(self):
    soundd = Soundd.__new__(Soundd)
    soundd.current_alert = AudibleAlert.radarCutin
    soundd.current_sound_frame = 10
    soundd.loaded_sounds = {AudibleAlert.radarCutin: [0] * 10}

    soundd.update_alert(AudibleAlert.none)

    assert soundd.current_alert == AudibleAlert.none
    assert soundd.current_sound_frame == 0

  def test_navigation_countdown_waits_for_lane_sentence_but_uses_latest_count(self):
    soundd = Soundd.__new__(Soundd)
    soundd.current_alert = AudibleAlert.laneChange
    soundd.current_alert_type = 'audioLaneChange/warning'
    soundd.current_sound_frame = 0
    soundd.current_volume = 1.
    soundd.carrot_count_down = 100
    samples = np.ones(100, dtype=np.float32)
    soundd.loaded_sounds = {AudibleAlert.laneChange: samples, AudibleAlert.audio5: samples}
    soundd.get_sound_data(20)  # The short selfdrive event has already ended.
    soundd.get_audible_alert(_SoundSubMaster(7))
    assert soundd.current_alert == AudibleAlert.laneChange
    assert soundd.current_sound_frame == 20
    soundd.get_sound_data(80)
    soundd.get_audible_alert(_SoundSubMaster(5))
    assert soundd.current_alert == AudibleAlert.audio5
    assert soundd.carrot_count_down == 5

  def test_urgent_alert_still_interrupts_lane_sentence(self):
    soundd = Soundd.__new__(Soundd)
    soundd.current_alert = AudibleAlert.laneChange
    soundd.current_alert_type = 'audioLaneChange/warning'
    soundd.current_sound_frame = 20
    soundd.carrot_count_down = 100
    soundd.loaded_sounds = {AudibleAlert.laneChange: [0] * 100, AudibleAlert.warningImmediate: [0] * 100}
    sm = _SoundSubMaster(7)
    sm['selfdriveState'].alertSound = SimpleNamespace(raw=AudibleAlert.warningImmediate)
    sm['selfdriveState'].alertType = 'driverDistracted3/permanent'
    soundd.get_audible_alert(sm)
    assert soundd.current_alert == AudibleAlert.warningImmediate
    assert soundd.current_sound_frame == 0

  def test_preview_uses_live_ambient_and_real_alert_preempts_it(self, monkeypatch, tmp_path):
    req_path = tmp_path / "req.json"
    ack_path = tmp_path / "ack.json"
    monkeypatch.setattr("openpilot.selfdrive.ui.soundd._PREVIEW_REQ_PATH", str(req_path))
    monkeypatch.setattr("openpilot.selfdrive.ui.soundd._PREVIEW_ACK_PATH", str(ack_path))
    import json as _json
    soundd = Soundd.__new__(Soundd)
    soundd.current_alert = AudibleAlert.none
    soundd.current_alert_type = ''
    soundd.current_sound_frame = 0
    soundd.current_volume = 0.25
    soundd.ambient_volume = 0.22
    soundd.engage_volume = 0.5
    soundd.lang = "ko"
    soundd.spl_filter_weighted = SimpleNamespace(initialized=True, x=37.3)
    soundd.loaded_sounds = {
      AudibleAlert.prompt: np.full(8, 0.5, dtype=np.float32),
      AudibleAlert.warningImmediate: np.ones(8, dtype=np.float32),
    }
    soundd._preview_active = False
    soundd._preview_data = None
    soundd._preview_frame = 0
    soundd._preview_gain = 0.0
    soundd._preview_file = ""
    soundd._preview_req_mtime_ns = None
    soundd._preview_last_seq = None

    req_path.write_text(_json.dumps({
      "seq": 101,
      "ts": time.time(),
      "file": "prompt.wav",
      "volume": 100,
      "engage_volume": 50,
      "use_live_ambient": True,
    }), encoding="utf-8")
    soundd._handle_preview_request()
    ack = _json.loads(ack_path.read_text(encoding="utf-8"))
    assert ack["ok"] and ack["via"] == "soundd" and abs(ack["gain"] - 0.22) < 1e-5
    np.testing.assert_allclose(soundd.get_sound_data(4), 0.5 * 0.22)

    # Real alert must immediately preempt remaining preview frames
    soundd.update_alert(AudibleAlert.warningImmediate, "driverDistracted3/permanent")
    np.testing.assert_allclose(soundd.get_sound_data(4), 1.0)
    assert not soundd._preview_active

  def test_unsupported_alert_is_ignored(self):
    soundd = Soundd.__new__(Soundd)
    soundd.current_alert = AudibleAlert.none
    soundd.current_sound_frame = 0
    soundd.loaded_sounds = {}

    soundd.update_alert(AudibleAlert.radarStationaryLead)

    assert soundd.current_alert == AudibleAlert.none

  def test_check_selfdrive_timeout_alert(self):
    sm = SubMaster(['selfdriveState'])
    pm = PubMaster(['selfdriveState'])

    for _ in range(100):
      cs = messaging.new_message('selfdriveState')
      cs.selfdriveState.enabled = True

      pm.send("selfdriveState", cs)

      time.sleep(0.01)

      sm.update(0)

      assert not check_selfdrive_timeout_alert(sm)

    for _ in range(SELFDRIVE_STATE_TIMEOUT * 110):
      sm.update(0)
      time.sleep(0.01)

    assert check_selfdrive_timeout_alert(sm)

  # TODO: add test with micd for checking that soundd actually outputs sounds

