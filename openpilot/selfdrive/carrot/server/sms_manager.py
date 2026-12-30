#!/usr/bin/env python3
"""Quectel AT PDU-mode SMS manager (Korean UCS-2 + GSM-7 + multipart UDH) with persistent history."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import random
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

_MODEM_AT_PORT = os.environ.get("CARROT_MODEM_AT_PORT", "/dev/modem_at0")
_MODEM_AT_LOCK = os.environ.get("CARROT_MODEM_AT_LOCK", "/dev/shm/modem.lock")
_DATA_DIR = os.environ.get("CARROT_DATA_DIR", "/data/carrot")
_HISTORY_PATH = os.environ.get(
  "CARROT_SMS_HISTORY_PATH",
  os.path.join(_DATA_DIR, "state", "sms_history.json"),
)
_MAX_HISTORY = 200
_MAX_SMS_LEN = 500
_LOCK = threading.Lock()
_HISTORY_MEM: list[dict] | None = None
_GSM7_BASIC = (
  "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ\x1bÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
  "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
_GSM7_EXT = {
  0x0A: "\f", 0x14: "^", 0x28: "{", 0x29: "}", 0x2F: "\\",
  0x3C: "[", 0x3D: "~", 0x3E: "]", 0x40: "|", 0x65: "€",
}
_CMS_ERRORS = {
  10: "SIM 카드 없음",
  11: "SIM PIN 필요",
  21: "통신사 미지원 명령",
  28: "수신자 미지정",
  30: "네트워크 서비스 없음",
  38: "네트워크 오류 (데이터 전용 유심 발신 차단 가능)",
  41: "일시적 장애",
  42: "네트워크 혼잡",
  69: "요청된 기능 미지원",
  302: "허용되지 않은 동작",
  303: "지원되지 않는 동작",
  304: "잘못된 PDU 파라미터",
  305: "잘못된 텍스트 파라미터",
  330: "SMSC 주소 없음",
  331: "네트워크 서비스 없음",
  332: "네트워크 응답 시간 초과",
  500: "알 수 없는 모뎀 오류",
}


def _swap_semi_octets(digits: str) -> str:
  if len(digits) % 2 == 1:
    digits += "F"
  return "".join(digits[i + 1] + digits[i] for i in range(0, len(digits), 2))


def _unswap_semi_octets(data: bytes) -> str:
  out = []
  for b in data:
    lo = b & 0x0F
    hi = (b >> 4) & 0x0F
    if lo < 10:
      out.append(str(lo))
    if hi < 10:
      out.append(str(hi))
  return "".join(out)


def _decode_gsm7(data: bytes, septet_count: int, skip_septets: int = 0) -> str:
  # Unpack 7-bit septets LSB-first
  bit_buf = 0
  bits = 0
  septets: list[int] = []
  for b in data:
    bit_buf |= b << bits
    bits += 8
    while bits >= 7:
      septets.append(bit_buf & 0x7F)
      bit_buf >>= 7
      bits -= 7
  septets = septets[skip_septets:septet_count]
  chars: list[str] = []
  escaped = False
  for val in septets:
    if escaped:
      chars.append(_GSM7_EXT.get(val, ""))
      escaped = False
    elif val == 0x1B:
      escaped = True
    elif val < len(_GSM7_BASIC):
      chars.append(_GSM7_BASIC[val])
  return "".join(chars)


def _format_phone(raw: str) -> str:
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
  return digits or raw.strip()


def _parse_timestamp(raw7: bytes) -> str:
  if len(raw7) != 7:
    return ""
  vals = []
  for b in raw7[:6]:
    lo = b & 0x0F
    hi = (b >> 4) & 0x0F
    vals.append(lo * 10 + hi)
  yy, mm, dd, hh, mi, ss = vals
  tz_byte = raw7[6]
  neg = bool(tz_byte & 0x08)
  tz_lo = tz_byte & 0x07
  tz_hi = (tz_byte >> 4) & 0x0F
  tz_q = tz_lo * 10 + tz_hi
  tz_min = (-1 if neg else 1) * tz_q * 15
  try:
    tz = datetime.timezone(datetime.timedelta(minutes=tz_min))
    dt = datetime.datetime(2000 + yy, mm, dd, hh, mi, ss, tzinfo=tz)
    return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")
  except ValueError:
    return f"20{yy:02d}-{mm:02d}-{dd:02d} {hh:02d}:{mi:02d}:{ss:02d}"


def decode_deliver_pdu(hex_pdu: str) -> dict | None:
  """Decode a 3GPP TS 23.040 SMS-DELIVER PDU (supports GSM-7, 8-bit, UCS-2, and UDH multipart)."""
  raw_hex = re.sub(r"\s+", "", hex_pdu or "").upper()
  if not raw_hex or len(raw_hex) % 2 != 0:
    return None
  try:
    b = bytes.fromhex(raw_hex)
  except ValueError:
    return None
  if len(b) < 4:
    return None

  idx = 0
  smsc_len = b[idx]
  idx += 1
  if idx + smsc_len > len(b):
    return None
  idx += smsc_len

  if idx >= len(b):
    return None
  first_octet = b[idx]
  idx += 1
  mti = first_octet & 0x03
  if mti != 0x00:  # Not SMS-DELIVER
    return None
  udhi = bool(first_octet & 0x40)

  if idx + 2 > len(b):
    return None
  oa_digits = b[idx]
  oa_type = b[idx + 1]
  idx += 2
  oa_bytes = (oa_digits + 1) // 2
  if idx + oa_bytes > len(b):
    return None
  oa_raw = b[idx:idx + oa_bytes]
  idx += oa_bytes
  if (oa_type & 0x70) == 0x50:  # Alphanumeric GSM-7 sender
    sender = _decode_gsm7(oa_raw, (oa_bytes * 8) // 7)
  else:
    digits = _unswap_semi_octets(oa_raw)[:oa_digits]
    if (oa_type & 0x70) == 0x10 and digits:
      digits = "+" + digits
    sender = _format_phone(digits)

  if idx + 9 > len(b):
    return None
  _pid = b[idx]
  dcs = b[idx + 1]
  scts = b[idx + 2:idx + 9]
  idx += 9
  timestamp = _parse_timestamp(scts)

  if idx >= len(b):
    return None
  udl = b[idx]
  idx += 1
  ud = b[idx:]

  udh_ref = None
  udh_total = 1
  udh_seq = 1
  ud_header_len = 0
  if udhi and len(ud) >= 1:
    udhl = ud[0]
    ud_header_len = 1 + udhl
    p = 1
    while p + 2 <= ud_header_len and p + 2 <= len(ud):
      iei = ud[p]
      ielen = ud[p + 1]
      ied = ud[p + 2:p + 2 + ielen]
      if iei == 0x00 and ielen == 3:
        udh_ref, udh_total, udh_seq = ied[0], ied[1], ied[2]
      elif iei == 0x08 and ielen == 4:
        udh_ref = (ied[0] << 8) | ied[1]
        udh_total, udh_seq = ied[2], ied[3]
      p += 2 + ielen

  # Determine encoding from TP-DCS
  if (dcs & 0x0C) == 0x08:  # UCS-2 (UTF-16BE)
    payload = ud[ud_header_len:]
    if len(payload) % 2 == 1:
      payload = payload[:-1]
    text = payload.decode("utf-16-be", errors="replace")
  elif (dcs & 0x0C) == 0x04:  # 8-bit binary
    payload = ud[ud_header_len:]
    try:
      text = payload.decode("utf-8")
    except UnicodeDecodeError:
      text = payload.decode("cp949", errors="replace")
  else:  # GSM 7-bit default alphabet
    skip_septets = ((ud_header_len * 8) + 6) // 7 if ud_header_len else 0
    text = _decode_gsm7(ud, udl, skip_septets=skip_septets)

  return {
    "sender": sender,
    "timestamp": timestamp,
    "text": text,
    "udh_ref": udh_ref,
    "udh_total": max(1, udh_total),
    "udh_seq": max(1, udh_seq),
    "dcs": dcs,
  }


def encode_submit_pdus(recipient: str, text: str) -> list[tuple[int, str]]:
  """Encode Korean/Unicode SMS into one or more 3GPP SMS-SUBMIT UCS-2 PDUs.
  Returns list of (tpdu_length_bytes, full_pdu_hex_with_00_smsc_prefix).
  """
  cleaned = re.sub(r"[^\d+]", "", recipient or "").strip()
  if not cleaned:
    raise ValueError("수신 번호를 입력해 주세요.")
  if cleaned.startswith("+"):
    digits = cleaned[1:]
    toa = "91"
  else:
    digits = cleaned
    toa = "81"
  if not digits.isdigit() or len(digits) < 2 or len(digits) > 20:
    raise ValueError("유효한 수신 번호 형식이 아닙니다.")
  if not text:
    raise ValueError("문자 내용을 입력해 주세요.")

  da_len = f"{len(digits):02X}"
  da_addr = _swap_semi_octets(digits)
  raw_u16 = text.encode("utf-16-be")
  # Split safely on UTF-16 code-unit boundaries (70 chars single, 67 chars multipart)
  max_single_bytes = 140
  if len(raw_u16) <= max_single_bytes:
    segments = [(False, raw_u16)]
  else:
    # 6-byte UDH (05 00 03 RR NN SS) leaves 134 bytes = 67 UTF-16 code units per part
    seg_bytes = 134
    chunks = []
    pos = 0
    while pos < len(raw_u16):
      end = min(len(raw_u16), pos + seg_bytes)
      # Avoid splitting a UTF-16 surrogate pair
      if end < len(raw_u16) and end - pos >= 2:
        code_unit = int.from_bytes(raw_u16[end - 2:end], "big")
        if 0xD800 <= code_unit <= 0xDBFF:
          end -= 2
      chunks.append(raw_u16[pos:end])
      pos = end
    if len(chunks) > 255:
      raise ValueError("문자 내용이 너무 깁니다.")
    segments = [(True, ch) for ch in chunks]

  ref = random.randint(0, 255)
  total = len(segments)
  out: list[tuple[int, str]] = []
  for seq_idx, (has_udh, payload) in enumerate(segments, start=1):
    first_octet = "41" if has_udh else "01"
    if has_udh:
      udh = bytes([0x05, 0x00, 0x03, ref, total, seq_idx])
      ud = udh + payload
    else:
      ud = payload
    tpdu_hex = (
      first_octet
      + "00"            # TP-MR
      + da_len
      + toa
      + da_addr
      + "00"            # TP-PID
      + "08"            # TP-DCS (UCS-2)
      + f"{len(ud):02X}"
      + ud.hex().upper()
    )
    tpdu_len = len(tpdu_hex) // 2
    out.append((tpdu_len, "00" + tpdu_hex))
  return out


def _reassemble_multipart(items: list[dict]) -> list[dict]:
  groups: dict[tuple[str, int, int], list[dict]] = {}
  singles: list[dict] = []
  for item in items:
    if item["udh_ref"] is not None and item["udh_total"] > 1:
      key = (item["sender"], item["udh_ref"], item["udh_total"])
      groups.setdefault(key, []).append(item)
    else:
      singles.append(item)

  merged: list[dict] = []
  for item in singles:
    merged.append({
      "sender": item["sender"],
      "timestamp": item["timestamp"],
      "text": item["text"],
      "modem_refs": [item["modem_ref"]],
    })
  for (_sender, _ref, _total), parts in groups.items():
    parts.sort(key=lambda x: x["udh_seq"])
    merged.append({
      "sender": parts[0]["sender"],
      "timestamp": parts[0]["timestamp"],
      "text": "".join(p["text"] for p in parts),
      "modem_refs": [p["modem_ref"] for p in parts],
    })
  return merged


def _msg_id(direction: str, peer: str, timestamp: str, text: str) -> str:
  raw = f"{direction}|{peer}|{timestamp}|{text}".encode("utf-8", errors="replace")
  return hashlib.sha1(raw).hexdigest()[:16]


def _load_history_locked() -> list[dict]:
  global _HISTORY_MEM
  if _HISTORY_MEM is not None:
    return _HISTORY_MEM
  items: list[dict] = []
  try:
    with open(_HISTORY_PATH, "r", encoding="utf-8") as f:
      raw = json.load(f)
    if isinstance(raw, list):
      items = [x for x in raw if isinstance(x, dict)][-_MAX_HISTORY:]
  except (OSError, ValueError):
    pass
  _HISTORY_MEM = items
  return _HISTORY_MEM


def _save_history_locked(items: list[dict]) -> None:
  parent = os.path.dirname(_HISTORY_PATH)
  if parent:
    os.makedirs(parent, mode=0o700, exist_ok=True)
  tmp = f"{_HISTORY_PATH}.tmp.{os.getpid()}"
  fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
  with os.fdopen(fd, "w", encoding="utf-8") as f:
    json.dump(items[-_MAX_HISTORY:], f, ensure_ascii=False, indent=2)
    f.flush()
    os.fsync(f.fileno())
  os.replace(tmp, _HISTORY_PATH)


def _open_at_port():
  fd = os.open(_MODEM_AT_PORT, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
  attrs = termios.tcgetattr(fd)
  attrs[0] = 0
  attrs[1] = 0
  attrs[3] = 0
  attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
  termios.tcsetattr(fd, termios.TCSANOW, attrs)
  termios.tcflush(fd, termios.TCIOFLUSH)
  return fd


def _send_at(fd: int, cmd: str, timeout: float = 2.5, wait_prompt: bool = False) -> str:
  os.write(fd, (cmd + "\r").encode("ascii", errors="ignore"))
  buf = b""
  end = time.monotonic() + timeout
  while time.monotonic() < end:
    r, _, _ = select.select([fd], [], [], 0.08)
    if r:
      try:
        chunk = os.read(fd, 4096)
      except BlockingIOError:
        continue
      if not chunk:
        continue
      buf += chunk
      if wait_prompt and b">" in buf:
        break
      if b"\r\nOK\r\n" in buf or buf.strip() == b"OK" or b"\r\nERROR" in buf or b"+CMS ERROR" in buf or b"+CME ERROR" in buf:
        break
  return buf.decode("utf-8", errors="replace")


def _parse_cmgl(resp: str, storage: str) -> list[dict]:
  lines = [ln.strip() for ln in resp.replace("\r", "\n").split("\n") if ln.strip()]
  parsed: list[dict] = []
  i = 0
  while i < len(lines):
    m = re.match(r"\+CMGL:\s*(\d+)\s*,\s*(\d+)\s*,[^,]*,\s*\d+", lines[i])
    if m and i + 1 < len(lines):
      idx_num = int(m.group(1))
      stat = int(m.group(2))
      pdu_hex = lines[i + 1]
      dec = decode_deliver_pdu(pdu_hex)
      if dec is not None:
        dec["modem_ref"] = {"storage": storage, "index": idx_num, "stat": stat}
        parsed.append(dec)
      i += 2
      continue
    i += 1
  return parsed


def _parse_cpms(resp: str) -> dict[str, dict[str, int]]:
  out: dict[str, dict[str, int]] = {}
  m = re.search(
    r'\+CPMS:\s*"([^"]+)"\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*"([^"]+)"\s*,\s*(\d+)\s*,\s*(\d+)',
    resp,
  )
  if m:
    out[m.group(1)] = {"used": int(m.group(2)), "total": int(m.group(3))}
    out[m.group(4)] = {"used": int(m.group(5)), "total": int(m.group(6))}
  return out


def _sync_from_modem() -> tuple[dict, str, str]:
  storage_info: dict = {}
  smsc = ""
  err = ""
  if not os.path.exists(_MODEM_AT_PORT) or fcntl is None or termios is None:
    return storage_info, smsc, "모뎀 AT 포트를 찾을 수 없습니다."

  raw_parts: list[dict] = []
  try:
    with open(_MODEM_AT_LOCK, "a+") as lk:
      fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
      fd = _open_at_port()
      try:
        _send_at(fd, "AT+CMGF=0", timeout=1.5)
        cpms_resp = _send_at(fd, "AT+CPMS?", timeout=1.5)
        storage_info = _parse_cpms(cpms_resp)
        csca_resp = _send_at(fd, "AT+CSCA?", timeout=1.5)
        mc = re.search(r'\+CSCA:\s*"([^"]+)"', csca_resp)
        if mc:
          smsc = mc.group(1)
        for st_name in ("ME", "SM"):
          _send_at(fd, f'AT+CPMS="{st_name}","{st_name}","ME"', timeout=1.5)
          resp = _send_at(fd, "AT+CMGL=4", timeout=3.0)
          raw_parts.extend(_parse_cmgl(resp, st_name))
        # Always keep incoming preferred storage on ME (255 slots)
        _send_at(fd, 'AT+CPMS="ME","ME","ME"', timeout=1.5)
      finally:
        os.close(fd)
  except OSError as exc:
    return storage_info, smsc, f"모뎀 통신 오류: {exc}"

  merged = _reassemble_multipart(raw_parts)
  with _LOCK:
    hist = _load_history_locked()
    by_id = {str(h.get("id")): h for h in hist}
    changed = False
    for m in merged:
      mid = _msg_id("in", m["sender"], m["timestamp"], m["text"])
      if mid in by_id:
        if by_id[mid].get("modem_refs") != m["modem_refs"]:
          by_id[mid]["modem_refs"] = m["modem_refs"]
          changed = True
      else:
        entry = {
          "id": mid,
          "direction": "in",
          "peer": m["sender"],
          "timestamp": m["timestamp"] or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
          "text": m["text"],
          "status": "received",
          "modem_refs": m["modem_refs"],
        }
        hist.append(entry)
        by_id[mid] = entry
        changed = True
    if changed:
      hist.sort(key=lambda x: str(x.get("timestamp") or ""))
      if len(hist) > _MAX_HISTORY:
        del hist[:-_MAX_HISTORY]
      try:
        _save_history_locked(hist)
      except OSError:
        pass
  return storage_info, smsc, err


def get_sms_state(refresh_modem: bool = True) -> dict[str, object]:
  storage: dict = {}
  smsc = ""
  error = ""
  if refresh_modem:
    storage, smsc, error = _sync_from_modem()
  with _LOCK:
    hist = list(_load_history_locked())
  hist.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)
  in_cnt = sum(1 for h in hist if h.get("direction") == "in")
  out_cnt = sum(1 for h in hist if h.get("direction") == "out")
  return {
    "messages": hist,
    "in_count": in_cnt,
    "out_count": out_cnt,
    "storage": storage,
    "smsc": smsc,
    "modem_available": os.path.exists(_MODEM_AT_PORT) and fcntl is not None,
    "error": error,
    "history_path": _HISTORY_PATH,
    "synced_at": round(time.time(), 3),
  }


def _extract_cms_error(resp: str) -> str:
  m = re.search(r"\+CMS ERROR:\s*(\d+)", resp)
  if m:
    code = int(m.group(1))
    desc = _CMS_ERRORS.get(code, "통신사 또는 모뎀 오류")
    return f"+CMS ERROR {code} ({desc})"
  if "ERROR" in resp:
    return resp.strip()[:160]
  return "응답 시간 초과 또는 모뎀 무응답"


def send_sms(body: dict) -> tuple[int, dict[str, object]]:
  to_raw = str(body.get("to") or "").strip()
  text = str(body.get("text") or "")
  if not text.strip():
    return 400, {"ok": False, "error": "문자 내용을 입력해 주세요."}
  if len(text) > _MAX_SMS_LEN:
    return 400, {"ok": False, "error": f"문자 내용은 최대 {_MAX_SMS_LEN}자까지 보낼 수 있습니다."}
  try:
    pdus = encode_submit_pdus(to_raw, text)
  except ValueError as exc:
    return 400, {"ok": False, "error": str(exc)}

  if not os.path.exists(_MODEM_AT_PORT) or fcntl is None or termios is None:
    return 503, {"ok": False, "error": "모뎀 AT 포트를 사용할 수 없습니다."}

  sent_refs: list[int] = []
  send_err = ""
  try:
    with open(_MODEM_AT_LOCK, "a+") as lk:
      fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
      fd = _open_at_port()
      try:
        _send_at(fd, "AT+CMGF=0", timeout=1.5)
        for tpdu_len, pdu_hex in pdus:
          prompt = _send_at(fd, f"AT+CMGS={tpdu_len}", timeout=5.0, wait_prompt=True)
          if ">" not in prompt:
            send_err = _extract_cms_error(prompt)
            break
          os.write(fd, (pdu_hex + "\x1a").encode("ascii"))
          buf = b""
          end = time.monotonic() + 25.0
          while time.monotonic() < end:
            r, _, _ = select.select([fd], [], [], 0.15)
            if r:
              try:
                chunk = os.read(fd, 1024)
              except BlockingIOError:
                continue
              if chunk:
                buf += chunk
                if b"+CMGS:" in buf and b"OK" in buf:
                  break
                if b"ERROR" in buf:
                  break
          resp = buf.decode("utf-8", errors="replace")
          mr_m = re.search(r"\+CMGS:\s*(\d+)", resp)
          if mr_m and "OK" in resp:
            sent_refs.append(int(mr_m.group(1)))
          else:
            send_err = _extract_cms_error(resp)
            break
      finally:
        os.close(fd)
  except OSError as exc:
    send_err = f"모뎀 통신 오류: {exc}"

  peer = _format_phone(to_raw)
  ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
  status_label = "sent" if not send_err else "failed"
  entry = {
    "id": _msg_id("out", peer, ts + f":{time.time_ns()}", text),
    "direction": "out",
    "peer": peer,
    "timestamp": ts,
    "text": text,
    "status": status_label,
    "parts": len(pdus),
    "message_refs": sent_refs,
    "error": send_err,
    "modem_refs": [],
  }
  with _LOCK:
    hist = _load_history_locked()
    hist.append(entry)
    if len(hist) > _MAX_HISTORY:
      del hist[:-_MAX_HISTORY]
    try:
      _save_history_locked(hist)
    except OSError:
      pass

  print(f"[grt_sms] send parts={len(pdus)} ok={not send_err}", flush=True)
  state = get_sms_state(refresh_modem=False)
  if send_err:
    return 502, {"ok": False, "error": f"문자 발신 실패: {send_err}", "entry": entry, **state}
  return 200, {"ok": True, "notice": f"문자를 보냈습니다. ({len(pdus)}건)", "entry": entry, **state}


def _delete_modem_refs(refs: list[dict]) -> None:
  if not refs or not os.path.exists(_MODEM_AT_PORT) or fcntl is None or termios is None:
    return
  try:
    with open(_MODEM_AT_LOCK, "a+") as lk:
      fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
      fd = _open_at_port()
      try:
        for ref in refs:
          storage = str(ref.get("storage") or "ME")
          if storage not in ("ME", "SM"):
            continue
          idx_num = ref.get("index")
          if isinstance(idx_num, int) and idx_num >= 0:
            _send_at(fd, f'AT+CPMS="{storage}","{storage}","ME"', timeout=1.5)
            _send_at(fd, f"AT+CMGD={idx_num}", timeout=2.0)
        _send_at(fd, 'AT+CPMS="ME","ME","ME"', timeout=1.5)
      finally:
        os.close(fd)
  except OSError:
    pass


def delete_sms(body: dict) -> tuple[bool, str, dict[str, object]]:
  clear_all = bool(body.get("clear_history", False))
  delete_modem = bool(body.get("delete_from_modem", True))
  target_id = str(body.get("id") or "").strip()

  refs_to_delete: list[dict] = []
  with _LOCK:
    hist = _load_history_locked()
    if clear_all:
      if delete_modem:
        for h in hist:
          refs_to_delete.extend(h.get("modem_refs") or [])
      hist.clear()
      _save_history_locked(hist)
      msg = "문자 내역을 모두 삭제했습니다."
    elif target_id:
      idx = next((i for i, h in enumerate(hist) if str(h.get("id")) == target_id), None)
      if idx is None:
        return False, "해당 문자를 찾지 못했습니다.", get_sms_state(refresh_modem=False)
      removed = hist.pop(idx)
      if delete_modem:
        refs_to_delete.extend(removed.get("modem_refs") or [])
      _save_history_locked(hist)
      msg = "문자를 삭제했습니다."
    else:
      return False, "id or clear_history required", get_sms_state(refresh_modem=False)

  if refs_to_delete:
    _delete_modem_refs(refs_to_delete)
  return True, msg, get_sms_state(refresh_modem=False)
