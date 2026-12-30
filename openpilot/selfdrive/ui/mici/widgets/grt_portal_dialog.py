"""On-device QR pairing dialog for GRT Portal Android app (comma mici 536x240)."""

from __future__ import annotations

import threading
import time
import numpy as np
import pyray as rl
import qrcode

from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.carrot.server import pairing_manager
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import FontWeight, MousePos, gui_app, TextAlignment, TextAlignmentVertical
from openpilot.system.ui.widgets.label import gui_label
from openpilot.system.ui.widgets.nav_widget import NavWidget

_STATUS_POLL_INTERVAL_S = 0.5
_PAIRED_CLOSE_DELAY_S = 2.0
_PAIRING_TTL_S = 300
# Slightly dimmed white reduces OLED blooming at close camera focus distance
_QR_BG_COLOR = (230, 230, 230)


class _CompactQrTexture:
  """High-legibility QR texture (EC_L, border=2, OLED-friendly contrast, point filtering)."""

  def __init__(self):
    self._texture: rl.Texture | None = None

  @property
  def available(self) -> bool:
    return self._texture is not None and self._texture.id != 0

  def set_data(self, data: str | None) -> None:
    self.destroy()
    text = str(data or "").strip()
    if not text:
      return
    try:
      qr = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=10,
        border=2,
      )
      qr.add_data(text)
      qr.make(fit=True)
      pil_image = qr.make_image(fill_color="black", back_color=_QR_BG_COLOR).convert("RGBA")
      pixels = np.ascontiguousarray(np.asarray(pil_image, dtype=np.uint8))

      image = rl.Image()
      image.data = rl.ffi.cast("void *", pixels.ctypes.data)
      image.width = pil_image.width
      image.height = pil_image.height
      image.mipmaps = 1
      image.format = rl.PixelFormat.PIXELFORMAT_UNCOMPRESSED_R8G8B8A8

      self._texture = rl.load_texture_from_image(image)
      rl.set_texture_filter(self._texture, rl.TextureFilter.TEXTURE_FILTER_POINT)
    except Exception:
      cloudlog.exception("GRT Portal compact QR code generation failed")
      self._texture = None

  def render(self, rect: rl.Rectangle) -> bool:
    if not self.available:
      return False
    source = rl.Rectangle(0, 0, self._texture.width, self._texture.height)
    rl.draw_texture_pro(self._texture, source, rect, rl.Vector2(0, 0), 0.0, rl.WHITE)
    return True

  def destroy(self) -> None:
    if self.available and rl.is_window_ready():
      rl.unload_texture(self._texture)
    self._texture = None


class GrtPortalQrDialog(NavWidget):
  """Shows a compact v1 QR (25x25 incl. border, ~9.4px/dot on mici) + 8-char backup code."""

  def __init__(self):
    super().__init__()
    self._qr = _CompactQrTexture()
    self._lock = threading.Lock()
    self._pending_session: dict[str, object] | None = None
    self._pending_error: str | None = None
    self._generating = False
    self._session_id: str | None = None
    self._display_code = ""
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
    self._display_code = ""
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
      self._display_code = str(pending.get("display_code") or "")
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

    # Fill almost the entire 240px height for maximum camera legibility
    qr_rect = rl.Rectangle(
      content_x + 2.0 * scale,
      content_y + 2.0 * scale,
      236.0 * scale,
      236.0 * scale,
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

    text_x = content_x + 252.0 * scale
    text_width = 276.0 * scale

    gui_label(
      rl.Rectangle(text_x, content_y + 10.0 * scale, text_width, 34.0 * scale),
      "GRT Portal",
      int(28 * scale),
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
      status_msg = "QR 스캔 또는 코드 입력"
      status_color = rl.Color(56, 189, 248, 255)

    gui_label(
      rl.Rectangle(text_x, content_y + 44.0 * scale, text_width, 24.0 * scale),
      status_msg,
      int(18 * scale),
      status_color,
      alignment=TextAlignment.LEFT,
      alignment_vertical=TextAlignmentVertical.TOP,
    )

    # Large backup 8-char manual pairing code
    if self._display_code and not self._paired and not self._expired:
      code_box = rl.Rectangle(text_x, content_y + 74.0 * scale, text_width, 46.0 * scale)
      rl.draw_rectangle_rounded(code_box, 0.16, 8, rl.Color(24, 28, 34, 255))
      rl.draw_rectangle_rounded_lines_ex(code_box, 0.16, 8, 2, rl.Color(56, 189, 248, 120))
      gui_label(
        code_box,
        self._display_code,
        int(30 * scale),
        rl.Color(247, 245, 243, 255),
        font_weight=FontWeight.BOLD,
      )

    lan_line = f"LAN  {self._lan_ip or '-'}"
    ts_line = f"TS   {self._ts_ip or '미연결'}"
    gui_label(
      rl.Rectangle(text_x, content_y + 130.0 * scale, text_width, 24.0 * scale),
      lan_line,
      int(18 * scale),
      rl.Color(210, 210, 210, 255),
      alignment=TextAlignment.LEFT,
    )
    gui_label(
      rl.Rectangle(text_x, content_y + 156.0 * scale, text_width, 24.0 * scale),
      ts_line,
      int(18 * scale),
      rl.Color(147, 214, 252, 255) if self._ts_ip else rl.Color(140, 140, 140, 255),
      alignment=TextAlignment.LEFT,
    )

    footer_rect = rl.Rectangle(text_x, content_y + 198.0 * scale, text_width, 28.0 * scale)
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
