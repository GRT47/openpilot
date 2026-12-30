#!/usr/bin/env python3
"""Read Quectel modem status (incl. SIM phone number via AT+CNUM) and persist cellular data usage."""

from __future__ import annotations

import datetime
import json
import os
import re
import select
import threading
import time
try:
  import fcntl
  import termios
except ImportError:  # Windows local unit tests
  fcntl = None  # type: ignore[assignment]
  termios = None  # type: ignore[assignment]

_MODEM_STATE_PATH = os.environ.get("CARROT_MODEM_STATE_PATH", "/dev/shm/modem")
_MODEM_AT_PORT = os.environ.get("CARROT_MODEM_AT_PORT", "/dev/modem_at0")
_MODEM_AT_LOCK = os.environ.get("CARROT_MODEM_AT_LOCK", "/dev/shm/modem.lock")
_PPP_STATS_DIR = os.environ.get("CARROT_PPP_STATS_DIR", "/sys/class/net/ppp0/statistics")
_DATA_DIR = os.environ.get("CARROT_DATA_DIR", "/data/carrot")
_USAGE_PATH = os.environ.get(
  "CARROT_CELLULAR_USAGE_PATH",
  os.path.join(_DATA_DIR, "state", "cellular_usage.json"),
)

_FLUSH_DELTA_BYTES = 64 * 1024
_CNUM_RE = re.compile(r'\+CNUM:\s*"[^"]*"\s*,\s*"([^"]+)"')
_LOCK = threading.Lock()
_PHONE_CACHE: dict[str, str] = {"iccid": "", "number": "", "queried_at": "0"}
_SIM_CACHE: dict[str, object] = {"status": "unknown", "msg": "", "queried_at": 0.0}
_LAST_FLUSH_TOTAL = 0
_STATE_MEM: dict | None = None
_SAMPLER_STARTED = False


def _now_local() -> datetime.date:
  return datetime.date.today()


def _cycle_bounds(today: datetime.date, reset_day: int) -> tuple[str, str, int]:
  rd = max(1, min(28, int(reset_day)))
  if today.day >= rd:
    start = datetime.date(today.year, today.month, rd)
    ny, nm = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    next_start = datetime.date(ny, nm, rd)
  else:
    py, pm = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
    start = datetime.date(py, pm, rd)
    next_start = datetime.date(today.year, today.month, rd)
  end = next_start - datetime.timedelta(days=1)
  days_left = max(0, (next_start - today).days)
  return start.isoformat(), end.isoformat(), days_left


def _default_usage() -> dict:
  today = _now_local()
  c_start, _, _ = _cycle_bounds(today, 1)
  return {
    "config": {
      "plan_limit_mb": 0.0,
      "reset_day": 1,
      "offset_used_mb": 0.0,
      "phone_override": "",
    },
    "last_raw_rx": None,
    "last_raw_tx": None,
    "cycle_key": c_start,
    "cycle_rx_bytes": 0,
    "cycle_tx_bytes": 0,
    "today_key": today.isoformat(),
    "today_rx_bytes": 0,
    "today_tx_bytes": 0,
    "total_rx_bytes": 0,
    "total_tx_bytes": 0,
    "history": [],
    "updated_at": None,
  }


def _load_usage_locked() -> dict:
  global _STATE_MEM
  if _STATE_MEM is not None:
    return _STATE_MEM
  base = _default_usage()
  try:
    with open(_USAGE_PATH, "r", encoding="utf-8") as f:
      raw = json.load(f)
    if isinstance(raw, dict):
      if isinstance(raw.get("config"), dict):
        base["config"].update({
          "plan_limit_mb": max(0.0, float(raw["config"].get("plan_limit_mb", 0.0) or 0.0)),
          "reset_day": max(1, min(28, int(raw["config"].get("reset_day", 1) or 1))),
          "offset_used_mb": max(0.0, float(raw["config"].get("offset_used_mb", 0.0) or 0.0)),
          "phone_override": str(raw["config"].get("phone_override", "") or "").strip()[:32],
        })
      for k in ("last_raw_rx", "last_raw_tx"):
        v = raw.get(k)
        base[k] = int(v) if isinstance(v, (int, float)) and v >= 0 else None
      for k in ("cycle_rx_bytes", "cycle_tx_bytes", "today_rx_bytes", "today_tx_bytes", "total_rx_bytes", "total_tx_bytes"):
        v = raw.get(k, 0)
        base[k] = max(0, int(v)) if isinstance(v, (int, float)) else 0
      if isinstance(raw.get("cycle_key"), str) and raw["cycle_key"]:
        base["cycle_key"] = raw["cycle_key"]
      if isinstance(raw.get("today_key"), str) and raw["today_key"]:
        base["today_key"] = raw["today_key"]
      if isinstance(raw.get("history"), list):
        base["history"] = raw["history"][-12:]
      if isinstance(raw.get("updated_at"), (int, float)):
        base["updated_at"] = raw["updated_at"]
  except (OSError, ValueError, TypeError):
    pass
  _STATE_MEM = base
  return _STATE_MEM


def _save_usage_locked(st: dict) -> None:
  global _LAST_FLUSH_TOTAL
  parent = os.path.dirname(_USAGE_PATH)
  if parent:
    os.makedirs(parent, exist_ok=True)
  st["updated_at"] = round(time.time(), 3)
  tmp = f"{_USAGE_PATH}.tmp.{os.getpid()}"
  with open(tmp, "w", encoding="utf-8") as f:
    json.dump(st, f, ensure_ascii=False, indent=2)
    f.flush()
    os.fsync(f.fileno())
  os.replace(tmp, _USAGE_PATH)
  _LAST_FLUSH_TOTAL = int(st["total_rx_bytes"]) + int(st["total_tx_bytes"])


def _read_modem_shm() -> dict:
  try:
    with open(_MODEM_STATE_PATH, "r", encoding="utf-8") as f:
      data = json.load(f)
    return data if isinstance(data, dict) else {}
  except (OSError, ValueError):
    return {}


def _read_ppp_bytes(modem: dict) -> tuple[int, int, str]:
  rx_path = os.path.join(_PPP_STATS_DIR, "rx_bytes")
  tx_path = os.path.join(_PPP_STATS_DIR, "tx_bytes")
  try:
    with open(rx_path, "r", encoding="utf-8") as f:
      rx = int(f.read().strip())
    with open(tx_path, "r", encoding="utf-8") as f:
      tx = int(f.read().strip())
    if rx >= 0 and tx >= 0:
      return rx, tx, "ppp0"
  except (OSError, ValueError):
    pass
  rx_m = modem.get("rx_bytes")
  tx_m = modem.get("tx_bytes")
  if isinstance(rx_m, (int, float)) and isinstance(tx_m, (int, float)) and rx_m >= 0 and tx_m >= 0:
    return int(rx_m), int(tx_m), "modem"
  return -1, -1, "none"


def _roll_windows_locked(st: dict, today: datetime.date) -> bool:
  changed = False
  reset_day = int(st["config"]["reset_day"])
  c_start, _, _ = _cycle_bounds(today, reset_day)
  if st["cycle_key"] != c_start:
    prev_rx = int(st["cycle_rx_bytes"])
    prev_tx = int(st["cycle_tx_bytes"])
    if prev_rx > 0 or prev_tx > 0:
      st["history"].append({
        "cycle": st["cycle_key"],
        "rx_bytes": prev_rx,
        "tx_bytes": prev_tx,
        "total_bytes": prev_rx + prev_tx,
      })
      st["history"] = st["history"][-12:]
    st["cycle_key"] = c_start
    st["cycle_rx_bytes"] = 0
    st["cycle_tx_bytes"] = 0
    changed = True

  today_key = today.isoformat()
  if st["today_key"] != today_key:
    st["today_key"] = today_key
    st["today_rx_bytes"] = 0
    st["today_tx_bytes"] = 0
    changed = True
  return changed


def sample_usage(force_save: bool = False) -> tuple[int, int, str]:
  modem = _read_modem_shm()
  raw_rx, raw_tx, src = _read_ppp_bytes(modem)
  today = _now_local()
  with _LOCK:
    st = _load_usage_locked()
    dirty = _roll_windows_locked(st, today)
    if raw_rx >= 0 and raw_tx >= 0:
      last_rx = st["last_raw_rx"]
      last_tx = st["last_raw_tx"]
      if last_rx is None or last_tx is None:
        # First observation: seed baseline to avoid double-counting on next read,
        # and count current session bytes as initial cumulative usage.
        d_rx, d_tx = raw_rx, raw_tx
      else:
        d_rx = raw_rx - last_rx if raw_rx >= last_rx else raw_rx
        d_tx = raw_tx - last_tx if raw_tx >= last_tx else raw_tx
      if d_rx > 0 or d_tx > 0:
        st["cycle_rx_bytes"] = int(st["cycle_rx_bytes"]) + d_rx
        st["cycle_tx_bytes"] = int(st["cycle_tx_bytes"]) + d_tx
        st["today_rx_bytes"] = int(st["today_rx_bytes"]) + d_rx
        st["today_tx_bytes"] = int(st["today_tx_bytes"]) + d_tx
        st["total_rx_bytes"] = int(st["total_rx_bytes"]) + d_rx
        st["total_tx_bytes"] = int(st["total_tx_bytes"]) + d_tx
      st["last_raw_rx"] = raw_rx
      st["last_raw_tx"] = raw_tx

    cur_total = int(st["total_rx_bytes"]) + int(st["total_tx_bytes"])
    if force_save or dirty or (cur_total - _LAST_FLUSH_TOTAL) >= _FLUSH_DELTA_BYTES:
      try:
        _save_usage_locked(st)
      except OSError:
        pass
  return max(0, raw_rx), max(0, raw_tx), src


def _format_korean_phone(raw: str) -> str:
  cleaned = re.sub(r"[^\d+]", "", raw or "")
  if cleaned.startswith("+82"):
    digits = "0" + cleaned[3:]
  elif cleaned.startswith("82") and len(cleaned) >= 11:
    digits = "0" + cleaned[2:]
  else:
    digits = re.sub(r"\D", "", cleaned)
  if len(digits) == 11 and digits.startswith("01"):
    return f"{digits[:3]}-{digits[3:7]}-{digits[7:]}"
  if len(digits) == 10 and digits.startswith("01"):
    return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
  return raw.strip()


def _query_sim_phone(iccid: str) -> str:
  now = time.monotonic()
  cached_iccid = _PHONE_CACHE["iccid"]
  queried_at = float(_PHONE_CACHE["queried_at"] or 0.0)
  if iccid and cached_iccid == iccid and _PHONE_CACHE["number"]:
    return _PHONE_CACHE["number"]
  if cached_iccid == iccid and (now - queried_at) < 300.0:
    return _PHONE_CACHE["number"]
  if not os.path.exists(_MODEM_AT_PORT) or fcntl is None or termios is None:
    return ""

  number = ""
  try:
    with open(_MODEM_AT_LOCK, "a+") as lk:
      fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
      fd = os.open(_MODEM_AT_PORT, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
      try:
        attrs = termios.tcgetattr(fd)
        attrs[0] = 0
        attrs[1] = 0
        attrs[3] = 0
        attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        termios.tcflush(fd, termios.TCIOFLUSH)
        os.write(fd, b"AT+CNUM\r")
        buf = b""
        end = time.monotonic() + 1.5
        while time.monotonic() < end:
          r, _, _ = select.select([fd], [], [], 0.08)
          if r:
            try:
              chunk = os.read(fd, 512)
              if chunk:
                buf += chunk
                if b"\r\nOK\r\n" in buf or b"ERROR" in buf:
                  break
            except BlockingIOError:
              pass
        text = buf.decode("utf-8", errors="replace")
        m = _CNUM_RE.search(text)
        if m:
          number = _format_korean_phone(m.group(1))
      finally:
        os.close(fd)
  except (OSError, BlockingIOError):
    return _PHONE_CACHE["number"] if cached_iccid == iccid else ""

  _PHONE_CACHE["iccid"] = iccid
  _PHONE_CACHE["number"] = number
  _PHONE_CACHE["queried_at"] = str(now)
  return number


def _detect_sim_status(modem: dict) -> tuple[str, str]:
  """Return (sim_status, message): ready | missing | pin | no_modem | unknown."""
  iccid = str(modem.get("iccid") or "").strip()
  if iccid:
    return "ready", ""
  if not modem and not os.path.exists(_MODEM_AT_PORT):
    return "no_modem", "모뎀 미감지 — LTE 모뎀 상태를 읽을 수 없습니다."
  state = str(modem.get("state") or "").upper()
  connected = bool(modem.get("connected", False))
  if connected:
    return "ready", ""

  now = time.monotonic()
  cached_at = float(_SIM_CACHE.get("queried_at") or 0.0)
  if (now - cached_at) < 10.0 and _SIM_CACHE.get("status") != "unknown":
    return str(_SIM_CACHE["status"]), str(_SIM_CACHE["msg"])

  result: tuple[str, str] | None = None
  if os.path.exists(_MODEM_AT_PORT) and fcntl is not None and termios is not None:
    try:
      with open(_MODEM_AT_LOCK, "a+") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fd = os.open(_MODEM_AT_PORT, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
          attrs = termios.tcgetattr(fd)
          attrs[0] = 0
          attrs[1] = 0
          attrs[3] = 0
          attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
          termios.tcsetattr(fd, termios.TCSANOW, attrs)
          termios.tcflush(fd, termios.TCIOFLUSH)
          os.write(fd, b"AT+CPIN?\r")
          buf = b""
          end = time.monotonic() + 1.5
          while time.monotonic() < end:
            r, _, _ = select.select([fd], [], [], 0.08)
            if r:
              try:
                chunk = os.read(fd, 512)
                if chunk:
                  buf += chunk
                  if b"\r\nOK\r\n" in buf or b"ERROR" in buf:
                    break
              except BlockingIOError:
                pass
          resp = buf.decode("utf-8", errors="replace").upper()
          if "+CPIN: READY" in resp:
            result = ("ready", "")
          elif "SIM PIN" in resp or "SIM PUK" in resp or "PH-SIM" in resp:
            result = ("pin", "SIM PIN 잠금 — PIN 해제가 필요합니다.")
          elif "+CME ERROR: 10" in resp or "+CME ERROR: 13" in resp or "+CME ERROR: 14" in resp or "+CME ERROR: 15" in resp or "ERROR" in resp:
            result = ("missing", "유심 미인식 — SIM 카드가 장착되지 않았거나 인식되지 않습니다.")
        finally:
          os.close(fd)
    except (OSError, BlockingIOError):
      pass

  if result is None:
    if not modem:
      result = ("no_modem", "모뎀 미감지 — LTE 모뎀 상태를 읽을 수 없습니다.")
    elif state in ("INITIALIZING", "DISCONNECTING", "UNKNOWN", ""):
      result = ("missing", "유심 미인식 — SIM 카드가 장착되지 않았거나 인식되지 않습니다.")
    else:
      result = ("unknown", "유심 상태 확인 중입니다.")

  _SIM_CACHE["status"], _SIM_CACHE["msg"] = result
  _SIM_CACHE["queried_at"] = now
  return result


def _parse_serving_cell(extra: str) -> dict[str, int | str | None]:
  out: dict[str, int | str | None] = {
    "rsrp_dbm": None,
    "rsrq_db": None,
    "rssi_dbm": None,
    "sinr": None,
    "tac": None,
    "cell_id": None,
    "duplex": None,
  }
  if not extra or not extra.startswith("servingcell,"):
    return out
  parts = [p.strip() for p in extra.split(",")]
  # servingcell,state,LTE,FDD,450,06,50EB1A,143,100,1,5,5,915F,-96,-9,-67,15,18
  if len(parts) >= 17 and parts[2].upper() == "LTE":
    out["duplex"] = parts[3]
    out["cell_id"] = parts[6]
    out["tac"] = parts[12]
    for key, idx in (("rsrp_dbm", 13), ("rsrq_db", 14), ("rssi_dbm", 15), ("sinr", 16)):
      try:
        out[key] = int(parts[idx])
      except ValueError:
        pass
  return out


def _mask_id(val: str, head: int = 4, tail: int = 4) -> str:
  if not val:
    return "-"
  if len(val) <= head + tail:
    return val
  return f"{val[:head]}••••{val[-tail:]}"


def get_cellular_state() -> dict[str, object]:
  sess_rx, sess_tx, src = sample_usage(force_save=False)
  modem = _read_modem_shm()
  iccid = str(modem.get("iccid") or "")
  sim_status, sim_message = _detect_sim_status(modem)
  sim_phone = _query_sim_phone(iccid) if sim_status == "ready" else ""
  serving = _parse_serving_cell(str(modem.get("extra") or ""))
  temps = modem.get("temperatures")
  temp_c = int(temps[0]) if isinstance(temps, list) and temps and isinstance(temps[0], (int, float)) else None

  today = _now_local()
  with _LOCK:
    st = _load_usage_locked()
    cfg = dict(st["config"])
    c_start, c_end, days_left = _cycle_bounds(today, int(cfg["reset_day"]))
    cycle_rx = int(st["cycle_rx_bytes"])
    cycle_tx = int(st["cycle_tx_bytes"])
    today_rx = int(st["today_rx_bytes"])
    today_tx = int(st["today_tx_bytes"])
    total_rx = int(st["total_rx_bytes"])
    total_tx = int(st["total_tx_bytes"])
    history = list(st["history"])
    updated_at = st["updated_at"]

  cycle_used_bytes = cycle_rx + cycle_tx
  offset_bytes = int(round(float(cfg["offset_used_mb"]) * 1024 * 1024))
  effective_used_bytes = cycle_used_bytes + offset_bytes
  limit_bytes = int(round(float(cfg["plan_limit_mb"]) * 1024 * 1024))
  remaining_bytes = max(0, limit_bytes - effective_used_bytes) if limit_bytes > 0 else None
  remaining_pct = round((remaining_bytes / limit_bytes) * 100.0, 1) if (limit_bytes > 0 and remaining_bytes is not None) else None
  used_pct = round(min(100.0, (effective_used_bytes / limit_bytes) * 100.0), 1) if limit_bytes > 0 else None

  phone_override = str(cfg.get("phone_override") or "").strip()
  phone_number = phone_override or sim_phone
  phone_source = "manual" if phone_override else ("sim" if sim_phone else "none")

  return {
    "modem_present": bool(modem),
    "connected": bool(modem.get("connected", False)),
    "state": str(modem.get("state") or "UNKNOWN"),
    "sim_status": sim_status,
    "sim_message": sim_message,
    "operator": str(modem.get("operator") or ""),
    "mcc_mnc": str(modem.get("mcc_mnc") or ""),
    "network_type": str(modem.get("network_type") or "unknown"),
    "band": str(modem.get("band") or ""),
    "channel": modem.get("channel"),
    "registration": str(modem.get("registration") or "unknown"),
    "ip_address": str(modem.get("ip_address") or ""),
    "signal_strength": modem.get("signal_strength"),
    "signal_quality": modem.get("signal_quality"),
    "serving": serving,
    "temperature_c": temp_c,
    "modem_version": str(modem.get("modem_version") or ""),
    "iccid_masked": _mask_id(iccid, 6, 4),
    "imei_masked": _mask_id(str(modem.get("imei") or ""), 4, 4),
    "phone_number": phone_number,
    "phone_source": phone_source,
    "sim_phone_number": sim_phone,
    "counter_source": src,
    "session": {
      "rx_bytes": sess_rx,
      "tx_bytes": sess_tx,
      "total_bytes": sess_rx + sess_tx,
    },
    "today": {
      "date": today.isoformat(),
      "rx_bytes": today_rx,
      "tx_bytes": today_tx,
      "total_bytes": today_rx + today_tx,
    },
    "cycle": {
      "start": c_start,
      "end": c_end,
      "days_left": days_left,
      "rx_bytes": cycle_rx,
      "tx_bytes": cycle_tx,
      "device_used_bytes": cycle_used_bytes,
      "offset_bytes": offset_bytes,
      "used_bytes": effective_used_bytes,
      "limit_bytes": limit_bytes,
      "remaining_bytes": remaining_bytes,
      "remaining_pct": remaining_pct,
      "used_pct": used_pct,
    },
    "total": {
      "rx_bytes": total_rx,
      "tx_bytes": total_tx,
      "total_bytes": total_rx + total_tx,
    },
    "config": cfg,
    "history": history,
    "usage_path": _USAGE_PATH,
    "updated_at": updated_at,
  }


def update_cellular_config(body: dict) -> tuple[bool, str, dict[str, object]]:
  err = ""
  with _LOCK:
    st = _load_usage_locked()
    cfg = st["config"]
    if "plan_limit_mb" in body:
      val = body["plan_limit_mb"]
      if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0 or val > 10_000_000:
        err = "plan_limit_mb must be 0~10000000"
      else:
        cfg["plan_limit_mb"] = round(float(val), 2)
    if not err and "reset_day" in body:
      val = body["reset_day"]
      if isinstance(val, bool) or not isinstance(val, (int, float)) or int(val) < 1 or int(val) > 28:
        err = "reset_day must be 1~28"
      else:
        cfg["reset_day"] = int(val)
    if not err and "offset_used_mb" in body:
      val = body["offset_used_mb"]
      if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0 or val > 10_000_000:
        err = "offset_used_mb must be 0~10000000"
      else:
        cfg["offset_used_mb"] = round(float(val), 2)
    if not err and "phone_override" in body:
      raw_p = str(body["phone_override"] or "").strip()
      if len(raw_p) > 32:
        err = "phone_override too long"
      else:
        cfg["phone_override"] = _format_korean_phone(raw_p) if raw_p else ""
    if not err:
      _roll_windows_locked(st, _now_local())
      _save_usage_locked(st)
  if err:
    return False, err, get_cellular_state()
  return True, "셀룰러 설정을 저장했습니다.", get_cellular_state()


def reset_cellular_usage(scope: str = "cycle") -> tuple[bool, str, dict[str, object]]:
  if scope not in ("cycle", "total"):
    return False, "scope must be 'cycle' or 'total'", get_cellular_state()
  with _LOCK:
    st = _load_usage_locked()
    st["cycle_rx_bytes"] = 0
    st["cycle_tx_bytes"] = 0
    st["config"]["offset_used_mb"] = 0.0
    if scope == "total":
      st["today_rx_bytes"] = 0
      st["today_tx_bytes"] = 0
      st["total_rx_bytes"] = 0
      st["total_tx_bytes"] = 0
      st["history"] = []
    _save_usage_locked(st)
  msg = "전체 누적 사용량을 초기화했습니다." if scope == "total" else "이번 주기 사용량을 초기화했습니다."
  return True, msg, get_cellular_state()


def start_background_sampler(interval_s: float = 30.0) -> None:
  global _SAMPLER_STARTED
  with _LOCK:
    if _SAMPLER_STARTED:
      return
    _SAMPLER_STARTED = True

  def _loop() -> None:
    while True:
      try:
        sample_usage(force_save=False)
      except Exception:
        pass
      time.sleep(interval_s)

  threading.Thread(target=_loop, daemon=True, name="cellular-usage-sampler").start()
