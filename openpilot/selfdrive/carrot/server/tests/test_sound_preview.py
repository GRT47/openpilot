import json
import subprocess
import tempfile
import threading
import unittest
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from openpilot.selfdrive.carrot.server import sound_preview as preview


class TestSoundPreview(unittest.TestCase):
  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    self.root = Path(tmp.name)
    self.enterContext(patch.object(preview, "_PARAMS_DIR", tmp.name))
    self.enterContext(patch.object(preview, "_ASSETS_DIR", tmp.name))
    self.enterContext(patch.object(preview, "_AMBIENT_CACHE_PATH", str(self.root / "ambient.json")))
    self.enterContext(patch.object(preview, "_PREVIEW_REQ_PATH", str(self.root / "req.json")))
    self.enterContext(patch.object(preview, "_PREVIEW_ACK_PATH", str(self.root / "ack.json")))
    self.enterContext(patch.object(preview, "_is_soundd_running", return_value=False))
    self.enterContext(patch.object(preview.shutil, "which", return_value="aplay"))
    self.popen = self.enterContext(patch.object(preview.subprocess, "Popen"))
    self.proc = self.popen.return_value
    self.proc.returncode = 0
    self.proc.communicate.return_value = (None, b"")
    self.addCleanup(preview.stop_playback)
    (self.root / "IsOffroad").write_text("1")
    (self.root / "sounds_eng").mkdir()
    for name in ("engage.wav", "prompt.wav"):
      with wave.open(str(self.root / "sounds_eng" / name), "wb") as wav:
        wav.setparams((1, 2, 48000, 0, "NONE", ""))
        wav.writeframes(b"\x00\x40" * 100)

  def test_volume_catalog_matches_preview_defaults(self):
    catalog = Path(__file__).resolve().parents[3] / "carrot_settings.json"
    settings = {item["name"]: item for item in json.loads(catalog.read_text(encoding="utf-8"))["params"]}
    state = preview.get_sound_state()
    for name, field, default in (("SoundVolumeAdjust", "volume", 100), ("SoundVolumeAdjustEngage", "engage_volume", 10)):
      item = settings[name]
      self.assertEqual((item["min"], item["max"], item["default"]), (5, 300, default))
      self.assertEqual(state[field], default)

  def test_save_updates_only_requested_volume_and_reads_back(self):
    (self.root / "SoundVolumeAdjustEngage").write_text("0")
    ok, _, state = preview.update_sound_params({"volume": 80})
    self.assertTrue(ok)
    self.assertEqual((state["volume"], state["engage_volume"]), (80, 0))
    self.assertEqual(preview.play_on_device({"file": "engage.wav"})[1]["gain"], 0)
    default_amb = preview.calculate_driving_ambient_volume(preview._DEFAULT_DRIVING_DB, "mici")
    with patch.object(preview, "_detect_device_type", return_value="mici"):
      res = preview.play_on_device({"file": "prompt.wav"})[1]
      self.assertAlmostEqual(res["gain"], round(0.8 * round(default_amb, 4), 6), places=5)
      self.assertAlmostEqual(res["ambient_volume"], round(default_amb, 4), places=4)
    # Explicit override (e.g. 100%) still respected
    self.assertEqual(preview.play_on_device({"file": "prompt.wav", "ambient_scale": 1.0})[1]["gain"], 0.8)
    _, _, state = preview.update_sound_params({"engage_volume": 0})
    self.assertEqual((state["volume"], state["engage_volume"]), (80, 5))
    self.assertEqual((self.root / "SoundVolumeAdjustEngage").read_text(), "5")
    ok, _, state = preview.update_sound_params({"volume": 300, "engage_volume": 350})
    self.assertTrue(ok)
    self.assertEqual((state["volume"], state["engage_volume"]), (300, 300))
    self.assertEqual(preview.play_on_device({"file": "engage.wav", "ambient_scale": 1.0})[1]["gain"], 9.0)

  def test_invalid_second_field_does_not_write_first(self):
    for value in (True, None, "bad", float("nan")):
      ok, _, _ = preview.update_sound_params({"volume": 75, "engage_volume": value})
      self.assertFalse(ok)
      self.assertFalse((self.root / "SoundVolumeAdjust").exists())

  def test_onroad_routes_through_soundd_and_uses_live_ambient(self):
    (self.root / "IsOffroad").write_text("0")
    # Without soundd running -> 503 (never touches aplay)
    self.assertEqual(preview.play_on_device({"file": "engage.wav"})[0], 503)
    self.popen.assert_not_called()

    def fake_ack(seq, timeout_s=1.6):
      req = json.loads((self.root / "req.json").read_text(encoding="utf-8"))
      self.assertEqual(req["seq"], seq)
      self.assertTrue(req["use_live_ambient"])
      return {"seq": seq, "ok": True, "via": "soundd", "file": "engage.wav", "ambient_volume": 0.22, "gain": 0.022, "peak_db": -12.0, "clipped_samples": 0}

    with patch.object(preview, "_is_soundd_running", return_value=True), patch.object(preview, "_wait_preview_ack", side_effect=fake_ack):
      status, data = preview.play_on_device({"file": "engage.wav", "ambient_scale": "driving"})
    self.assertEqual(status, 200)
    self.assertEqual(data["via"], "soundd")
    self.assertEqual(data["ambient_volume"], 0.22)
    self.popen.assert_not_called()

  def test_driving_ambient_curve_matches_device_type(self):
    self.assertAlmostEqual(preview.calculate_driving_ambient_volume(24.0, "mici"), 20 ** -0.9, places=5)
    self.assertAlmostEqual(preview.calculate_driving_ambient_volume(54.0, "mici"), 1.0, places=5)
    self.assertAlmostEqual(preview.calculate_driving_ambient_volume(37.3, "mici"), 0.2229, places=3)
    self.assertAlmostEqual(preview.calculate_driving_ambient_volume(30.0, "tizi"), 10 ** -0.9, places=5)

  def test_aplay_failure_and_cleanup(self):
    self.proc.returncode = 1
    self.proc.communicate.return_value = (None, b"Audio device busy")
    status, data = preview.play_on_device({"file": "engage.wav"})
    self.assertEqual(status, 500)
    self.assertFalse(data["ok"])
    self.assertIn("Audio device busy", data["error"])
    self.assertFalse(Path(self.popen.call_args.args[0][-1]).exists())

  def test_timeout_reaps_player(self):
    self.proc.communicate.side_effect = [subprocess.TimeoutExpired("aplay", 30), (None, b"")]
    status, data = preview.play_on_device({"file": "prompt.wav"})
    self.assertEqual(status, 504)
    self.assertFalse(data["ok"])
    self.proc.kill.assert_called_once()
    self.assertEqual(self.proc.communicate.call_count, 2)

  def test_stop_while_preview_waits(self):
    started, stopped = threading.Event(), threading.Event()
    def wait_for_stop(timeout):
      started.set()
      self.assertTrue(stopped.wait(3))
      return None, b""
    self.proc.communicate.side_effect = wait_for_stop
    self.proc.poll.return_value = None
    self.proc.terminate.side_effect = stopped.set
    with ThreadPoolExecutor(max_workers=1) as pool:
      future = pool.submit(preview.play_on_device, {"file": "engage.wav"})
      self.assertTrue(started.wait(3))
      preview.stop_playback()
      status, data = future.result(timeout=3)
    self.assertEqual(status, 200)
    self.assertTrue(data["cancelled"])
    self.assertEqual(preview.get_sound_state()["playing_file"], "")
