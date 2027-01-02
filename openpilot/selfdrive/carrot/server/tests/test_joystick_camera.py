import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

import numpy as np
from PIL import Image

from openpilot.selfdrive.carrot.server import joystick_camera
from openpilot.tools.joystick.lan_joystick import LanJoystickServer


def padded_nv12(width=80, height=48, stride=96):
  # Red on the left, blue on the right. Both planes have row padding and
  # eight extra rows separate the visible Y plane from the interleaved UV.
  data = np.zeros((height + 8 + height // 2, stride), dtype=np.uint8)
  y = data[:height, :width]
  uv = data[height + 8:, :width].reshape(height // 2, width // 2, 2)
  y[:, :width // 2], y[:, width // 2:] = 82, 41
  uv[:, :width // 4], uv[:, width // 4:] = (90, 240), (240, 110)
  return SimpleNamespace(data=data.ravel(), width=width, height=height, stride=stride, uv_offset=(height + 8) * stride)


class TestPreviewEncoding(unittest.TestCase):
  def test_padded_nv12_preserves_color_and_geometry(self):
    for buf in (padded_nv12(), padded_nv12(1928, 1208, 2048)):
      with self.subTest(width=buf.width), Image.open(BytesIO(joystick_camera.encode_preview(buf))) as image:
        self.assertEqual(image.format, "JPEG")
        self.assertEqual(image.mode, "RGB")
        self.assertLessEqual(image.width, 640)
        self.assertLessEqual(image.height, 480)
        self.assertAlmostEqual(image.width / image.height, buf.width / buf.height, delta=0.08)
        for y in (image.height // 4, 3 * image.height // 4):
          red, green, blue = image.getpixel((image.width // 4, y))
          self.assertGreater(red, max(green, blue) + 100)
          red, green, blue = image.getpixel((3 * image.width // 4, y))
          self.assertGreater(blue, max(green, red) + 100)

  def test_invalid_layouts(self):
    for field, value in (("width", 0), ("height", 47), ("stride", 64), ("uv_offset", 32), ("data", b"short")):
      with self.subTest(field=field), self.assertRaises(ValueError):
        buf = padded_nv12()
        setattr(buf, field, value)
        joystick_camera.encode_preview(buf)


class TestPreviewWorker(unittest.TestCase):
  def test_socket_passes_selected_camera_and_drops_partial_frame(self):
    with TemporaryDirectory() as folder:
      worker = Path(folder) / "worker.py"
      worker.write_text("""
import socket, struct, sys
with socket.socket(fileno=int(sys.argv[2])) as channel:
  payload = sys.argv[1].encode()
  channel.sendall(struct.pack("!QI", 111, len(payload)) + payload)
  channel.sendall(struct.pack("!QI", 222, 12) + b"short")
""")
      with patch.object(joystick_camera, "__file__", str(worker)):
        self.assertEqual(list(joystick_camera._preview_frames("wide")), [(111, b"wide")])


class TestPreviewAccess(unittest.TestCase):
  def setUp(self):
    self.camera = self.enterContext(patch.object(joystick_camera, "_preview_frames"))

  def test_non_front_camera_rejected_before_access_checks(self):
    handler, allowed, enabled = Mock(), Mock(), Mock()
    joystick_camera.serve_preview(handler, {"sid": "session", "camera": "driver"}, allowed, enabled)
    handler._send_json.assert_called_once_with(ANY, status=400)
    allowed.assert_not_called()
    enabled.assert_not_called()
    self.camera.assert_not_called()

  def test_session_and_vision_required_for_both_cameras(self):
    for camera in ("road", "wide"):
      for active, status in ((False, 409), (True, 403)):
        with self.subTest(camera=camera, active=active):
          handler, allowed = Mock(), Mock(return_value=active)
          joystick_camera.serve_preview(handler, {"sid": "session", "camera": camera}, allowed, lambda: False)
          allowed.assert_called_once_with("session")
          handler._send_json.assert_called_once_with(ANY, status=status)
          self.camera.assert_not_called()

  def test_only_fresh_frames_are_sent_as_multipart_jpeg(self):
    handler = Mock(wfile=BytesIO())
    buf = padded_nv12()
    jpeg = joystick_camera.encode_preview(buf)
    self.camera.return_value = ((stamp, jpeg) for stamp in [1_020_000_000, 1_390_000_000])

    with patch.object(joystick_camera, "time") as clock:
      clock.monotonic.return_value = 1.0
      clock.clock_gettime_ns.side_effect = [1_000_000_000, 1_400_000_000, 1_400_000_000]
      body = {"sid": "session", "camera": "wide"}
      joystick_camera.serve_preview(handler, body, lambda sid: not handler.wfile.tell(), lambda: True)

    self.camera.assert_called_once_with("wide")
    handler.send_response.assert_called_once_with(200)
    handler.send_header.assert_any_call("Content-Type", "multipart/x-mixed-replace; boundary=grtframe")
    header, body = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
    jpeg = joystick_camera.encode_preview(buf)
    self.assertTrue(header.startswith(b"--grtframe\r\nContent-Type: image/jpeg\r\n"))
    self.assertIn(f"Content-Length: {len(jpeg)}".encode(), header)
    self.assertIn(b"X-Capture-Ms: 390", header)
    self.assertEqual(body, jpeg + b"\r\n")

  def test_session_lost_during_capture_sends_no_image(self):
    handler = Mock(wfile=BytesIO())
    self.camera.return_value = ((1_010_000_000, b"jpeg") for _ in range(1))
    allowed = Mock(side_effect=[True, False])
    with patch.object(joystick_camera, "time") as clock:
      clock.clock_gettime_ns.return_value = 1_000_000_000
      body = {"sid": "session", "camera": "road"}
      joystick_camera.serve_preview(handler, body, allowed, lambda: True)
    self.camera.assert_called_once_with("road")
    handler.send_response.assert_not_called()
    self.assertEqual(handler.wfile.getvalue(), b"")

  def test_unresponsive_camera_releases_preview_slot(self):
    handler = Mock()
    self.camera.side_effect = TimeoutError
    for camera in ("road", "wide"):
      handler.reset_mock()
      joystick_camera.serve_preview(handler, {"sid": "session", "camera": camera}, lambda sid: True, lambda: True)
      handler._send_json.assert_called_once_with(ANY, status=503)


class TestPreviewSession(unittest.TestCase):
  def setUp(self):
    path = Path(self.enterContext(TemporaryDirectory())) / "joystick.bin"
    self.server = LanJoystickServer(shm_path=str(path))
    self.ip = "192.0.2.1"
    self.sid = self.server.create_session(self.ip, now_mono=10.0)["sid"]

  def test_only_fresh_joystick_packets_grant_and_renew_access(self):
    active = self.server.camera_session_active
    self.assertFalse(active(self.sid, self.ip, now_mono=10.1))
    self.server.process_packet({"t": "joy", "sid": self.sid, "seq": 1}, self.ip, now_mono=10.2)
    self.assertTrue(active(self.sid, self.ip, now_mono=11.1))
    self.assertFalse(active(self.sid, self.ip, now_mono=11.21))
    self.server.process_packet({"t": "joy", "sid": self.sid, "seq": 2}, self.ip, now_mono=11.3)
    self.assertTrue(active(self.sid, self.ip, now_mono=11.4))
    self.server.process_packet({"t": "bye", "sid": self.sid}, self.ip, now_mono=11.5)
    self.assertFalse(active(self.sid, self.ip, now_mono=11.6))

  def test_preview_requires_current_session_and_original_client(self):
    other = "192.0.2.2"
    active = self.server.camera_session_active
    self.server.process_packet({"t": "joy", "sid": self.sid, "seq": 1}, self.ip, now_mono=10.1)
    self.assertFalse(active(self.sid, other, now_mono=10.2))
    sid = self.server.create_session(other, now_mono=10.3)["sid"]
    self.server.process_packet({"t": "joy", "sid": sid, "seq": 1}, other, now_mono=10.4)
    self.assertTrue(active(sid, other, now_mono=10.5))
    self.assertFalse(active(self.sid, self.ip, now_mono=10.5))
    self.server.process_packet({"t": "joy", "sid": sid, "seq": 2}, self.ip, now_mono=10.6)
    self.assertFalse(active(sid, self.ip, now_mono=10.7))
