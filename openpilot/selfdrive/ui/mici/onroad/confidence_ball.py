import json
import math
import os
import time
import pyray as rl
from openpilot.selfdrive.ui.mici.onroad import SIDE_PANEL_WIDTH
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.lib.application import gui_app, FontWeight
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.common.filter_simple import FirstOrderFilter

LANE_HIGH_PROB = 0.70         # Default lane_bias_auto min_lane_prob (70%)
LANE_SINGLE_MIN_PROB = 0.60   # Matches lane_bias_auto _SINGLE_LANE_MIN_PROB (60%)
LANE_LOW_PROB = 0.45          # Matches lane_bias_auto _LANE_LOW_PROB (45%)
_CONFIG_RELOAD_S = 1.0
LANE_BIAS_CONFIG_PATH = os.path.join(
  os.environ.get("CARROT_DATA_DIR", "/data/carrot"),
  "state",
  "lane_bias_config.json",
)

_MINT_COLOR = rl.Color(0, 248, 196, 255)
_AMBER_COLOR = rl.Color(255, 198, 28, 255)
_RED_COLOR = rl.Color(255, 58, 78, 255)


def _clamp_prob(value: float) -> float:
  try:
    v = float(value)
  except (TypeError, ValueError):
    return 0.0
  if not math.isfinite(v):
    return 0.0
  return max(0.0, min(1.0, v))


def _load_lane_bias_thresholds(path: str = LANE_BIAS_CONFIG_PATH) -> tuple[float, bool]:
  try:
    with open(path, "r", encoding="utf-8") as f:
      data = json.load(f)
    if not isinstance(data, dict):
      return LANE_HIGH_PROB, False
    raw = data.get("min_lane_prob", 70)
    if isinstance(raw, bool):
      high_pct = 70.0
    else:
      high_pct = max(50.0, min(90.0, float(raw)))
    if not math.isfinite(high_pct):
      high_pct = 70.0
    return round(high_pct / 100.0, 4), bool(data.get("single_lane_enabled", False))
  except (OSError, ValueError, TypeError):
    return LANE_HIGH_PROB, False


def _lane_colors(prob: float, active: bool, high_prob: float = LANE_HIGH_PROB) -> tuple[rl.Color, rl.Color, rl.Color]:
  if not active:
    return (
      rl.Color(110, 116, 126, 255),
      rl.Color(80, 86, 96, 140),
      rl.Color(150, 158, 170, 190),
    )
  if prob >= high_prob:
    return (
      _MINT_COLOR,
      rl.Color(0, 232, 142, 215),
      rl.Color(135, 255, 210, 245),
    )
  if prob >= LANE_LOW_PROB:
    return (
      _AMBER_COLOR,
      rl.Color(255, 160, 20, 215),
      rl.Color(255, 215, 120, 245),
    )
  return (
    _RED_COLOR,
    rl.Color(255, 42, 72, 215),
    rl.Color(255, 132, 148, 245),
  )


def draw_circle_gradient(center_x: float, center_y: float, radius: int,
                         top: rl.Color, bottom: rl.Color) -> None:
  # Draw a square with the gradient
  rl.draw_rectangle_gradient_v(int(center_x - radius), int(center_y - radius),
                               radius * 2, radius * 2,
                               top, bottom)

  # Paint over square with a ring
  outer_radius = math.ceil(radius * math.sqrt(2)) + 1
  rl.draw_ring(rl.Vector2(int(center_x), int(center_y)), radius, outer_radius,
               0.0, 360.0,
               24, rl.BLACK)


class ConfidenceBall(Widget):
  """Right-rail dual vertical sliders showing ego left/right lane-line confidence."""

  def __init__(self, demo: bool = False):
    super().__init__()
    self._demo = demo
    dt = 1 / gui_app.target_fps
    self._left_filter = FirstOrderFilter(0.0, 0.15, dt)
    self._right_filter = FirstOrderFilter(0.0, 0.15, dt)
    self._font_label: rl.Font = gui_app.font(FontWeight.BOLD)
    self._high_prob = LANE_HIGH_PROB
    self._single_lane_enabled = False
    self._cfg_mtime_ns: int | None = None
    self._cfg_next_check = 0.0
    self._reload_thresholds(force=True)

  def _reload_thresholds(self, force: bool = False, now: float | None = None) -> None:
    t = time.monotonic() if now is None else float(now)
    if not force and t < self._cfg_next_check:
      return
    self._cfg_next_check = t + _CONFIG_RELOAD_S
    try:
      mtime = os.stat(LANE_BIAS_CONFIG_PATH).st_mtime_ns
    except OSError:
      mtime = -1
    if not force and mtime == self._cfg_mtime_ns:
      return
    self._cfg_mtime_ns = mtime
    if mtime > 0:
      self._high_prob, self._single_lane_enabled = _load_lane_bias_thresholds(LANE_BIAS_CONFIG_PATH)
    else:
      self._high_prob, self._single_lane_enabled = LANE_HIGH_PROB, False

  def update_filter(self, value: float, right_value: float | None = None):
    left = _clamp_prob(value)
    right = left if right_value is None else _clamp_prob(right_value)
    self._left_filter.update(left)
    self._right_filter.update(right)

  def _update_state(self):
    if self._demo:
      return

    self._reload_thresholds()
    l_prob, r_prob = 0.0, 0.0
    sm = ui_state.sm
    if ui_state.started and sm.recv_frame["modelV2"] >= ui_state.started_frame:
      probs = sm['modelV2'].laneLineProbs
      if len(probs) >= 3:
        l_prob = _clamp_prob(probs[1])
        r_prob = _clamp_prob(probs[2])
    self._left_filter.update(l_prob)
    self._right_filter.update(r_prob)

  def _draw_track(self, cx: float, trk_top: float, trk_bot: float, trk_w: float,
                  prob: float, active: bool) -> None:
    p = _clamp_prob(prob)
    trk_h = max(10.0, trk_bot - trk_top)
    knob_y = trk_bot - p * trk_h
    _, fill_color, _ = _lane_colors(p, active, self._high_prob)

    rl.draw_rectangle_rounded(
      rl.Rectangle(cx - trk_w * 0.5, trk_top, trk_w, trk_h),
      1.0, 6, rl.Color(255, 255, 255, 42),
    )

    fill_h = trk_bot - knob_y
    if fill_h > 2.0:
      rl.draw_rectangle_rounded(
        rl.Rectangle(cx - trk_w * 0.5, knob_y, trk_w, fill_h),
        1.0, 6, fill_color,
      )

  def _draw_threshold_line(self, content_rect: rl.Rectangle, trk_top: float, trk_bot: float,
                           level: float, line_color: rl.Color, text_color: rl.Color,
                           label: str, line_h: float = 3.0) -> None:
    trk_h = max(10.0, trk_bot - trk_top)
    y = trk_bot - _clamp_prob(level) * trk_h
    x0 = content_rect.x + 5.0
    line_w = content_rect.width - 10.0
    mid_x = content_rect.x + content_rect.width * 0.5

    # Full-width dark halo + vivid threshold bar crossing both L and R sliders
    rl.draw_rectangle_rounded(
      rl.Rectangle(x0 - 1.0, y - (line_h * 0.5 + 1.0), line_w + 2.0, line_h + 2.0),
      1.0, 4, rl.Color(0, 0, 0, 220),
    )
    rl.draw_rectangle_rounded(
      rl.Rectangle(x0, y - line_h * 0.5, line_w, line_h),
      1.0, 4, line_color,
    )

    # High-contrast center percentage pill (e.g. "70", "45")
    pill_w = 19.0
    pill_h = 13.0
    pill_rect = rl.Rectangle(mid_x - pill_w * 0.5, y - pill_h * 0.5, pill_w, pill_h)
    rl.draw_rectangle_rounded(pill_rect, 0.45, 4, rl.Color(0, 0, 0, 245))
    rl.draw_rectangle_rounded_lines_ex(pill_rect, 0.45, 4, 1.0, line_color)
    font_size = 11
    sz = measure_text_cached(self._font_label, label, font_size)
    rl.draw_text_ex(
      self._font_label,
      label,
      rl.Vector2(mid_x - sz.x * 0.5, y - sz.y * 0.5),
      font_size,
      0.0,
      text_color,
    )

  def _draw_thumb_and_label(self, cx: float, trk_top: float, trk_bot: float,
                            prob: float, label: str, active: bool) -> None:
    p = _clamp_prob(prob)
    trk_h = max(10.0, trk_bot - trk_top)
    knob_y = trk_bot - p * trk_h
    knob_color, _, label_color = _lane_colors(p, active, self._high_prob)

    thumb_w = 18.0
    thumb_h = 9.0
    thumb_rect = rl.Rectangle(cx - thumb_w * 0.5, knob_y - thumb_h * 0.5, thumb_w, thumb_h)
    rl.draw_rectangle_rounded(
      rl.Rectangle(thumb_rect.x - 1.0, thumb_rect.y - 1.0, thumb_rect.width + 2.0, thumb_rect.height + 2.0),
      1.0, 6, rl.Color(0, 0, 0, 225),
    )
    rl.draw_rectangle_rounded(thumb_rect, 1.0, 6, knob_color)
    rl.draw_rectangle_rounded(
      rl.Rectangle(cx - 5.0, knob_y - 1.0, 10.0, 2.0),
      1.0, 4, rl.Color(255, 255, 255, 220),
    )

    font_size = 15
    label_sz = measure_text_cached(self._font_label, label, font_size)
    rl.draw_text_ex(
      self._font_label,
      label,
      rl.Vector2(cx - label_sz.x * 0.5, trk_bot + 7.0),
      font_size,
      0.0,
      label_color,
    )

  def _render(self, _):
    content_rect = rl.Rectangle(
      self.rect.x + self.rect.width - SIDE_PANEL_WIDTH,
      self.rect.y,
      SIDE_PANEL_WIDTH,
      self.rect.height,
    )

    trk_top = content_rect.y + 66.0
    trk_bot = content_rect.y + content_rect.height - 28.0
    trk_w = 8.0
    left_x = content_rect.x + 16.5
    right_x = content_rect.x + content_rect.width - 16.5
    active = bool(ui_state.started or self._demo)

    # 1) Slider tracks + active fills
    self._draw_track(left_x, trk_top, trk_bot, trk_w, self._left_filter.x, active)
    self._draw_track(right_x, trk_top, trk_bot, trk_w, self._right_filter.x, active)

    # 2) Crisp full-width colored threshold bars + center percentage pills (always visible)
    high_label = str(int(round(self._high_prob * 100)))
    self._draw_threshold_line(
      content_rect, trk_top, trk_bot, self._high_prob,
      _MINT_COLOR, rl.Color(125, 255, 218, 255), high_label, line_h=3.0,
    )
    self._draw_threshold_line(
      content_rect, trk_top, trk_bot, LANE_LOW_PROB,
      rl.Color(255, 68, 86, 255), rl.Color(255, 134, 150, 255), "45", line_h=3.0,
    )
    if self._single_lane_enabled and abs(self._high_prob - LANE_SINGLE_MIN_PROB) >= 0.05:
      self._draw_threshold_line(
        content_rect, trk_top, trk_bot, LANE_SINGLE_MIN_PROB,
        _AMBER_COLOR, rl.Color(255, 222, 128, 255), "60", line_h=2.0,
      )

    # 3) Slider thumbs + L/R labels on top
    self._draw_thumb_and_label(left_x, trk_top, trk_bot, self._left_filter.x, "L", active)
    self._draw_thumb_and_label(right_x, trk_top, trk_bot, self._right_filter.x, "R", active)
