"""On-device QR pairing dialog for GRT Portal Android app (comma mici 536x240)."""

from __future__ import annotations

import threading
import time
import pyray as rl

from openpilot.selfdrive.carrot.server import pairing_manager
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.selfdrive.ui.widgets.qr_code import QRCodeTexture
from openpilot.system.ui.lib.application import FontWeight, MousePos, gui_app, TextAlignment, TextAlignmentVertical
from openpilot.system.ui.widgets.label import gui_label
from openpilot.system.ui.widgets.nav_widget import NavWidget

_STATUS_POLL_INTERVAL_S = 0.5
_PAIRED_CLOSE_DELAY_S = 2.0
_PAIRING_TTL_S = 300


class GrtPortalQrDialog(NavWidget):
  """Shows a single-use 5-minute pairing QR code strictly on the comma device screen."""

  def __init__(self):
    super().__init__()
    self._qr = QRCodeTexture()
    self._lock = threading.Lock()
    self._pending_session: dict[str, object] | None = None
    self._pending_error: str | None = None
    self._generating = False
    self._session_id: str | None = None
    self._lan_ip = ""
    self._ts_ip = ""
    self._paired = False
    self._paired_at = 0.0
    self._expired = False
    self._remaining = _PAIRING_TTL_S
    self._last_poll = 0.0
    self._opened_once = False

  def show_event(self):
    super().show_event()
    if not self._opened_once or self._expired or self._paired:
      self._opened_once = True
      self._start_new_session()

  def hide_event(self):
    super().hide_event()
    self._qr.destroy()

  def _start_new_session(self) -> None:
    if self._generating:
      return
    self._generating = True
    self._paired = False
    self._expired = False
    self._session_id = None
    self._remaining = _PAIRING_TTL_S
    with self._lock:
      self._pending_session = None
      self._pending_error = None
    self._qr.destroy()

    params_mem = ui_state.params_memory

    def worker():
      try:
        sess = pairing_manager.create_pairing_session(
          ttl_seconds=_PAIRING_TTL_S,
          params_memory=params_mem,
        )
        with self._lock:
          self._pending_session = sess
      except Exception as exc:
        with self._lock:
          self._pending_error = str(exc)
      finally:
        self._generating = False

    threading.Thread(target=worker, daemon=True).start()

  def _update_state(self):
    super()._update_state()
    now = time.monotonic()

    pending = None
    err = None
    with self._lock:
      if self._pending_session is not None:
        pending = self._pending_session
        self._pending_session = None
      if self._pending_error is not None:
        err = self._pending_error
        self._pending_error = None

    if pending is not None:
      self._session_id = str(pending.get("session_id") or "")
      self._lan_ip = str(pending.get("lan_ip") or "")
      self._ts_ip = str(pending.get("ts_ip") or "")
      self._qr.set_data(str(pending.get("qr_text") or ""))
      self._last_poll = 0.0
    elif err is not None:
      self._expired = True
      self._remaining = 0

    if self._paired:
      if now - self._paired_at >= _PAIRED_CLOSE_DELAY_S and not self.is_dismissing:
        self.dismiss()
      return

    if self._session_id and now - self._last_poll >= _STATUS_POLL_INTERVAL_S:
      self._last_poll = now
      st = pairing_manager.get_pairing_status(expected_session_id=self._session_id)
      self._remaining = int(st.get("remaining") or 0)
      if bool(st.get("used")):
        self._paired = True
        self._paired_at = now
      elif bool(st.get("expired")):
        self._expired = True

  def _handle_mouse_release(self, mouse_pos: MousePos):
    super()._handle_mouse_release(mouse_pos)
    if self._expired and not self._generating:
      self._start_new_session()

  def _render(self, rect: rl.Rectangle):
    rl.clear_background(rl.BLACK)

    scale = min(rect.width / 536.0, rect.height / 240.0)
    content_x = rect.x + (rect.width - 536.0 * scale) / 2.0
    content_y = rect.y + (rect.height - 240.0 * scale) / 2.0

    qr_rect = rl.Rectangle(
      content_x + 8.0 * scale,
      content_y + 8.0 * scale,
      224.0 * scale,
      224.0 * scale,
    )

    if self._paired:
      rl.draw_rectangle_rounded(qr_rect, 0.06, 10, rl.Color(16, 36, 24, 255))
      gui_label(qr_rect, "연결 완료", int(30 * scale), rl.Color(74, 222, 128, 255), font_weight=FontWeight.BOLD)
    elif self._expired:
      rl.draw_rectangle_rounded(qr_rect, 0.06, 10, rl.Color(42, 20, 13, 255))
      gui_label(qr_rect, "만료됨\n터치 재발급", int(24 * scale), rl.Color(245, 131, 79, 255), font_weight=FontWeight.BOLD)
    elif not self._qr.render(qr_rect):
      rl.draw_rectangle_rounded(qr_rect, 0.06, 10, rl.Color(32, 32, 32, 255))
      gui_label(qr_rect, "생성 중...", int(24 * scale), rl.Color(180, 180, 180, 255))

    text_x = content_x + 250.0 * scale
    text_width = 278.0 * scale

    gui_label(
      rl.Rectangle(text_x, content_y + 18.0 * scale, text_width, 40.0 * scale),
      "GRT Portal",
      int(32 * scale),
      rl.WHITE,
      alignment=TextAlignment.LEFT,
      font_weight=FontWeight.BOLD,
    )

    if self._paired:
      status_msg = "앱 인증 및 연결 완료"
      status_color = rl.Color(74, 222, 128, 255)
    elif self._expired:
      status_msg = "유효시간 만료 (화면 터치)"
      status_color = rl.Color(255, 167, 124, 255)
    elif self._generating:
      status_msg = "1회용 QR 생성 중..."
      status_color = rl.Color(190, 190, 190, 255)
    else:
      status_msg = "앱에서 QR 스캔 (1회용)"
      status_color = rl.Color(56, 189, 248, 255)

    gui_label(
      rl.Rectangle(text_x, content_y + 62.0 * scale, text_width, 28.0 * scale),
      status_msg,
      int(20 * scale),
      status_color,
      alignment=TextAlignment.LEFT,
      alignment_vertical=TextAlignmentVertical.TOP,
    )

    lan_line = f"LAN  {self._lan_ip or '-'}"
    ts_line = f"TS   {self._ts_ip or '미연결'}"
    gui_label(
      rl.Rectangle(text_x, content_y + 106.0 * scale, text_width, 26.0 * scale),
      lan_line,
      int(19 * scale),
      rl.Color(210, 210, 210, 255),
      alignment=TextAlignment.LEFT,
    )
    gui_label(
      rl.Rectangle(text_x, content_y + 136.0 * scale, text_width, 26.0 * scale),
      ts_line,
      int(19 * scale),
      rl.Color(147, 214, 252, 255) if self._ts_ip else rl.Color(140, 140, 140, 255),
      alignment=TextAlignment.LEFT,
    )

    footer_rect = rl.Rectangle(text_x, content_y + 190.0 * scale, text_width, 28.0 * scale)
    gui_label(
      footer_rect,
      "밀어서 닫기",
      int(18 * scale),
      rl.Color(135, 135, 135, 255),
      alignment=TextAlignment.LEFT,
    )
    if not self._paired and not self._expired:
      gui_label(
        footer_rect,
        f"{self._remaining}s",
        int(18 * scale),
        rl.Color(135, 135, 135, 255),
        alignment=TextAlignment.RIGHT,
      )

  def __del__(self):
    self._qr.destroy()
