import math
import pyray as rl
from openpilot.selfdrive.ui.mici.onroad import SIDE_PANEL_WIDTH
from openpilot.selfdrive.ui.ui_state import ui_state, UIStatus
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.lib.application import gui_app
from openpilot.common.filter_simple import FirstOrderFilter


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
  def __init__(self, demo: bool = False):
    super().__init__()
    self._demo = demo
    self._confidence_filter = FirstOrderFilter(-0.5, 0.5, 1 / gui_app.target_fps)

  def update_filter(self, value: float):
    self._confidence_filter.update(value)

  def _update_state(self):
    if self._demo:
      return

    # animate status dot in from bottom
    if ui_state.status == UIStatus.DISENGAGED:
      self._confidence_filter.update(-0.5)
    else:
      self._confidence_filter.update((1 - max(ui_state.sm['modelV2'].meta.disengagePredictions.brakeDisengageProbs or [1])) *
                                                        (1 - max(ui_state.sm['modelV2'].meta.disengagePredictions.steerOverrideProbs or [1])))

  def _render(self, _):
    content_rect = rl.Rectangle(
      self.rect.x + self.rect.width - SIDE_PANEL_WIDTH,
      self.rect.y,
      SIDE_PANEL_WIDTH,
      self.rect.height,
    )

    center_x = content_rect.x + content_rect.width * 0.5
    trk_top = content_rect.y + 68.0
    trk_bot = content_rect.y + content_rect.height - 26.0
    trk_h = max(10.0, trk_bot - trk_top)
    trk_w = 7.0
    status_dot_radius = 18

    conf = max(0.0, min(1.0, float(self._confidence_filter.x)))
    dot_height = trk_bot - conf * trk_h

    # confidence zones
    if ui_state.status == UIStatus.ENGAGED or self._demo:
      if self._confidence_filter.x > 0.5:
        top_dot_color = rl.Color(0, 248, 208, 255)
        bottom_dot_color = rl.Color(0, 235, 98, 255)
        fill_color = rl.Color(0, 240, 155, 175)
      elif self._confidence_filter.x > 0.2:
        top_dot_color = rl.Color(255, 205, 0, 255)
        bottom_dot_color = rl.Color(255, 120, 0, 255)
        fill_color = rl.Color(255, 165, 20, 175)
      else:
        top_dot_color = rl.Color(255, 30, 50, 255)
        bottom_dot_color = rl.Color(255, 0, 89, 255)
        fill_color = rl.Color(255, 45, 75, 175)

    elif ui_state.status == UIStatus.OVERRIDE:
      top_dot_color = rl.Color(255, 255, 255, 255)
      bottom_dot_color = rl.Color(120, 120, 120, 255)
      fill_color = rl.Color(220, 220, 220, 140)

    else:
      top_dot_color = rl.Color(86, 92, 102, 255)
      bottom_dot_color = rl.Color(42, 46, 54, 255)
      fill_color = rl.Color(80, 86, 96, 120)

    # Vertical meter rail + active level fill (behind the ball)
    draw_circle_gradient(center_x, dot_height, status_dot_radius, top_dot_color, bottom_dot_color)
    # Draw rail segments cleanly outside the ball circle so the ring mask never clips them
    top_seg_h = (dot_height - status_dot_radius - 3.0) - trk_top
    if top_seg_h > 2.0:
      rl.draw_rectangle_rounded(
        rl.Rectangle(center_x - trk_w * 0.5, trk_top, trk_w, top_seg_h),
        1.0, 6, rl.Color(255, 255, 255, 48),
      )
    bot_seg_y = dot_height + status_dot_radius + 3.0
    bot_seg_h = trk_bot - bot_seg_y
    if bot_seg_h > 2.0:
      rl.draw_rectangle_rounded(
        rl.Rectangle(center_x - trk_w * 0.5, bot_seg_y, trk_w, bot_seg_h),
        1.0, 6, fill_color,
      )
