#!/usr/bin/env python3
import os
import pyray as rl
import select
import sys

from openpilot.common.basedir import BASEDIR
from openpilot.common.network_info import start_ip_monitor, label_with_port
from openpilot.system.ui.lib.application import FONT_SCALE, FontWeight, gui_app
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.text import wrap_text
from openpilot.system.ui.widgets import Widget

# Constants
if gui_app.big_ui():
  PROGRESS_BAR_WIDTH = 1000
  PROGRESS_BAR_HEIGHT = 20
  TEXTURE_SIZE = 360
  LOGO_MAX_WIDTH = 960
  LOGO_MAX_HEIGHT = 360
  WRAPPED_SPACING = 50
  CENTERED_SPACING = 150
  MARGIN_H = 100
  FONT_SIZE = 96
  LINE_HEIGHT = 104
  IP_FONT_SIZE = 72
  IP_TOP_MARGIN = 36
  STATUS_FONT_SIZE = 48
  STATUS_LINE_MARGIN = 14
else:
  PROGRESS_BAR_WIDTH = 268
  PROGRESS_BAR_HEIGHT = 10
  TEXTURE_SIZE = 140
  LOGO_MAX_WIDTH = 340
  LOGO_MAX_HEIGHT = 120
  WRAPPED_SPACING = 10
  CENTERED_SPACING = 20
  MARGIN_H = 20
  FONT_SIZE = 28
  LINE_HEIGHT = 32
  IP_FONT_SIZE = 36
  IP_TOP_MARGIN = 12
  STATUS_FONT_SIZE = 28
  STATUS_LINE_MARGIN = 4
DEGREES_PER_SECOND = 360.0  # one full rotation per second
RECOVERY_PORT = 6999
DARKGRAY = (55, 55, 55, 255)


def clamp(value, min_value, max_value):
  return max(min(value, max_value), min_value)


def fit_single_line(text: str, font: rl.Font, font_size: float, max_width: float) -> str:
  text = " ".join(text.split())
  if not text:
    return ""
  if rl.measure_text_ex(font, text, font_size, 0.0).x <= max_width:
    return text

  suffix = "..."
  lo, hi = 0, len(text)
  while lo < hi:
    mid = (lo + hi + 1) // 2
    candidate = text[:mid].rstrip() + suffix
    if rl.measure_text_ex(font, candidate, font_size, 0.0).x <= max_width:
      lo = mid
    else:
      hi = mid - 1
  return text[:lo].rstrip() + suffix


def _find_custom_logo_path() -> str | None:
  data_dir = os.environ.get("CARROT_DATA_DIR", "/data/carrot")
  state_dir = os.path.join(data_dir, "state")
  for name in ("boot_logo.webp", "boot_logo.gif"):
    path = os.path.join(state_dir, name)
    if os.path.isfile(path):
      return path
  return None


class _AnimatedLogo:
  """Streams animated GIF/WebP frames into a single GPU texture with low RAM usage."""

  def __init__(self, path: str):
    from PIL import Image

    self._im = Image.open(path)
    self._n_frames = max(1, int(getattr(self._im, "n_frames", 1) or 1))
    self._frame_idx = 0
    self._elapsed_s = 0.0
    self.width, self.height = self._im.size
    if self.width <= 0 or self.height <= 0:
      self._im.close()
      raise ValueError(f"invalid logo dimensions: {self._im.size}")

    scale = min(LOGO_MAX_WIDTH / self.width, LOGO_MAX_HEIGHT / self.height)
    self.draw_width = max(1.0, self.width * scale)
    self.draw_height = max(1.0, self.height * scale)

    self._im.seek(0)
    self._frame_duration_s = self._current_duration_s()
    self._current_bytes = self._im.convert("RGBA").tobytes()

    img = rl.Image()
    img.data = rl.ffi.cast("void *", rl.ffi.from_buffer(self._current_bytes))
    img.width = self.width
    img.height = self.height
    img.mipmaps = 1
    img.format = rl.PixelFormat.PIXELFORMAT_UNCOMPRESSED_R8G8B8A8
    self._texture = rl.load_texture_from_image(img)
    if self._texture.id == 0:
      self._im.close()
      raise RuntimeError("failed to create animated logo texture")
    rl.set_texture_filter(self._texture, rl.TextureFilter.TEXTURE_FILTER_BILINEAR)

  def _current_duration_s(self) -> float:
    raw = self._im.info.get("duration", 40)
    try:
      ms = float(raw) if raw else 40.0
    except (TypeError, ValueError):
      ms = 40.0
    return max(0.016, ms / 1000.0)

  def draw(self, center: rl.Vector2, delta_time: float) -> None:
    if self._n_frames > 1:
      self._elapsed_s += max(0.0, min(0.25, float(delta_time)))
      prev_idx = self._frame_idx
      steps = 0
      while self._elapsed_s >= self._frame_duration_s and steps < 8:
        self._elapsed_s -= self._frame_duration_s
        self._frame_idx = (self._frame_idx + 1) % self._n_frames
        self._im.seek(self._frame_idx)
        self._frame_duration_s = self._current_duration_s()
        steps += 1
      if steps >= 8 and self._elapsed_s >= self._frame_duration_s:
        self._elapsed_s = 0.0
      if self._frame_idx != prev_idx:
        self._current_bytes = self._im.convert("RGBA").tobytes()
        rl.update_texture(self._texture, rl.ffi.cast("void *", rl.ffi.from_buffer(self._current_bytes)))

    src = rl.Rectangle(0, 0, self.width, self.height)
    dst = rl.Rectangle(
      center.x - self.draw_width / 2.0,
      center.y - self.draw_height / 2.0,
      self.draw_width,
      self.draw_height,
    )
    rl.draw_texture_pro(self._texture, src, dst, rl.Vector2(0, 0), 0.0, rl.WHITE)

  def close(self) -> None:
    if getattr(self, "_texture", None) is not None and self._texture.id != 0:
      try:
        rl.unload_texture(self._texture)
      except Exception:
        pass
      self._texture = None
    if getattr(self, "_im", None) is not None:
      try:
        self._im.close()
      except Exception:
        pass
      self._im = None


class Spinner(Widget):
  def __init__(self):
    super().__init__()
    self._custom_logo: _AnimatedLogo | None = None
    logo_path = _find_custom_logo_path()
    if logo_path is not None:
      try:
        self._custom_logo = _AnimatedLogo(logo_path)
      except Exception:
        self._custom_logo = None
    self._comma_texture = None
    self._spinner_texture = None
    if self._custom_logo is None:
      self._ensure_default_textures()
    self._rotation = 0.0
    self._progress: int | None = None
    self._status_line = ""
    self._wrapped_lines: list[str] = []
    start_ip_monitor()

  def _ensure_default_textures(self) -> None:
    if self._comma_texture is None:
      self._comma_texture = gui_app.texture("img_spinner_comma.png", TEXTURE_SIZE, TEXTURE_SIZE)
    if self._spinner_texture is None:
      self._spinner_texture = gui_app.texture("img_spinner_track.png", TEXTURE_SIZE, TEXTURE_SIZE, alpha_premultiply=True)
    
  def set_text(self, text: str) -> None:
    text = text.strip()
    if text.isdigit():
      self._progress = clamp(int(text), 0, 100)
      self._wrapped_lines = []
    else:
      self._status_line = text
      if self._progress is None:
        self._wrapped_lines = wrap_text(text, FONT_SIZE, gui_app.width - MARGIN_H)

  def _render(self, rect: rl.Rectangle):
    # Recovery IP label at top-center.
    ip_label = label_with_port(RECOVERY_PORT)
    ip_font = gui_app.font(FontWeight.PRETENDARD)
    ip_scaled_size = IP_FONT_SIZE * FONT_SCALE
    ip_size = rl.measure_text_ex(ip_font, ip_label, ip_scaled_size, 0.0)
    ip_x = rect.x + rect.width / 2.0 - ip_size.x / 2.0
    draw_text_ex = getattr(rl, "_orig_draw_text_ex", rl.draw_text_ex)
    draw_text_ex(ip_font, ip_label, rl.Vector2(round(ip_x), rect.y + IP_TOP_MARGIN),
                 ip_scaled_size, 0.0, rl.Color(230, 230, 230, 235))
    logo_height = self._custom_logo.draw_height if self._custom_logo is not None else TEXTURE_SIZE
    if self._wrapped_lines:
      # Calculate total height required for spinner and text
      spacing = WRAPPED_SPACING
      total_height = logo_height + spacing + len(self._wrapped_lines) * LINE_HEIGHT
      center_y = (rect.height - total_height) / 2.0 + logo_height / 2.0
    else:
      # Center spinner vertically
      spacing = CENTERED_SPACING
      center_y = rect.height / 2.0
    y_pos = center_y + logo_height / 2.0 + spacing

    center = rl.Vector2(rect.width / 2.0, center_y)
    delta_time = rl.get_frame_time()

    if self._custom_logo is not None:
      try:
        self._custom_logo.draw(center, delta_time)
      except Exception:
        self._custom_logo.close()
        self._custom_logo = None
        self._ensure_default_textures()
        center_y = rect.height / 2.0
        if self._wrapped_lines:
          total_height = TEXTURE_SIZE + WRAPPED_SPACING + len(self._wrapped_lines) * LINE_HEIGHT
          center_y = (rect.height - total_height) / 2.0 + TEXTURE_SIZE / 2.0
        y_pos = center_y + TEXTURE_SIZE / 2.0 + spacing
        center = rl.Vector2(rect.width / 2.0, center_y)

    if self._custom_logo is None:
      spinner_origin = rl.Vector2(TEXTURE_SIZE / 2.0, TEXTURE_SIZE / 2.0)
      comma_position = rl.Vector2(center.x - TEXTURE_SIZE / 2.0, center.y - TEXTURE_SIZE / 2.0)
      self._rotation = (self._rotation + DEGREES_PER_SECOND * delta_time) % 360.0

      # Draw rotating spinner and static comma logo
      rl.draw_texture_pro(self._spinner_texture, rl.Rectangle(0, 0, TEXTURE_SIZE, TEXTURE_SIZE),
                          rl.Rectangle(center.x, center.y, TEXTURE_SIZE, TEXTURE_SIZE),
                          spinner_origin, self._rotation, rl.WHITE)
      rl.draw_texture_v(self._comma_texture, comma_position, rl.WHITE)

    # Display the progress bar or text based on user input
    if self._progress is not None:
      bar = rl.Rectangle(center.x - PROGRESS_BAR_WIDTH / 2.0, y_pos, PROGRESS_BAR_WIDTH, PROGRESS_BAR_HEIGHT)
      rl.draw_rectangle_rounded(bar, 1, 10, DARKGRAY)

      bar.width *= self._progress / 100.0
      rl.draw_rectangle_rounded(bar, 1, 10, rl.WHITE)

      if self._status_line:
        status_font = gui_app.font(FontWeight.PRETENDARD)
        status_scaled_size = STATUS_FONT_SIZE * FONT_SCALE
        status_line = fit_single_line(self._status_line, status_font, status_scaled_size, gui_app.width - MARGIN_H)
        status_size = rl.measure_text_ex(status_font, status_line, status_scaled_size, 0.0)
        status_y = y_pos - STATUS_LINE_MARGIN - status_size.y
        draw_text_ex = getattr(rl, "_orig_draw_text_ex", rl.draw_text_ex)
        draw_text_ex(status_font, status_line, rl.Vector2(round(center.x - status_size.x / 2), status_y),
                     status_scaled_size, 0.0, rl.LIGHTGRAY)
    elif self._wrapped_lines:
      for i, line in enumerate(self._wrapped_lines):
        text_size = measure_text_cached(gui_app.font(), line, FONT_SIZE)
        rl.draw_text_ex(gui_app.font(), line, rl.Vector2(center.x - text_size.x / 2, y_pos + i * LINE_HEIGHT),
                        FONT_SIZE, 0.0, rl.WHITE)


def _read_stdin():
  """Non-blocking read of available lines from stdin."""
  lines = []
  while True:
    rlist, _, _ = select.select([sys.stdin], [], [], 0.0)
    if not rlist:
      break
    line = sys.stdin.readline().strip()
    if line == "":
      break
    lines.append(line)
  return lines


def main():
  # The source-build spinner starts before SCons has generated every font atlas.
  # Loading only these fonts avoids generating the large CJK atlases in parallel
  # with the build.
  gui_app.init_window("Spinner", font_weights=(FontWeight.NORMAL, FontWeight.PRETENDARD))
  spinner = Spinner()
  for _ in gui_app.render():
    text_list = _read_stdin()
    for text in text_list:
      spinner.set_text(text)

    spinner.render(rl.Rectangle(0, 0, gui_app.width, gui_app.height))


if __name__ == "__main__":
  main()
