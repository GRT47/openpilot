"""Low-latency LAN/UDP controller receiver and shared-memory bridge for GRT Portal."""

from __future__ import annotations

import json
import math
import os
import secrets
import socket
import struct
import tempfile
import threading
import time
import zlib

DEFAULT_UDP_PORT = 7720
FRESH_MAX_AGE_S = 0.25
SESSION_IDLE_TTL_S = 60.0
MAX_SESSIONS = 8

_MAGIC = b"GJC1"
_VERSION = 1
_BODY_STRUCT = struct.Struct("<4sIIQfffBBBB64s32s32s")  # 160 bytes
_PAD_LEN = 252 - _BODY_STRUCT.size  # 92 bytes
_SLOT_SIZE = 256
_CRC_STRUCT = struct.Struct("<I")

_FLAG_CONNECTED = 1 << 0
_FLAG_DEADMAN = 1 << 1
_FLAG_ENGAGE = 1 << 2
_FLAG_CANCEL = 1 << 3
_FLAG_RAW_AXES = 1 << 4


def default_shm_path() -> str:
  override = os.environ.get("CARROT_LAN_JOYSTICK_SHM", "").strip()
  if override:
    return override
  if os.path.isdir("/dev/shm"):
    return "/dev/shm/carrot-lan-joystick.bin"
  return os.path.join(tempfile.gettempdir(), "carrot-lan-joystick.bin")


def _clamp(value: float, lo: float, hi: float) -> float:
  return max(lo, min(hi, value))


def _encode_fixed_utf8(text: str, max_bytes: int) -> bytes:
  raw = str(text or "").encode("utf-8", errors="ignore")[:max_bytes]
  return raw + b"\x00" * (max_bytes - len(raw))


def _decode_fixed_utf8(buf: bytes) -> str:
  return buf.split(b"\x00", 1)[0].decode("utf-8", errors="ignore").strip()


def _pack_slot(
  *,
  connected: bool,
  seq: int,
  updated_mono_ns: int,
  raw_steer: float,
  gas: float,
  brake: float,
  deadman_held: bool,
  engage_pressed: bool,
  cancel_pressed: bool,
  raw_axes: bool,
  device_name: str,
  profile: str,
  client_addr: str,
) -> bytes:
  flags = 0
  if connected:
    flags |= _FLAG_CONNECTED
  if deadman_held:
    flags |= _FLAG_DEADMAN
  if engage_pressed:
    flags |= _FLAG_ENGAGE
  if cancel_pressed:
    flags |= _FLAG_CANCEL
  if raw_axes:
    flags |= _FLAG_RAW_AXES

  head = _BODY_STRUCT.pack(
    _MAGIC,
    _VERSION,
    int(seq) & 0xFFFFFFFF,
    int(max(0, updated_mono_ns)),
    float(_clamp(raw_steer, -1.0, 1.0)),
    float(_clamp(gas, 0.0, 1.0)),
    float(_clamp(brake, 0.0, 1.0)),
    flags,
    0,
    0,
    0,
    _encode_fixed_utf8(device_name, 64),
    _encode_fixed_utf8(profile, 32),
    _encode_fixed_utf8(client_addr, 32),
  )
  body = head + (b"\x00" * _PAD_LEN)
  crc = zlib.crc32(body) & 0xFFFFFFFF
  return body + _CRC_STRUCT.pack(crc)


def _write_slot_bytes(path: str, buf: bytes) -> None:
  parent = os.path.dirname(path)
  if parent:
    os.makedirs(parent, exist_ok=True)
  flags = os.O_CREAT | os.O_RDWR
  if hasattr(os, "O_BINARY"):
    flags |= os.O_BINARY
  fd = os.open(path, flags, 0o666)
  try:
    st_size = os.fstat(fd).st_size
    if st_size != _SLOT_SIZE:
      os.ftruncate(fd, _SLOT_SIZE)
    if hasattr(os, "pwrite"):
      os.pwrite(fd, buf, 0)
    else:
      os.lseek(fd, 0, os.SEEK_SET)
      os.write(fd, buf)
  finally:
    os.close(fd)


def write_lan_state(
  *,
  seq: int,
  raw_steer: float,
  gas: float,
  brake: float,
  deadman_held: bool,
  engage_pressed: bool,
  cancel_pressed: bool,
  raw_axes: bool = False,
  device_name: str = "GRT Portal",
  profile: str = "lan_touch",
  client_addr: str = "",
  updated_mono_ns: int | None = None,
  shm_path: str | None = None,
) -> None:
  mono_ns = time.monotonic_ns() if updated_mono_ns is None else int(updated_mono_ns)
  buf = _pack_slot(
    connected=True,
    seq=seq,
    updated_mono_ns=mono_ns,
    raw_steer=raw_steer,
    gas=gas,
    brake=brake,
    deadman_held=deadman_held,
    engage_pressed=engage_pressed,
    cancel_pressed=cancel_pressed,
    raw_axes=raw_axes,
    device_name=device_name,
    profile=profile,
    client_addr=client_addr,
  )
  _write_slot_bytes(shm_path or default_shm_path(), buf)


def clear_lan_state(shm_path: str | None = None) -> None:
  buf = _pack_slot(
    connected=False,
    seq=0,
    updated_mono_ns=time.monotonic_ns(),
    raw_steer=0.0,
    gas=0.0,
    brake=0.0,
    deadman_held=False,
    engage_pressed=False,
    cancel_pressed=False,
    raw_axes=False,
    device_name="",
    profile="",
    client_addr="",
  )
  try:
    _write_slot_bytes(shm_path or default_shm_path(), buf)
  except OSError:
    pass


def read_raw_lan_slot(shm_path: str | None = None) -> dict | None:
  path = shm_path or default_shm_path()
  try:
    with open(path, "rb") as f:
      buf = f.read(_SLOT_SIZE)
  except OSError:
    return None
  if len(buf) != _SLOT_SIZE:
    return None
  body = buf[:252]
  (crc_got,) = _CRC_STRUCT.unpack_from(buf, 252)
  if (zlib.crc32(body) & 0xFFFFFFFF) != crc_got:
    return None
  (
    magic,
    version,
    seq,
    updated_mono_ns,
    raw_steer,
    gas,
    brake,
    flags,
    _r1,
    _r2,
    _r3,
    dev_b,
    prof_b,
    addr_b,
  ) = _BODY_STRUCT.unpack_from(body, 0)
  if magic != _MAGIC or version != _VERSION:
    return None
  return {
    "connected": bool(flags & _FLAG_CONNECTED),
    "deadman_held": bool(flags & _FLAG_DEADMAN),
    "engage_pressed": bool(flags & _FLAG_ENGAGE),
    "cancel_pressed": bool(flags & _FLAG_CANCEL),
    "raw_axes": bool(flags & _FLAG_RAW_AXES),
    "seq": int(seq),
    "updated_mono_ns": int(updated_mono_ns),
    "raw_steer": float(raw_steer),
    "gas": float(gas),
    "brake": float(brake),
    "device_name": _decode_fixed_utf8(dev_b),
    "profile": _decode_fixed_utf8(prof_b),
    "client_addr": _decode_fixed_utf8(addr_b),
  }


def read_lan_snapshot(
  cfg: dict,
  now: float | None = None,
  max_age_s: float = FRESH_MAX_AGE_S,
  shm_path: str | None = None,
) -> dict | None:
  raw = read_raw_lan_slot(shm_path)
  if raw is None or not raw["connected"]:
    return None
  now_s = time.monotonic() if now is None else float(now)
  age_s = now_s - (raw["updated_mono_ns"] * 1e-9)
  if age_s > max_age_s or age_s < -1.0:
    return None

  raw_steer = raw["raw_steer"]
  gas = raw["gas"]
  brake = raw["brake"]
  if not (math.isfinite(raw_steer) and math.isfinite(gas) and math.isfinite(brake)):
    return None

  s = _clamp(raw_steer, -1.0, 1.0)
  if raw["raw_axes"]:
    from openpilot.tools.joystick import bt_gamepad
    s = bt_gamepad.apply_deadzone_and_expo(
      s,
      cfg.get("deadzone_pct", 6),
      cfg.get("expo_pct", 35),
    )
  elif abs(s) < 0.015:
    s = 0.0
  if bool(cfg.get("steer_invert", False)):
    s = -s

  gas = _clamp(gas, 0.0, 1.0)
  brake = _clamp(brake, 0.0, 1.0)
  if brake > 0.04:
    gas_norm = 0.0
    brake_norm = brake
    gb_norm = -brake
  else:
    gas_norm = gas
    brake_norm = 0.0
    gb_norm = gas

  return {
    "connected": True,
    "name": raw["device_name"] or "GRT Portal",
    "mac": raw["client_addr"],
    "profile": raw["profile"] or "lan_touch",
    "path": f"udp:{DEFAULT_UDP_PORT}",
    "transport": "lan_udp",
    "steer_norm": round(float(s), 4),
    "gas_norm": round(float(gas_norm), 4),
    "brake_norm": round(float(brake_norm), 4),
    "gb_norm": round(float(gb_norm), 4),
    "deadman_held": bool(raw["deadman_held"]),
    "engage_pressed": bool(raw["engage_pressed"]),
    "cancel_pressed": bool(raw["cancel_pressed"]),
    "age_ms": round(max(0.0, age_s) * 1000.0, 1),
    "error": "",
  }


def _read_param_bool(key: str) -> bool:
  try:
    with open(f"/data/params/d/{key}", "r", encoding="utf-8") as f:
      return f.read().strip() == "1"
  except OSError:
    return False


def _default_telemetry_dict() -> dict:
  return {
    "onroad": False,
    "jmode": False,
    "en": False,
    "v_kph": 0.0,
    "ang_deg": 0.0,
    "steer_mode": "angle",
    "max_kph": 25,
    "max_ang": 120,
    "deadman_req": True,
  }


class LanJoystickServer:
  """Threaded UDP 7720 receiver + session registry + vehicle telemetry echo."""

  def __init__(
    self,
    *,
    host: str = "0.0.0.0",
    port: int = DEFAULT_UDP_PORT,
    shm_path: str | None = None,
    telemetry_provider=None,
  ) -> None:
    self.host = host
    self.port = int(port)
    self.shm_path = shm_path or default_shm_path()
    self._custom_telemetry_provider = telemetry_provider

    self._lock = threading.Lock()
    self._sessions: dict[str, dict] = {}
    self._active_sid = ""
    self._last_client_mono = 0.0
    self._last_summary: dict = {
      "client_ip": "",
      "device_name": "",
      "profile": "",
      "packets_rx": 0,
    }
    self._cached_telemetry = _default_telemetry_dict()

    self._stop_evt = threading.Event()
    self._sock: socket.socket | None = None
    self._rx_thread: threading.Thread | None = None
    self._telem_thread: threading.Thread | None = None
    self._running = False
    self._bind_error = ""

  @property
  def is_running(self) -> bool:
    return self._running

  def _prune_sessions_locked(self, now: float) -> None:
    expired = [
      sid for sid, sess in self._sessions.items()
      if (now - float(sess["last_seen_mono"])) > SESSION_IDLE_TTL_S
    ]
    for sid in expired:
      self._sessions.pop(sid, None)
      if self._active_sid == sid:
        self._active_sid = ""

  def create_session(self, client_ip: str, device_name: str = "", now_mono: float | None = None) -> dict:
    now = time.monotonic() if now_mono is None else float(now_mono)
    ip = str(client_ip or "").strip()[:32]
    dev = str(device_name or "GRT Portal").strip()[:60] or "GRT Portal"
    sid = secrets.token_hex(8)
    with self._lock:
      self._prune_sessions_locked(now)
      # Replace stale sessions from the same client IP to keep session count bounded.
      if ip:
        same_ip = [k for k, v in self._sessions.items() if v["client_ip"] == ip]
        for k in same_ip:
          self._sessions.pop(k, None)
          if self._active_sid == k:
            self._active_sid = ""
      while len(self._sessions) >= MAX_SESSIONS:
        oldest_sid = min(self._sessions, key=lambda k: self._sessions[k]["last_seen_mono"])
        self._sessions.pop(oldest_sid, None)
      sess = {
        "sid": sid,
        "client_ip": ip,
        "camera_peer": str(client_ip or "").strip(),  # immutable, unlike the UDP source address
        "device_name": dev,
        "created_mono": now,
        "last_seen_mono": now,
        "last_seq": -1,
        "packets_rx": 0,
      }
      self._sessions[sid] = sess
      self._last_client_mono = now
    return dict(sess)

  def camera_session_active(self, sid: str, client_ip: str, now_mono: float | None = None) -> bool:
    """Read-only check. Video never renews a session or feeds the joystick watchdog."""
    now = time.monotonic() if now_mono is None else float(now_mono)
    with self._lock:
      sess = self._sessions.get(sid)
      return bool(sess and client_ip and sess["camera_peer"] == client_ip and sid == self._active_sid
                  and sess["packets_rx"] > 0 and 0 <= now - sess["last_seen_mono"] <= 1.0)

  def _build_ack(self, seq: int, ts_ms: int) -> dict:
    with self._lock:
      telem = dict(self._cached_telemetry)
    return {
      "ok": True,
      "t": "ack",
      "seq": int(seq),
      "ts_ms": int(ts_ms),
      **telem,
    }

  def process_packet(
    self,
    payload: dict,
    sender_ip: str,
    now_mono: float | None = None,
  ) -> tuple[int, dict]:
    if not isinstance(payload, dict):
      return 400, {"ok": False, "t": "err", "code": "bad_payload"}
    now = time.monotonic() if now_mono is None else float(now_mono)
    pkt_type = str(payload.get("t", "")).strip().lower()
    action = str(payload.get("action", "")).strip().lower()
    sid = str(payload.get("sid", "")).strip()

    if pkt_type == "bye" or action == "disconnect":
      should_clear = False
      with self._lock:
        self._prune_sessions_locked(now)
        if sid and sid in self._sessions:
          self._sessions.pop(sid, None)
          if self._active_sid == sid or not self._active_sid:
            self._active_sid = ""
            should_clear = True
        elif not sid and sender_ip and self._last_summary.get("client_ip") == str(sender_ip):
          self._active_sid = ""
          should_clear = True
      if should_clear:
        clear_lan_state(self.shm_path)
      return 200, {"ok": True, "t": "bye_ack"}

    if pkt_type not in ("joy", ""):
      return 400, {"ok": False, "t": "err", "code": "unknown_type"}

    if not sid:
      return 401, {"ok": False, "t": "err", "code": "no_session"}

    try:
      seq = int(payload.get("seq", 0))
    except (TypeError, ValueError):
      return 400, {"ok": False, "t": "err", "code": "bad_seq"}
    try:
      ts_ms = int(payload.get("ts_ms", 0))
    except (TypeError, ValueError):
      ts_ms = 0

    try:
      steer = float(payload.get("steer", 0.0))
      gas = float(payload.get("gas", 0.0))
      brake = float(payload.get("brake", 0.0))
    except (TypeError, ValueError):
      return 400, {"ok": False, "t": "err", "code": "bad_value"}
    if not (math.isfinite(steer) and math.isfinite(gas) and math.isfinite(brake)):
      return 400, {"ok": False, "t": "err", "code": "bad_value"}

    deadman = bool(payload.get("deadman", False))
    engage = bool(payload.get("engage", False))
    cancel = bool(payload.get("cancel", False))
    raw_axes = bool(payload.get("raw", False))
    mode = str(payload.get("mode", "touch")).strip().lower()
    profile = "lan_gamepad" if (mode == "gamepad" or raw_axes) else "lan_touch"
    ip_clean = str(sender_ip or "").strip()[:32]

    with self._lock:
      self._prune_sessions_locked(now)
      sess = self._sessions.get(sid)
      if sess is None:
        return 401, {"ok": False, "t": "err", "code": "no_session"}
      # Drop stale out-of-order datagrams while permitting client counter reset.
      prev_seq = int(sess["last_seq"])
      if prev_seq >= 0 and seq < prev_seq and not (seq <= 3 and prev_seq > 10):
        return 200, {
          "ok": True,
          "t": "ack",
          "seq": prev_seq,
          "ts_ms": ts_ms,
          **dict(self._cached_telemetry),
        }
      sess["last_seq"] = seq
      sess["last_seen_mono"] = now
      sess["packets_rx"] = int(sess["packets_rx"]) + 1
      if ip_clean:
        sess["client_ip"] = ip_clean
      dev_name = str(payload.get("dev") or sess.get("device_name") or "GRT Portal").strip()[:60] or "GRT Portal"
      sess["device_name"] = dev_name
      self._active_sid = sid
      self._last_client_mono = now
      self._last_summary = {
        "client_ip": sess["client_ip"],
        "device_name": dev_name,
        "profile": profile,
        "packets_rx": int(sess["packets_rx"]),
      }
      telem = dict(self._cached_telemetry)

    write_lan_state(
      seq=seq,
      raw_steer=steer,
      gas=gas,
      brake=brake,
      deadman_held=deadman,
      engage_pressed=engage,
      cancel_pressed=cancel,
      raw_axes=raw_axes,
      device_name=dev_name,
      profile=profile,
      client_addr=ip_clean,
      updated_mono_ns=int(now * 1e9),
      shm_path=self.shm_path,
    )
    return 200, {
      "ok": True,
      "t": "ack",
      "seq": seq,
      "ts_ms": ts_ms,
      **telem,
    }

  def get_client_summary(self, now_mono: float | None = None) -> dict:
    now = time.monotonic() if now_mono is None else float(now_mono)
    raw = read_raw_lan_slot(self.shm_path)
    age_ms = None
    connected = False
    device_name = ""
    profile = ""
    client_ip = ""
    if raw is not None and raw["connected"]:
      age_s = now - (raw["updated_mono_ns"] * 1e-9)
      if -1.0 <= age_s <= FRESH_MAX_AGE_S:
        connected = True
        age_ms = round(max(0.0, age_s) * 1000.0, 1)
        device_name = raw["device_name"]
        profile = raw["profile"]
        client_ip = raw["client_addr"]
    with self._lock:
      last = dict(self._last_summary)
      err = self._bind_error
    return {
      "udp_port": self.port,
      "listening": self._running,
      "connected": connected,
      "client_ip": client_ip or last.get("client_ip", ""),
      "device_name": device_name or (last.get("device_name", "") if connected else ""),
      "profile": profile or (last.get("profile", "") if connected else ""),
      "age_ms": age_ms,
      "packets_rx": int(last.get("packets_rx", 0)),
      "error": err,
    }

  def start(self, port: int | None = None) -> bool:
    if port is not None:
      self.port = int(port)
    with self._lock:
      if self._running:
        return True
      self._stop_evt.clear()
      try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(0.2)
        sock.bind((self.host, self.port))
      except OSError as exc:
        self._bind_error = str(exc)
        self._running = False
        return False
      self._bind_error = ""
      self._sock = sock
      self._running = True
      self._rx_thread = threading.Thread(target=self._rx_loop, daemon=True, name="lan_joystick_udp")
      self._telem_thread = threading.Thread(target=self._telemetry_loop, daemon=True, name="lan_joystick_telem")
      self._rx_thread.start()
      self._telem_thread.start()
      return True

  def stop(self) -> None:
    self._stop_evt.set()
    with self._lock:
      sock = self._sock
      self._sock = None
      self._running = False
    if sock is not None:
      try:
        sock.close()
      except OSError:
        pass
    for t in (self._rx_thread, self._telem_thread):
      if t is not None and t.is_alive():
        t.join(timeout=1.0)
    self._rx_thread = None
    self._telem_thread = None
    clear_lan_state(self.shm_path)

  def _rx_loop(self) -> None:
    while not self._stop_evt.is_set():
      sock = self._sock
      if sock is None:
        break
      try:
        data, addr = sock.recvfrom(2048)
      except socket.timeout:
        continue
      except OSError:
        if self._stop_evt.is_set():
          break
        time.sleep(0.05)
        continue
      try:
        payload = json.loads(data.decode("utf-8"))
      except Exception:
        continue
      _status, reply = self.process_packet(payload, addr[0])
      try:
        encoded = json.dumps(reply, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        sock.sendto(encoded, addr)
      except OSError:
        pass

  def _telemetry_loop(self) -> None:
    from openpilot.tools.joystick import bt_gamepad
    live_cfg = bt_gamepad.LiveJoystickConfig(reload_interval_s=0.5)
    sm = None
    while not self._stop_evt.is_set():
      now = time.monotonic()
      with self._lock:
        active = (now - self._last_client_mono) < 5.0
      if not active:
        sm = None
        self._stop_evt.wait(0.5)
        continue

      if self._custom_telemetry_provider is not None:
        try:
          telem = dict(self._custom_telemetry_provider())
        except Exception:
          telem = _default_telemetry_dict()
      else:
        cfg = live_cfg.get(now)
        is_onroad = _read_param_bool("IsOnroad")
        jmode = _read_param_bool("JoystickDebugMode")
        v_kph = 0.0
        ang_deg = 0.0
        en = False
        if is_onroad:
          try:
            if sm is None:
              from openpilot.cereal import messaging
              sm = messaging.SubMaster(["carState", "selfdriveState"])
            sm.update(0)
            if sm.seen.get("carState"):
              v_kph = round(abs(float(sm["carState"].vEgo)) * 3.6, 1)
              ang_deg = round(float(sm["carState"].steeringAngleDeg), 1)
            if sm.seen.get("selfdriveState"):
              en = bool(sm["selfdriveState"].enabled)
          except Exception:
            pass
        else:
          sm = None
        telem = {
          "onroad": is_onroad,
          "jmode": jmode,
          "en": en,
          "v_kph": v_kph,
          "ang_deg": ang_deg,
          "steer_mode": str(cfg.get("steer_mode", "angle")),
          "max_kph": int(cfg.get("max_speed_kph", 25)),
          "max_ang": int(cfg.get("max_steer_angle_deg", 120)),
          "deadman_req": bool(cfg.get("deadman_required", True)),
        }
      with self._lock:
        self._cached_telemetry = telem
      self._stop_evt.wait(0.1)
