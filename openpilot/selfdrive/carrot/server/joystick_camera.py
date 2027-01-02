"""One on-demand front camera preview, independent of the joystick packet loop."""
from __future__ import annotations

import io
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing

_PREVIEW_SLOT = threading.BoundedSemaphore(1)
_FRAME_INTERVAL = 0.1
_MAX_FRAME_BYTES = 384 * 1024


def encode_preview(buf) -> bytes:
  """Subsample the visible NV12 planes directly, without making a full-size RGB copy."""
  import numpy as np
  from PIL import Image

  w, h, stride, uv = buf.width, buf.height, buf.stride, buf.uv_offset
  if w < 2 or h < 2 or w % 2 or h % 2 or stride < w or uv < stride * h:
    raise ValueError("invalid NV12 layout")
  data = np.frombuffer(buf.data, dtype=np.uint8)
  if data.size < uv + stride * (h // 2):
    raise ValueError("short NV12 frame")
  y = data[:stride * h].reshape(h, stride)[:, :w]
  chroma = data[uv:uv + stride * (h // 2)].reshape(h // 2, stride)[:, :w]
  # An even step samples the same UV pair as each Y sample. Cap output at 640 x 480.
  step = 2 * max(1, (w + 1279) // 1280, (h + 959) // 960)
  pixels = np.stack((y[::step, ::step], chroma[::step // 2, ::step], chroma[::step // 2, 1::step]), axis=-1)
  image = Image.frombytes("YCbCr", (pixels.shape[1], pixels.shape[0]), pixels.tobytes())
  out = io.BytesIO()
  image.save(out, format="JPEG", quality=72, subsampling=2)
  return out.getvalue()


def _camera_client(camera: str):
  from msgq.visionipc import VisionIpcClient, VisionStreamType

  streams = {"road": VisionStreamType.VISION_STREAM_ROAD, "wide": VisionStreamType.VISION_STREAM_WIDE_ROAD}
  if streams[camera] not in VisionIpcClient.available_streams("camerad", block=False):
    return None
  client = VisionIpcClient("camerad", streams[camera], conflate=True)
  return client if client.connect(False) else None


_FRAME = struct.Struct("!QI")  # boot-time capture timestamp in ns, JPEG length in bytes


def _capture(camera: str, output: socket.socket) -> None:
  # VisionIPC can block inside native code even on a non-retrying connect. Keep it
  # and JPEG encoding outside the interpreter serving the joystick watchdog.
  client = _camera_client(camera)
  last_eof = 0
  while client is not None:
    buf = client.recv(timeout_ms=0)
    capture_ns = client.timestamp_eof if buf is not None else 0
    if (buf is None or capture_ns <= last_eof or buf.frame_id != client.frame_id or
        not 0 <= time.clock_gettime_ns(time.CLOCK_BOOTTIME) - capture_ns <= 250_000_000):
      time.sleep(0.015)
      continue
    jpeg = encode_preview(buf)
    last_eof = capture_ns
    if buf.frame_id == client.frame_id and len(jpeg) <= _MAX_FRAME_BYTES:
      output.sendall(_FRAME.pack(capture_ns, len(jpeg)) + jpeg)
      signal.alarm(4)
    time.sleep(_FRAME_INTERVAL)


def _preview_frames(camera: str) -> Iterator[tuple[int, bytes]]:
  # One short-lived process and a private local socket. No listener or disk storage.
  rx, tx = socket.socketpair()
  with rx, tx:
    fd = tx.fileno()
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../.."))
    paths = os.pathsep.join(filter(None, (root, os.environ.get("PYTHONPATH"))))
    env = dict(os.environ, PYTHONPATH=paths, OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
    with subprocess.Popen([sys.executable, os.path.abspath(__file__), camera, str(fd)], pass_fds=(fd,), env=env) as proc:
      tx.close()
      try:
        rx.settimeout(2.5)
        with rx.makefile("rb") as stream:
          while True:
            header = stream.read(_FRAME.size)
            if len(header) != _FRAME.size:
              return
            capture_ns, length = _FRAME.unpack(header)
            if not 0 < length <= _MAX_FRAME_BYTES:
              return
            rx.settimeout(1.0)
            jpeg = stream.read(length)
            if len(jpeg) != length:
              return
            yield capture_ns, jpeg
      finally:
        if proc.poll() is None:
          proc.kill()


def serve_preview(handler, body: dict, allowed: Callable[[str], bool], enabled: Callable[[], bool]) -> None:
  """The parent HTTP handler has already enforced its LAN / Bearer policy."""
  sid, camera = body.get("sid"), body.get("camera")
  if camera not in ("road", "wide"):
    handler._send_json({"error": "unknown_camera"}, status=400)
    return
  if not isinstance(sid, str) or not sid or not allowed(sid):
    handler._send_json({"error": "inactive_session"}, status=409)
    return
  if not enabled():
    handler._send_json({"error": "camera_disabled"}, status=403)
    return
  if not _PREVIEW_SLOT.acquire(blocking=False):
    handler._send_json({"error": "camera_busy"}, status=429)
    return

  started = False
  try:
    start_ns = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    last_eof = start_ns
    with closing(_preview_frames(camera)) as frames:
      for capture_ns, jpeg in frames:
        if not allowed(sid) or not enabled():
          break
        if capture_ns <= last_eof or not 0 <= time.clock_gettime_ns(time.CLOCK_BOOTTIME) - capture_ns <= 250_000_000:
          continue
        if not started:
          handler.close_connection = True
          handler.connection.settimeout(0.75)
          handler.send_response(200)
          handler.send_header("Content-Type", "multipart/x-mixed-replace; boundary=grtframe")
          handler.send_header("Cache-Control", "private, no-store, no-transform")
          handler.send_header("X-Accel-Buffering", "no")
          handler.send_header("Connection", "close")
          handler.end_headers()
          started = True

        capture_ms = (capture_ns - start_ns) // 1_000_000
        header = (f"--grtframe\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpeg)}\r\n"
                  f"X-Capture-Ms: {capture_ms}\r\n\r\n").encode("ascii")
        handler.wfile.write(header + jpeg + b"\r\n")
        last_eof = capture_ns
  except (ImportError, OSError, RuntimeError, ValueError):
    # A disconnected viewer, camera restart or missing image library ends only this request.
    pass
  finally:
    _PREVIEW_SLOT.release()

  if not started:
    handler._send_json({"error": "camera_unavailable"}, status=503)


if __name__ == "__main__":
  # Also bound orphan lifetime if the HTTP process exits during native camera setup.
  signal.alarm(4)
  os.nice(5)
  with socket.socket(fileno=int(sys.argv[2])) as channel:
    channel.settimeout(1.0)
    try:
      _capture(sys.argv[1], channel)
    except OSError:
      pass  # viewer disconnected
