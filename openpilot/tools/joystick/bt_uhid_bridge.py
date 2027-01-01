"""Direct L2CAP (PSM 0x0011/0x0013) -> /dev/uhid HID bridge for Switch Pro controllers.

Bypasses BlueZ's SDP continuation parser (which fails with EIO(5) on some 0x05D6
Switch Pro clones) by connecting L2CAP HID_Control / HID_Interrupt directly and
registering the exact 170-byte 05 01 09 05 report descriptor with kernel /dev/uhid.
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import json
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time

UHID_PATH = "/dev/uhid"
UHID_STATUS_PATH = "/dev/shm/carrot-bt-uhid.json"
UHID_PID_PATH = "/tmp/carrot_bt_uhid.pid"

# Exact 170-byte HID report descriptor extracted from 98:B6:E9:FD:32:D1 (057E:2009)
SWITCH_PRO_057E_2009_RDESC = bytes.fromhex(
  "05010905A1010601FF852109217508953081028530093075089530810285310931"
  "7508966901810285320932750896690181028533093375089669018102853F0509"
  "190129101500250175019510810205010939150025077504950181420509750495"
  "0181010501093009310933093416000027FFFF00007510950481020601FF850109"
  "017508953091028510091075089530910285110911750895309102851209127508"
  "95309102C0"
)
# Exact SDP records captured from Windows BTHPORT registry for 98:B6:E9:FD:32:D1
# Used to pre-seed BlueZ so bluetoothd never sends multi-record SDP UUID=0x0100 (crashes Jieli 0x05D6 at tid 5).
SWITCH_PRO_SDP_RECORD_00010000 = (
  "36017D0900000A000100000900013503191124090004350D350619010009001135"
  "031900110900053503191002090006350909656E09006A09010009000935083506"
  "19112409010109000D350F350D3506190100090013350319001109010025105769"
  "72656C6573732047616D65706164090101250747616D6570616409010225084E69"
  "6E74656E646F090201090111090202080809020308210902042801090205280109"
  "020635B035AE082225AA05010905A1010601FF8521092175089530810285300930"
  "750895308102853109317508966901810285320932750896690181028533093375"
  "089669018102853F05091901291015002501750195108102050109391500250775"
  "049501814205097504950181010501093009310933093416000027FFFF00007510"
  "950481020601FF8501090175089530910285100910750895309102851109117508"
  "9530910285120912750895309102C0090207350835060904090901000902092801"
  "09020A280109020C090C8009020D280009020E2800"
)
SWITCH_PRO_SDP_RECORD_00010001 = (
  "36008C0900000A000100010900013503191200090004350D350619010009000135"
  "03190001090006350909656E09006A090100090009350835061912000901000901"
  "00251B576972656C6573732047616D6570616420506E5020536572766572090101"
  "250747616D6570616409020009010309020109057E090202092009090203090001"
  "0902042801090205090002"
)

HID_PSM_CONTROL = 0x0011
HID_PSM_INTERRUPT = 0x0013
SOL_BLUETOOTH = getattr(socket, "SOL_BLUETOOTH", 274)
BT_SECURITY = getattr(socket, "BT_SECURITY", 4)
BT_SECURITY_LOW = 1
BT_SECURITY_MEDIUM = 2

# Linux /usr/include/linux/uhid.h event types
UHID_DESTROY = 1
UHID_OUTPUT = 6
UHID_GET_REPORT = 9
UHID_GET_REPORT_REPLY = 10
UHID_CREATE2 = 11
UHID_INPUT2 = 12
UHID_SET_REPORT = 13
UHID_SET_REPORT_REPLY = 14
UHID_DATA_MAX = 4096
BUS_BLUETOOTH = 0x0005

_STOP_REQUESTED = False


def _handle_stop(_signum, _frame) -> None:
  global _STOP_REQUESTED
  _STOP_REQUESTED = True


def _write_json_atomic(path: str, data: dict) -> None:
  parent = os.path.dirname(path) or "/tmp"
  os.makedirs(parent, exist_ok=True)
  payload = json.dumps(data, ensure_ascii=False) + "\n"
  fd, tmp_path = tempfile.mkstemp(prefix=".bt_uhid_", suffix=".tmp", dir=parent)
  try:
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
      f.write(payload)
      f.flush()
    os.replace(tmp_path, path)
  finally:
    if os.path.exists(tmp_path):
      with suppress(OSError):
        os.unlink(tmp_path)


def _unlink_quiet(path: str) -> None:
  with suppress(OSError):
    if os.path.exists(path):
      os.unlink(path)


def build_uhid_create2(
  name: str,
  uniq: str,
  rdesc: bytes,
  vendor: int = 0x057E,
  product: int = 0x2009,
  version: int = 0x0001,
  phys: str = "carrot-bt-uhid",
) -> bytes:
  name_b = str(name or "Pro Controller").encode("utf-8", errors="ignore")[:127]
  phys_b = str(phys or "carrot-bt-uhid").encode("utf-8", errors="ignore")[:63]
  uniq_b = str(uniq or "").upper().encode("ascii", errors="ignore")[:63]
  hdr = struct.pack(
    "<I128s64s64sHHIIII",
    UHID_CREATE2,
    name_b,
    phys_b,
    uniq_b,
    len(rdesc),
    BUS_BLUETOOTH,
    int(vendor),
    int(product),
    int(version),
    0,
  )
  return hdr + bytes(rdesc)


def build_uhid_input2(report: bytes) -> bytes:
  data = bytes(report[:UHID_DATA_MAX])
  return struct.pack("<IH", UHID_INPUT2, len(data)) + data


def build_uhid_destroy() -> bytes:
  return struct.pack("<I", UHID_DESTROY)


def build_uhid_get_report_reply(req_id: int, err: int = 5, data: bytes = b"") -> bytes:
  payload = bytes(data[:UHID_DATA_MAX])
  return struct.pack("<IIHH", UHID_GET_REPORT_REPLY, int(req_id), int(err), len(payload)) + payload


def build_uhid_set_report_reply(req_id: int, err: int = 0) -> bytes:
  return struct.pack("<IIH", UHID_SET_REPORT_REPLY, int(req_id), int(err))


def ensure_uhid_access() -> None:
  if os.access(UHID_PATH, os.R_OK | os.W_OK):
    return
  for args in (
    ["sudo", "-n", "timeout", "2", "chgrp", "gpio", UHID_PATH],
    ["sudo", "-n", "timeout", "2", "chmod", "660", UHID_PATH],
  ):
    with suppress(Exception):
      subprocess.run(args, check=False, timeout=3, stdin=subprocess.DEVNULL, capture_output=True)


def stop_existing_bridge(timeout_s: float = 2.0) -> None:
  pid = 0
  try:
    with open(UHID_PID_PATH, "r", encoding="utf-8") as f:
      pid = int(f.read().strip())
  except Exception:
    pid = 0
  if pid > 0 and pid != os.getpid():
    with suppress(OSError):
      os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
      try:
        os.kill(pid, 0)
      except OSError:
        break
      time.sleep(0.05)
    with suppress(OSError):
      os.kill(pid, signal.SIGKILL)
  _unlink_quiet(UHID_PID_PATH)
  _unlink_quiet(UHID_STATUS_PATH)


def read_status(max_age_s: float = 2.5) -> dict | None:
  try:
    with open(UHID_STATUS_PATH, "r", encoding="utf-8") as f:
      data = json.load(f)
    if not isinstance(data, dict):
      return None
    ts = float(data.get("monotonic", 0.0))
    if 0.0 <= (time.monotonic() - ts) < max_age_s:
      return data
  except Exception:
    pass
  return None


def _connect_l2cap_pair(mac: str, sec_level: int, timeout_s: float = 8.0) -> tuple[socket.socket, socket.socket]:
  ctrl = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
  intr = None
  try:
    ctrl.setsockopt(SOL_BLUETOOTH, BT_SECURITY, struct.pack("BB", sec_level, 0))
    ctrl.settimeout(timeout_s)
    ctrl.connect((mac, HID_PSM_CONTROL))

    intr = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
    intr.setsockopt(SOL_BLUETOOTH, BT_SECURITY, struct.pack("BB", sec_level, 0))
    intr.settimeout(timeout_s)
    intr.connect((mac, HID_PSM_INTERRUPT))

    ctrl.setblocking(False)
    intr.setblocking(False)
    return ctrl, intr
  except BaseException:
    if intr is not None:
      with suppress(OSError):
        intr.close()
    with suppress(OSError):
      ctrl.close()
    raise


def _publish_status(mac: str, name: str, sec_level: int, connected: bool, error: str = "") -> None:
  _write_json_atomic(UHID_STATUS_PATH, {
    "connected": bool(connected),
    "address": mac,
    "name": name,
    "sec_level": int(sec_level),
    "pid": os.getpid(),
    "monotonic": time.monotonic(),
    "error": error,
  })


def connect_and_serve(
  mac: str,
  name: str = "Pro Controller",
  vendor: int = 0x057E,
  product: int = 0x2009,
  rdesc: bytes = SWITCH_PRO_057E_2009_RDESC,
) -> int:
  global _STOP_REQUESTED
  _STOP_REQUESTED = False
  signal.signal(signal.SIGTERM, _handle_stop)
  signal.signal(signal.SIGINT, _handle_stop)

  mac_norm = str(mac or "").strip().upper()
  stop_existing_bridge()
  with open(UHID_PID_PATH, "w", encoding="utf-8") as f:
    f.write(f"{os.getpid()}\n")

  ctrl = None
  intr = None
  uhid_fd = -1
  used_sec = 0
  try:
    ensure_uhid_access()
    _publish_status(mac_norm, name, 0, False, "connecting L2CAP HID")
    last_exc = None
    for sec_level in (BT_SECURITY_MEDIUM, BT_SECURITY_LOW):
      try:
        print(f"[bt_uhid] connecting L2CAP {mac_norm} (sec_level={sec_level})...", flush=True)
        ctrl, intr = _connect_l2cap_pair(mac_norm, sec_level, timeout_s=8.0)
        used_sec = sec_level
        print(f"[bt_uhid] L2CAP connected (PSM 0x11/0x13, sec_level={sec_level})", flush=True)
        break
      except OSError as exc:
        last_exc = exc
        print(f"[bt_uhid] sec_level={sec_level} failed: {exc}", flush=True)
        time.sleep(0.25)

    if ctrl is None or intr is None:
      _publish_status(mac_norm, name, 0, False, str(last_exc or "L2CAP connect failed"))
      return 1

    uhid_fd = os.open(UHID_PATH, os.O_RDWR | os.O_NONBLOCK)
    os.write(uhid_fd, build_uhid_create2(name, mac_norm, rdesc, vendor=vendor, product=product))
    print(f"[bt_uhid] /dev/uhid device created for {name} ({mac_norm})", flush=True)

    last_hb = 0.0
    in_reports = 0
    while not _STOP_REQUESTED:
      now = time.monotonic()
      if now - last_hb >= 0.5:
        _publish_status(mac_norm, name, used_sec, True)
        last_hb = now

      try:
        readable, _, _ = select.select([ctrl, intr, uhid_fd], [], [], 0.25)
      except (OSError, ValueError):
        break

      if intr in readable:
        try:
          pkt = intr.recv(512)
        except BlockingIOError:
          pkt = None
        except OSError as exc:
          print(f"[bt_uhid] intr recv error: {exc}", flush=True)
          break
        if pkt is not None:
          if not pkt:
            print("[bt_uhid] intr closed by peer", flush=True)
            break
          if pkt[0] == 0xA1 and len(pkt) > 1:
            with suppress(BlockingIOError, OSError):
              os.write(uhid_fd, build_uhid_input2(pkt[1:]))
              in_reports += 1
              if in_reports == 1:
                print(f"[bt_uhid] first HID input report ({len(pkt) - 1} bytes, id=0x{pkt[1]:02X})", flush=True)

      if ctrl in readable:
        try:
          pkt = ctrl.recv(512)
        except BlockingIOError:
          pkt = None
        except OSError as exc:
          print(f"[bt_uhid] ctrl recv error: {exc}", flush=True)
          break
        if pkt is not None:
          if not pkt:
            print("[bt_uhid] ctrl closed by peer", flush=True)
            break
          # Acknowledge HIDP SET_PROTOCOL / SET_IDLE / CONTROL handshakes cleanly.
          if (pkt[0] & 0xF0) in (0x60, 0x70):
            with suppress(OSError):
              ctrl.send(b"\x00")

      if uhid_fd in readable:
        try:
          buf = os.read(uhid_fd, 4380)
        except BlockingIOError:
          buf = b""
        except OSError as exc:
          print(f"[bt_uhid] uhid read error: {exc}", flush=True)
          break
        if len(buf) >= 4:
          ev_type = struct.unpack_from("<I", buf, 0)[0]
          if ev_type == UHID_OUTPUT and len(buf) >= 4 + UHID_DATA_MAX + 2:
            size = struct.unpack_from("<H", buf, 4 + UHID_DATA_MAX)[0]
            payload = buf[4:4 + min(size, UHID_DATA_MAX)]
            if payload:
              with suppress(OSError):
                intr.send(b"\xA2" + payload)
          elif ev_type == UHID_GET_REPORT and len(buf) >= 8:
            req_id = struct.unpack_from("<I", buf, 4)[0]
            with suppress(OSError):
              os.write(uhid_fd, build_uhid_get_report_reply(req_id, err=5))
          elif ev_type == UHID_SET_REPORT and len(buf) >= 8:
            req_id = struct.unpack_from("<I", buf, 4)[0]
            with suppress(OSError):
              os.write(uhid_fd, build_uhid_set_report_reply(req_id, err=0))
    return 0
  finally:
    if uhid_fd >= 0:
      with suppress(OSError):
        os.write(uhid_fd, build_uhid_destroy())
      with suppress(OSError):
        os.close(uhid_fd)
    for sock in (intr, ctrl):
      if sock is not None:
        with suppress(OSError):
          sock.close()
    _unlink_quiet(UHID_STATUS_PATH)
    _unlink_quiet(UHID_PID_PATH)


def run_self_test() -> int:
  from openpilot.tools.joystick import bt_gamepad

  ensure_uhid_access()
  dummy_mac = "98:B6:E9:00:00:01"
  uhid_fd = os.open(UHID_PATH, os.O_RDWR | os.O_NONBLOCK)
  try:
    os.write(uhid_fd, build_uhid_create2("Pro Controller", dummy_mac, SWITCH_PRO_057E_2009_RDESC, 0x057E, 0x2009))
    neutral_report = bytes.fromhex("3F0000080080008000800080")
    cfg = {**bt_gamepad.DEFAULT_CONFIG, "preferred_mac": dummy_mac}
    sample = {}
    reader = bt_gamepad.UniversalGamepad()
    try:
      deadline = time.monotonic() + 1.5
      while time.monotonic() < deadline:
        with suppress(OSError):
          os.write(uhid_fd, build_uhid_input2(neutral_report))
        sample = reader.read(cfg)
        if sample.get("connected"):
          break
        time.sleep(0.1)
    finally:
      reader.close()
    print(f"self_test sample={sample}", flush=True)
    ok = (
      bool(sample.get("connected"))
      and sample.get("profile") == "switch_pro_gamepad_hid"
      and abs(float(sample.get("steer_norm", 1.0))) < 1e-6
    )
    if not ok:
      print("SELF_TEST FAILED", flush=True)
      return 1
    print("SELF_TEST PASSED", flush=True)
    return 0
  finally:
    with suppress(OSError):
      os.write(uhid_fd, build_uhid_destroy())
    with suppress(OSError):
      os.close(uhid_fd)


def main(argv=None) -> int:
  parser = argparse.ArgumentParser(description="Direct L2CAP -> /dev/uhid bridge for Switch Pro gamepads")
  parser.add_argument("--mac", default="", help="Target Bluetooth MAC address")
  parser.add_argument("--name", default="Pro Controller", help="Device name")
  parser.add_argument("--stop", action="store_true", help="Stop any running bridge")
  parser.add_argument("--self-test", action="store_true", help="Verify /dev/uhid descriptor and bt_gamepad parsing")
  args = parser.parse_args(argv)

  if args.stop:
    stop_existing_bridge()
    return 0
  if args.self_test:
    return run_self_test()
  if not args.mac:
    parser.error("--mac is required")
  return connect_and_serve(args.mac, name=args.name)


if __name__ == "__main__":
  sys.exit(main())
