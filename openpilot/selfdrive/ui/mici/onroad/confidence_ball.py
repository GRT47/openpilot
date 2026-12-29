import math
import pyray as rl
from openpilot.selfdrive.ui.mici.onroad import SIDE_PANEL_WIDTH
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.lib.application import gui_app, FontWeight
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.common.filter_simple import FirstOrderFilter

LANE_HIGH_PROB = 0.70  # Matches lane_bias_auto default min_lane_prob (70%)
LANE_LOW_PROB = 0.45   # Matches lane_bias_auto _LANE_LOW_PROB (45%)


def _clamp_prob(value: float) -> float:
  try:
    v = float(value)
  except (TypeError, ValueError):
    return 0.0
  if not math.isfinite(v):
    return 0.0
  return max(0.0, min(1.0, v))


def _lane_colors(prob: float, active: bool) -> tuple[rl.Color, rl.Color, rl.Color]:
  if not active:
    return (
      rl.Color(110, 116, 126, 255),
      rl.Color(80, 86, 96, 140),
      rl.Color(150, 158, 170, 190),
    )
  if prob >= LANE_HIGH_PROB:
    return (
      rl.Color(0, 248, 196, 255),
      rl.Color(0, 232, 142, 215),
      rl.Color(135, 255, 210, 245),
    )
  if prob >= LANE_LOW_PROB:
    return (
      rl.Color(255, 198, 28, 255),
      rl.Color(255, 160, 20, 215),
      rl.Color(255, 215, 120, 245),
    )
  return (
    rl.Color(255, 58, 78, 255),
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

  def update_filter(self, value: float, right_value: float | None = None):
    left = _clamp_prob(value)
    right = left if right_value is None else _clamp_prob(right_value)
    self._left_filter.update(left)
    self._right_filter.update(right)

  def _update_state(self):
    if self._demo:
      return

    l_prob, r_prob = 0.0, 0.0
    sm = ui_state.sm
    if ui_state.started and sm.recv_frame["modelV2"] >= ui_state.started_frame:
      probs = sm['modelV2'].laneLineProbs
      if len(probs) >= 3:
        l_prob = _clamp_prob(probs[1])
        r_prob = _clamp_prob(probs[2])
    self._left_filter.update(l_prob)
    self._right_filter.update(r_prob)

  def _draw_slider(self, cx: float, trk_top: float, trk_bot: float, trk_w: float,
                   prob: float, label: str, active: bool) -> None:
    p = _clamp_prob(prob)
    trk_h = max(10.0, trk_bot - trk_top)
    knob_y = trk_bot - p * trk_h
    knob_color, fill_color, label_color = _lane_colors(p, active)

    # Background track
    rl.draw_rectangle_rounded(
      rl.Rectangle(cx - trk_w * 0.5, trk_top, trk_w, trk_h),
      1.0, 6, rl.Color(255, 255, 255, 42),
    )

    # Active fill from bottom to knob height
    fill_h = trk_bot - knob_y
    if fill_h > 2.0:
      rl.draw_rectangle_rounded(
        rl.Rectangle(cx - trk_w * 0.5, knob_y, trk_w, fill_h),
        1.0, 6, fill_color,
      )

    # Slider thumb capsule with thin dark outline + crisp center notch
    thumb_w = 18.0
    thumb_h = 9.0
    thumb_rect = rl.Rectangle(cx - thumb_w * 0.5, knob_y - thumb_h * 0.5, thumb_w, thumb_h)
    rl.draw_rectangle_rounded(
      rl.Rectangle(thumb_rect.x - 1.0, thumb_rect.y - 1.0, thumb_rect.width + 2.0, thumb_rect.height + 2.0),
      1.0, 6, rl.Color(0, 0, 0, 220),
    )
    rl.draw_rectangle_rounded(thumb_rect, 1.0, 6, knob_color)
    rl.draw_rectangle_rounded(
      rl.Rectangle(cx - 5.0, knob_y - 1.0, 10.0, 2.0),
      1.0, 4, rl.Color(255, 255, 255, 215),
    )

    # Lane label below slider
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
    trk_h = max(10.0, trk_bot - trk_top)
    trk_w = 8.0
    left_x = content_rect.x + 16.5
    right_x = content_rect.x + content_rect.width - 16.5
    mid_x = content_rect.x + content_rect.width * 0.5
    active = bool(ui_state.started or self._demo)

    # Reference threshold ticks (70% high, 45% low) between the two tracks
    for level in (LANE_HIGH_PROB, LANE_LOW_PROB):
      tick_y = trk_bot - level * trk_h
      rl.draw_rectangle_rounded(
        rl.Rectangle(mid_x - 3.0, tick_y - 1.0, 6.0, 2.0),
        1.0, 2, rl.Color(255, 255, 255, 95),
      )

    self._draw_slider(left_x, trk_top, trk_bot, trk_w, self._left_filter.x, "L", active)
    self._draw_slider(right_x, trk_top, trk_bot, trk_w, self._right_filter.x, "R", active)
