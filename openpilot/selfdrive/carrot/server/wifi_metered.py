#!/usr/bin/env python3
"""Manage per-SSID Wi-Fi metered mode (connection.metered) and GsmMetered for data-overage prevention."""

from __future__ import annotations

import os
import re
import subprocess
import time

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_PARAMS_DIR = os.environ.get("OPENPILOT_PARAMS_DIR", "/data/params/d")
VALID_WIFI_MODES = ("normal", "metered", "local_only")


def _split_terse(line: str) -> list[str]:
  parts: list[str] = []
  buf: list[str] = []
  escaped = False
  for ch in line:
    if escaped:
      buf.append(ch)
      escaped = False
    elif ch == "\\":
      escaped = True
    elif ch == ":":
      parts.append("".join(buf))
      buf = []
    else:
      buf.append(ch)
  if escaped:
    buf.append("\\")
  parts.append("".join(buf))
  return parts


def _sudo_cmd(*args: str) -> list[str]:
  if hasattr(os, "geteuid") and os.geteuid() == 0:
    return list(args)
  return ["sudo", "-n", *args]


def _run(cmd: list[str], timeout: float = 8.0) -> subprocess.CompletedProcess[str]:
  return subprocess.run(
    cmd,
    stdin=subprocess.DEVNULL,
    capture_output=True,
    text=True,
    timeout=timeout,
    check=False,
  )


def _read_param_bool(key: str, default: bool = False) -> bool:
  path = os.path.join(_PARAMS_DIR, key)
  try:
    with open(path, "r", encoding="utf-8") as f:
      raw = f.read().strip()
    if raw in ("1", "true", "True"):
      return True
    if raw in ("0", "false", "False"):
      return False
  except OSError:
    pass
  return default


def _write_param_bool(key: str, value: bool) -> None:
  os.makedirs(_PARAMS_DIR, exist_ok=True)
  path = os.path.join(_PARAMS_DIR, key)
  tmp = f"{path}.tmp.{os.getpid()}"
  with open(tmp, "w", encoding="utf-8") as f:
    f.write("1" if value else "0")
  os.replace(tmp, path)


def _read_profile_details(uuid: str) -> dict | None:
  res = _run(_sudo_cmd(
    "nmcli", "-t", "-f",
    "802-11-wireless.mode,802-11-wireless.ssid,connection.metered,"
    "ipv4.never-default,ipv4.ignore-auto-dns,ipv6.never-default,ipv6.ignore-auto-dns,"
    "connection.autoconnect",
    "connection", "show", "uuid", uuid,
  ))
  if res.returncode != 0:
    return None
  kv: dict[str, str] = {}
  for raw in (res.stdout or "").splitlines():
    cols = _split_terse(raw)
    if len(cols) >= 2:
      kv[cols[0]] = ":".join(cols[1:])
  return kv


def _read_network_summary() -> tuple[list[str], bool, str, str]:
  default_routes: list[str] = []
  r4 = _run(["ip", "-4", "route", "show", "default"], timeout=4.0)
  if r4.returncode == 0:
    default_routes.extend(line.strip() for line in (r4.stdout or "").splitlines() if line.strip())
  r6 = _run(["ip", "-6", "route", "show", "default"], timeout=4.0)
  if r6.returncode == 0:
    default_routes.extend(line.strip() for line in (r6.stdout or "").splitlines() if line.strip())

  ppp0_up = False
  ppp0_ip = ""
  rp = _run(["ip", "-4", "-brief", "addr", "show", "ppp0"], timeout=4.0)
  if rp.returncode == 0:
    tokens = (rp.stdout or "").strip().split()
    if len(tokens) >= 3:
      ppp0_up = True
      ppp0_ip = tokens[2].split("/")[0]

  wlan0_ip = ""
  rw = _run(["ip", "-4", "-brief", "addr", "show", "wlan0"], timeout=4.0)
  if rw.returncode == 0:
    tokens = (rw.stdout or "").strip().split()
    if len(tokens) >= 3 and tokens[1] == "UP":
      wlan0_ip = tokens[2].split("/")[0]

  return default_routes, ppp0_up, ppp0_ip, wlan0_ip


def list_profiles() -> list[dict]:
  res = _run(_sudo_cmd("nmcli", "-t", "-f", "UUID,NAME,TYPE,DEVICE", "connection", "show"))
  if res.returncode != 0:
    raise RuntimeError((res.stderr or res.stdout or "nmcli 조회 실패").strip()[:200])

  profiles: list[dict] = []
  for raw in (res.stdout or "").splitlines():
    cols = _split_terse(raw)
    if len(cols) < 4:
      continue
    uuid, name, ctype, device = cols[0], cols[1], cols[2], cols[3]
    if ctype != "802-11-wireless" or not _UUID_RE.match(uuid):
      continue
    details = _read_profile_details(uuid)
    if not details:
      continue
    mode_ap = details.get("802-11-wireless.mode", "").strip().lower()
    if mode_ap == "ap":
      continue
    ssid = details.get("802-11-wireless.ssid", "").strip() or name
    raw_metered = details.get("connection.metered", "unknown").strip().lower()
    v4_nd = details.get("ipv4.never-default", "").strip().lower() == "yes"
    v4_dns = details.get("ipv4.ignore-auto-dns", "").strip().lower() == "yes"
    v6_nd = details.get("ipv6.never-default", "").strip().lower() == "yes"
    v6_dns = details.get("ipv6.ignore-auto-dns", "").strip().lower() == "yes"
    autoconnect = details.get("connection.autoconnect", "").strip().lower() == "yes"
    is_local_only = bool(v4_nd and v6_nd)
    is_metered = raw_metered == "yes"
    policy_mode = "local_only" if is_local_only else ("metered" if is_metered else "normal")
    profiles.append({
      "uuid": uuid,
      "name": name,
      "ssid": ssid,
      "device": device,
      "active": bool(device),
      "autoconnect": autoconnect,
      "metered_mode": raw_metered,
      "metered": is_metered,
      "local_only": is_local_only,
      "ipv4_never_default": v4_nd,
      "ipv4_ignore_auto_dns": v4_dns,
      "ipv6_never_default": v6_nd,
      "ipv6_ignore_auto_dns": v6_dns,
      "mode": policy_mode,
    })

  mode_rank = {"local_only": 0, "metered": 1, "normal": 2}
  profiles.sort(key=lambda p: (not p["active"], mode_rank[p["mode"]], p["ssid"].lower()))
  return profiles


def get_state() -> dict:
  profiles = list_profiles()
  default_routes, ppp0_up, ppp0_ip, wlan0_ip = _read_network_summary()
  return {
    "profiles": profiles,
    "default_routes": default_routes,
    "gsm_metered": _read_param_bool("GsmMetered", True),
    "network_metered": _read_param_bool("NetworkMetered", False),
    "ppp0_up": ppp0_up,
    "ppp0_ip": ppp0_ip,
    "wlan0_ip": wlan0_ip,
    "server_ts": round(time.time(), 3),
  }


def set_gsm_metered(metered: bool) -> tuple[bool, str, dict]:
  _write_param_bool("GsmMetered", bool(metered))
  state = get_state()
  label = "켜짐(대용량 차단)" if metered else "꺼짐(제한 없음)"
  return True, f"LTE(SIM) 과금 방지 → {label}", state


def set_wifi_mode(uuid: str, mode: str) -> tuple[bool, str, dict]:
  clean_uuid = str(uuid or "").strip()
  clean_mode = str(mode or "").strip().lower()
  if not _UUID_RE.match(clean_uuid):
    return False, "유효하지 않은 Wi-Fi 프로필 UUID입니다.", get_state()
  if clean_mode not in VALID_WIFI_MODES:
    return False, "허용되지 않는 모드입니다 (normal / metered / local_only).", get_state()

  target = None
  for p in list_profiles():
    if p["uuid"].lower() == clean_uuid.lower():
      target = p
      break
  if target is None:
    return False, "대상 Wi-Fi 프로필을 찾지 못했습니다 (AP/시스템 연결은 제외).", get_state()

  nm_metered = "yes" if clean_mode in ("metered", "local_only") else "unknown"
  nm_block = "yes" if clean_mode == "local_only" else "no"
  mod = _run(_sudo_cmd(
    "nmcli", "connection", "modify", "uuid", target["uuid"],
    "connection.metered", nm_metered,
    "ipv4.never-default", nm_block,
    "ipv4.ignore-auto-dns", nm_block,
    "ipv6.never-default", nm_block,
    "ipv6.ignore-auto-dns", nm_block,
  ), timeout=10.0)
  if mod.returncode != 0:
    msg = (mod.stderr or mod.stdout or f"exit={mod.returncode}").strip()[:200]
    return False, f"설정 변경 실패: {msg}", get_state()

  applied_note = "다음 연결 시 자동 반영"
  if target["active"] and target["device"]:
    reapply = _run(_sudo_cmd("nmcli", "device", "reapply", target["device"]), timeout=10.0)
    if reapply.returncode == 0:
      applied_note = f"{target['device']} 즉시 적용"
    else:
      applied_note = "저장 완료 (재연결 시 적용)"

  state = get_state()
  updated = next((p for p in state["profiles"] if p["uuid"].lower() == clean_uuid.lower()), None)
  if updated is None or updated["mode"] != clean_mode:
    return False, "설정 저장 후 상태 검증에 실패했습니다.", state

  labels = {
    "normal": "일반(무제한)",
    "metered": "과금 방지(종량제)",
    "local_only": "과금 방지 + 외부망 차단",
  }
  return True, f"'{target['ssid']}' → {labels[clean_mode]} ({applied_note})", state


def set_wifi_metered(uuid: str, metered: bool) -> tuple[bool, str, dict]:
  return set_wifi_mode(uuid, "metered" if metered else "normal")
