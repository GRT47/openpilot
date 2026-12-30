#!/usr/bin/env python3
"""Manage static Tailscale installation under /data/tailscale for GRT Config."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.request

_PKGS_JSON_URL = "https://pkgs.tailscale.com/stable/?mode=json"
_PKGS_BASE_URL = "https://pkgs.tailscale.com/stable/"
_TARBALL_RE = re.compile(r"^tailscale_[0-9]+\.[0-9]+\.[0-9]+_(arm64|amd64|arm)\.tgz$")
_HOSTNAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9-]{0,62}$")
_AUTH_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{12,256}$")
_AUTH_URL_RE = re.compile(r"https://login\.tailscale\.com/a/[A-Za-z0-9]+")
_FUNNEL_APPROVAL_RE = re.compile(r"https://login\.tailscale\.com/[A-Za-z0-9/?=&._-]+")
_SHA256_RE = re.compile(r"([0-9a-fA-F]{64})")


def _detect_ts_arch() -> str:
  machine = platform.machine().lower()
  if machine in ("aarch64", "arm64"):
    return "arm64"
  if machine in ("x86_64", "amd64"):
    return "amd64"
  if machine.startswith("armv"):
    return "arm"
  raise RuntimeError(f"지원하지 않는 CPU 아키텍처입니다: {machine}")


def _validate_hostname(raw: object) -> str:
  if raw is None:
    return ""
  s = str(raw).strip()
  if not s:
    return ""
  if not _HOSTNAME_RE.match(s):
    raise ValueError("호스트명은 영문/숫자/하이픈(-)만 1~63자로 입력해 주세요.")
  return s


def _validate_auth_key(raw: object) -> str:
  if raw is None:
    return ""
  s = str(raw).strip()
  if not s:
    return ""
  if not _AUTH_KEY_RE.match(s):
    raise ValueError("Auth Key 형식이 올바르지 않습니다 (공백 없이 12~256자).")
  return s


def _safe_extract_tailscale_binaries(tgz_path: str, dest_dir: str) -> None:
  found: dict[str, str] = {}
  with tempfile.TemporaryDirectory(prefix="ts_extract_") as tmp_dir:
    with tarfile.open(tgz_path, "r:gz") as tf:
      for member in tf.getmembers():
        if not member.isfile():
          continue
        base = os.path.basename(member.name)
        if base not in ("tailscale", "tailscaled"):
          continue
        # Only accept top-level "<pkg_dir>/tailscale(d)" entries.
        parts = [p for p in member.name.split("/") if p]
        if len(parts) != 2 or ".." in parts:
          continue
        src = tf.extractfile(member)
        if src is None:
          continue
        out_path = os.path.join(tmp_dir, base)
        with src, open(out_path, "wb") as dst:
          shutil.copyfileobj(src, dst)
        os.chmod(out_path, 0o755)
        found[base] = out_path
    if set(found.keys()) != {"tailscale", "tailscaled"}:
      raise RuntimeError("아카이브에서 tailscale / tailscaled 바이너리를 찾지 못했습니다.")
    os.makedirs(dest_dir, mode=0o755, exist_ok=True)
    for name, src_path in found.items():
      target = os.path.join(dest_dir, name)
      staged = f"{target}.tmp.{os.getpid()}"
      shutil.copy2(src_path, staged)
      os.chmod(staged, 0o755)
      os.replace(staged, target)


def _sha256_file(path: str) -> str:
  h = hashlib.sha256()
  with open(path, "rb") as f:
    for chunk in iter(lambda: f.read(1024 * 1024), b""):
      h.update(chunk)
  return h.hexdigest().lower()


class TailscaleManager:
  def __init__(self, base_dir: str | None = None) -> None:
    self.base_dir = base_dir or os.environ.get("CARROT_TAILSCALE_DIR", "/data/tailscale")
    self.bin_dir = os.path.join(self.base_dir, "bin")
    self.state_dir = os.path.join(self.base_dir, "state")
    self.tailscale_bin = os.path.join(self.bin_dir, "tailscale")
    self.tailscaled_bin = os.path.join(self.bin_dir, "tailscaled")
    self.state_file = os.path.join(self.state_dir, "tailscaled.state")
    self.socket_path = os.path.join(self.base_dir, "tailscaled.sock")
    self.enabled_flag = os.path.join(self.base_dir, "enabled")
    self.log_path = os.environ.get("CARROT_TAILSCALE_LOG", "/tmp/carrot_tailscaled.log")

    self._lock = threading.Lock()
    self._busy = False
    self._action: str | None = None
    self._message = ""
    self._error = ""
    self._auth_url = ""
    self._funnel_approval_url = ""
    self._progress = 0
    self._progress_detail = ""
    self._version_cache = ""

  def _is_installed(self) -> bool:
    return (
      os.path.isfile(self.tailscale_bin)
      and os.access(self.tailscale_bin, os.X_OK)
      and os.path.isfile(self.tailscaled_bin)
      and os.access(self.tailscaled_bin, os.X_OK)
    )

  def _sudo_cmd(self, *args: str) -> list[str]:
    if os.geteuid() == 0:
      return list(args)
    return ["sudo", "-n", *args]

  def _run_cli(self, *args: str, timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    cmd = self._sudo_cmd(self.tailscale_bin, f"--socket={self.socket_path}", *args)
    return subprocess.run(
      cmd,
      stdin=subprocess.DEVNULL,
      capture_output=True,
      text=True,
      timeout=timeout,
      check=False,
    )

  def _daemon_alive(self) -> bool:
    if not os.path.exists(self.socket_path):
      return False
    res = self._run_cli("status", "--json", timeout=4.0)
    return res.returncode == 0 or ("BackendState" in (res.stdout or ""))

  def _get_version(self) -> str:
    if not self._is_installed():
      self._version_cache = ""
      return ""
    if self._version_cache:
      return self._version_cache
    try:
      res = subprocess.run(
        [self.tailscale_bin, "version"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=3.0,
        check=False,
      )
      first = (res.stdout or "").splitlines()
      if res.returncode == 0 and first:
        self._version_cache = first[0].strip()
    except Exception:
      pass
    return self._version_cache

  def _set_state(
    self,
    *,
    busy: bool | None = None,
    action: str | None = None,
    message: str | None = None,
    error: str | None = None,
    auth_url: str | None = None,
    progress: int | None = None,
    progress_detail: str | None = None,
  ) -> None:
    with self._lock:
      if busy is not None:
        self._busy = busy
      if action is not None or busy is False:
        self._action = action
      if message is not None:
        self._message = message
      if error is not None:
        self._error = error
      if auth_url is not None:
        self._auth_url = auth_url
      if progress is not None:
        self._progress = max(0, min(100, int(progress)))
      if progress_detail is not None:
        self._progress_detail = progress_detail

  def _try_begin(self, action: str, message: str) -> bool:
    with self._lock:
      if self._busy:
        return False
      self._busy = True
      self._action = action
      self._message = message
      self._error = ""
      self._progress = 0
      self._progress_detail = ""
      return True

  def _start_daemon_sync(self) -> None:
    if self._daemon_alive():
      return
    os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
    # Remove stale socket file if no daemon responds.
    if os.path.exists(self.socket_path):
      try:
        self._sudo_cmd_run("rm", "-f", self.socket_path)
      except Exception:
        pass
    cmd = self._sudo_cmd(
      self.tailscaled_bin,
      f"--state={self.state_file}",
      f"--statedir={self.state_dir}",
      f"--socket={self.socket_path}",
      "--port=41641",
    )
    with open(self.log_path, "ab") as log_file:
      subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=log_file,
        stderr=log_file,
        start_new_session=True,
        close_fds=True,
      )
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
      if self._daemon_alive():
        return
      time.sleep(0.3)
    raise RuntimeError("tailscaled 시작에 실패했습니다. /tmp/carrot_tailscaled.log를 확인해 주세요.")

  def _sudo_cmd_run(self, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
      self._sudo_cmd(*args),
      stdin=subprocess.DEVNULL,
      capture_output=True,
      text=True,
      timeout=5.0,
      check=False,
    )

  def _install_worker(self) -> None:
    try:
      arch = _detect_ts_arch()
      self._set_state(progress=3, progress_detail="버전 메타데이터 요청", message="공식 Tailscale 최신 버전 정보를 조회하는 중...")
      with urllib.request.urlopen(_PKGS_JSON_URL, timeout=15) as resp:
        meta = json.loads(resp.read().decode("utf-8"))
      tarball = str((meta.get("Tarballs") or {}).get(arch, ""))
      if not _TARBALL_RE.match(tarball):
        raise RuntimeError(f"예상하지 못한 패키지 파일명입니다: {tarball}")
      tgz_url = f"{_PKGS_BASE_URL}{tarball}"
      sha_url = f"{tgz_url}.sha256"

      with tempfile.TemporaryDirectory(prefix="ts_dl_") as tmp_dir:
        self._set_state(progress=8, progress_detail=tarball, message=f"{tarball} 체크섬 확인 중...")
        with urllib.request.urlopen(sha_url, timeout=15) as resp:
          sha_text = resp.read().decode("utf-8").strip()
        m_sha = _SHA256_RE.search(sha_text)
        if not m_sha:
          raise RuntimeError("공식 SHA-256 체크섬을 읽지 못했습니다.")
        expected_sha = m_sha.group(1).lower()

        tgz_path = os.path.join(tmp_dir, tarball)
        self._set_state(progress=10, progress_detail="다운로드 시작", message=f"{tarball} 다운로드 중...")
        with urllib.request.urlopen(tgz_url, timeout=120) as resp, open(tgz_path, "wb") as out:
          total_hdr = resp.headers.get("Content-Length")
          total_bytes = int(total_hdr) if total_hdr and total_hdr.isdigit() else 0
          downloaded = 0
          last_update = 0.0
          while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
              break
            out.write(chunk)
            downloaded += len(chunk)
            now = time.monotonic()
            if now - last_update >= 0.12 or (total_bytes and downloaded >= total_bytes):
              last_update = now
              dl_mb = downloaded / (1024 * 1024)
              if total_bytes > 0:
                tot_mb = total_bytes / (1024 * 1024)
                pct = 10 + int(min(1.0, downloaded / total_bytes) * 70)
                detail = f"{dl_mb:.1f} MB / {tot_mb:.1f} MB"
              else:
                pct = min(78, 10 + int(dl_mb * 2))
                detail = f"{dl_mb:.1f} MB 수신"
              self._set_state(progress=pct, progress_detail=detail)

        self._set_state(progress=82, progress_detail="무결성 검사 중", message="SHA-256 체크섬 검증 중...")
        actual_sha = _sha256_file(tgz_path)
        if actual_sha != expected_sha:
          raise RuntimeError("SHA-256 체크섬 불일치로 설치를 중단했습니다.")

        self._set_state(progress=88, progress_detail="/data/tailscale/bin", message="/data/tailscale/bin 에 압축 해제 및 설치 중...")
        os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        _safe_extract_tailscale_binaries(tgz_path, self.bin_dir)

      self._version_cache = ""
      self._set_state(progress=95, progress_detail="데몬 기동 대기", message="tailscaled 데몬을 시작하는 중...")
      self._start_daemon_sync()
      ver = self._get_version()
      self._set_state(
        busy=False,
        action=None,
        progress=100,
        progress_detail=f"버전 {ver}" if ver else "완료",
        message=f"Tailscale {ver or ''} 설치 완료. 이제 연결/로그인을 진행해 주세요.".strip(),
        error="",
      )
    except Exception as exc:
      self._set_state(busy=False, action=None, progress=0, progress_detail="", error=f"설치 실패: {exc}", message="")

  def start_install(self) -> tuple[bool, str]:
    if not self._try_begin("install", "Tailscale 설치 준비 중..."):
      return False, "다른 Tailscale 작업이 진행 중입니다."
    threading.Thread(target=self._install_worker, daemon=True).start()
    return True, "설치를 시작했습니다."

  def _up_worker(self, auth_key: str, hostname: str, accept_routes: bool, enable_ssh: bool) -> None:
    key_file_path: str | None = None
    try:
      if not self._is_installed():
        raise RuntimeError("Tailscale이 설치되어 있지 않습니다. 먼저 설치해 주세요.")
      self._set_state(message="tailscaled 데몬 상태 확인 중...", auth_url="")
      self._start_daemon_sync()

      cmd = self._sudo_cmd(self.tailscale_bin, f"--socket={self.socket_path}", "up", "--timeout=20s")
      if hostname:
        cmd.append(f"--hostname={hostname}")
      cmd.append(f"--accept-routes={'true' if accept_routes else 'false'}")
      cmd.append(f"--ssh={'true' if enable_ssh else 'false'}")

      if auth_key:
        fd, key_file_path = tempfile.mkstemp(prefix="ts_key_")
        try:
          os.fchmod(fd, 0o600)
          with os.fdopen(fd, "w", encoding="utf-8") as kf:
            kf.write(auth_key)
        except Exception:
          if os.path.exists(key_file_path):
            os.unlink(key_file_path)
          raise
        cmd.append(f"--auth-key=file:{key_file_path}")
        self._set_state(message="Auth Key로 Tailscale에 연결하는 중...")
      else:
        self._set_state(message="Tailscale 로그인 링크를 요청하는 중...")

      proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
      )
      output_lines: list[str] = []
      found_url = ""
      assert proc.stdout is not None
      for line in proc.stdout:
        clean = line.strip()
        if clean:
          output_lines.append(clean)
        m = _AUTH_URL_RE.search(clean)
        if m and not found_url:
          found_url = m.group(0)
          self._set_state(
            busy=False,
            action=None,
            auth_url=found_url,
            message="아래 로그인 링크를 열어 기기를 승인해 주세요.",
            error="",
          )
      rc = proc.wait(timeout=30)

      if found_url:
        # Process may exit right after login succeeds or on --timeout.
        status_now = self._read_backend_status()
        if status_now.get("backend_state") == "Running":
          self._write_enabled_flag(True)
          self._set_state(busy=False, action=None, auth_url="", message="Tailscale 연결이 완료되었습니다.", error="")
        return

      if rc != 0:
        tail = " / ".join(output_lines[-3:]) if output_lines else f"exit={rc}"
        # Never echo any key material.
        if auth_key:
          tail = tail.replace(auth_key, "[REDACTED]")
        raise RuntimeError(tail[:280])

      self._write_enabled_flag(True)
      self._set_state(busy=False, action=None, auth_url="", message="Tailscale 연결이 완료되었습니다.", error="")
    except Exception as exc:
      err = str(exc)
      if auth_key:
        err = err.replace(auth_key, "[REDACTED]")
      self._set_state(busy=False, action=None, error=f"연결 실패: {err}", message="")
    finally:
      if key_file_path and os.path.exists(key_file_path):
        try:
          os.unlink(key_file_path)
        except OSError:
          pass

  def start_up(self, body: dict) -> tuple[bool, str]:
    try:
      hostname = _validate_hostname(body.get("hostname"))
      auth_key = _validate_auth_key(body.get("auth_key"))
    except ValueError as exc:
      return False, str(exc)
    accept_routes = bool(body.get("accept_routes", False))
    enable_ssh = bool(body.get("ssh", False))
    if not self._try_begin("up", "Tailscale 연결 시작 중..."):
      return False, "다른 Tailscale 작업이 진행 중입니다."
    threading.Thread(
      target=self._up_worker,
      args=(auth_key, hostname, accept_routes, enable_ssh),
      daemon=True,
    ).start()
    return True, "연결 요청을 시작했습니다."

  def _write_enabled_flag(self, enabled: bool) -> None:
    try:
      if enabled:
        os.makedirs(self.base_dir, mode=0o755, exist_ok=True)
        with open(self.enabled_flag, "w", encoding="utf-8") as f:
          f.write("1\n")
      else:
        if os.path.exists(self.enabled_flag):
          os.unlink(self.enabled_flag)
    except OSError:
      pass

  def down(self) -> tuple[bool, str]:
    if not self._is_installed():
      return False, "Tailscale이 설치되어 있지 않습니다."
    if not self._daemon_alive():
      self._set_state(auth_url="", message="tailscaled가 이미 중지되어 있습니다.", error="")
      return True, "이미 중지되어 있습니다."
    res = self._run_cli("down", timeout=10.0)
    if res.returncode != 0:
      msg = (res.stderr or res.stdout or f"exit={res.returncode}").strip()[:200]
      self._set_state(error=f"연결 해제 실패: {msg}")
      return False, msg
    self._set_state(auth_url="", message="Tailscale 연결을 끊었습니다. (로그인 정보는 유지됨)", error="")
    return True, "연결을 끊었습니다."

  def logout(self) -> tuple[bool, str]:
    if not self._is_installed():
      return False, "Tailscale이 설치되어 있지 않습니다."
    self._write_enabled_flag(False)
    if not self._daemon_alive():
      self._set_state(auth_url="", message="로그아웃 상태입니다.", error="")
      return True, "로그아웃 상태입니다."
    res = self._run_cli("logout", timeout=15.0)
    if res.returncode != 0:
      msg = (res.stderr or res.stdout or f"exit={res.returncode}").strip()[:200]
      self._set_state(error=f"로그아웃 실패: {msg}")
      return False, msg
    self._set_state(auth_url="", message="Tailscale에서 로그아웃했습니다.", error="")
    return True, "로그아웃했습니다."

  def _read_funnel_status(self) -> dict:
    info = {
      "funnel_enabled": False,
      "funnel_url": "",
      "funnel_proxy": "",
    }
    if not self._is_installed() or not os.path.exists(self.socket_path):
      return info
    try:
      res = self._run_cli("funnel", "status", "--json", timeout=4.0)
      raw = (res.stdout or "").strip()
      data = json.loads(raw) if raw.startswith("{") else None
    except Exception:
      return info
    if not isinstance(data, dict):
      return info
    allow = data.get("AllowFunnel")
    web = data.get("Web")
    if not isinstance(allow, dict):
      return info
    for hostport, allowed in allow.items():
      if not allowed or not isinstance(hostport, str):
        continue
      proxy = ""
      if isinstance(web, dict):
        w_entry = web.get(hostport)
        if isinstance(w_entry, dict):
          handlers = w_entry.get("Handlers")
          if isinstance(handlers, dict):
            root_h = handlers.get("/")
            if isinstance(root_h, dict):
              proxy = str(root_h.get("Proxy") or "")
      host_clean = hostport[:-4] if hostport.endswith(":443") else hostport
      info["funnel_url"] = f"https://{host_clean}"
      info["funnel_proxy"] = proxy
      info["funnel_enabled"] = proxy.rstrip("/") in (
        "http://127.0.0.1:7001",
        "http://localhost:7001",
      ) or not proxy
      if info["funnel_enabled"]:
        break
    return info

  def set_funnel(self, enabled: bool) -> tuple[bool, str]:
    if not self._is_installed():
      return False, "Tailscale이 설치되어 있지 않습니다."
    if not self._daemon_alive():
      return False, "Tailscale이 실행 중이지 않습니다. 먼저 Tailscale을 연결해 주세요."
    if enabled:
      backend = self._read_backend_status()
      if backend["backend_state"] != "Running":
        return False, "먼저 Tailscale 로그인 및 연결을 완료해 주세요."
      try:
        res = self._run_cli("funnel", "--bg", "7001", timeout=15.0)
      except subprocess.TimeoutExpired:
        return False, "Funnel 설정 요청 시간이 초과되었습니다. 상태를 새로고침해 확인해 주세요."
      combined = f"{res.stdout or ''}\n{res.stderr or ''}"
      f_status = self._read_funnel_status()
      if f_status["funnel_enabled"]:
        with self._lock:
          self._funnel_approval_url = ""
        self._set_state(message="Tailscale Funnel이 켜졌습니다. (7001 포트)", error="")
        return True, "Tailscale Funnel을 켰습니다. (7001 포트)"
      m_url = _FUNNEL_APPROVAL_RE.search(combined)
      if m_url:
        approval_url = m_url.group(0).rstrip(".,);")
        with self._lock:
          self._funnel_approval_url = approval_url
        self._set_state(message="Tailscale 관리 콘솔에서 Funnel 승인이 필요합니다.", error="")
        return False, "Tailscale 관리 콘솔에서 Funnel 승인이 필요합니다. 승인 링크를 열어 주세요."
      msg = combined.strip()[:220] or f"exit={res.returncode}"
      self._set_state(error=f"Funnel 켜기 실패: {msg}")
      return False, f"Funnel 켜기 실패: {msg}"

    try:
      res = self._run_cli("funnel", "--https=443", "off", timeout=10.0)
    except subprocess.TimeoutExpired:
      return False, "Funnel 해제 요청 시간이 초과되었습니다."
    if res.returncode != 0:
      msg = (res.stderr or res.stdout or f"exit={res.returncode}").strip()[:200]
      self._set_state(error=f"Funnel 끄기 실패: {msg}")
      return False, f"Funnel 끄기 실패: {msg}"
    with self._lock:
      self._funnel_approval_url = ""
    self._set_state(message="Tailscale Funnel을 껐습니다.", error="")
    return True, "Tailscale Funnel을 껐습니다."

  def _read_backend_status(self) -> dict:
    info = {
      "running": False,
      "backend_state": "NotRunning",
      "auth_url": "",
      "tailscale_ips": [],
      "dns_name": "",
      "hostname": socket.gethostname(),
      "tailnet": "",
    }
    if not self._is_installed() or not os.path.exists(self.socket_path):
      return info
    try:
      res = self._run_cli("status", "--json", timeout=4.0)
      data = json.loads(res.stdout) if (res.stdout or "").strip().startswith("{") else None
    except Exception:
      return info
    if not isinstance(data, dict):
      return info

    info["running"] = True
    backend = str(data.get("BackendState") or "Unknown")
    info["backend_state"] = backend
    auth_url = str(data.get("AuthURL") or "")
    if auth_url and _AUTH_URL_RE.match(auth_url):
      info["auth_url"] = auth_url
    ips = data.get("TailscaleIPs")
    if isinstance(ips, list):
      info["tailscale_ips"] = [str(ip) for ip in ips if isinstance(ip, str)]
    self_node = data.get("Self")
    if isinstance(self_node, dict):
      dns = str(self_node.get("DNSName") or "").rstrip(".")
      if dns:
        info["dns_name"] = dns
      hn = str(self_node.get("HostName") or "").strip()
      if hn:
        info["hostname"] = hn
    cur_tailnet = data.get("CurrentTailnet")
    if isinstance(cur_tailnet, dict):
      info["tailnet"] = str(cur_tailnet.get("Name") or "")
    return info

  def get_status(self) -> dict:
    installed = self._is_installed()
    version = self._get_version() if installed else ""
    backend = self._read_backend_status() if installed else {
      "running": False,
      "backend_state": "NotInstalled",
      "auth_url": "",
      "tailscale_ips": [],
      "dns_name": "",
      "hostname": socket.gethostname(),
      "tailnet": "",
    }

    if backend["backend_state"] == "Running":
      self._write_enabled_flag(True)
      with self._lock:
        if self._auth_url:
          self._auth_url = ""

    funnel = self._read_funnel_status() if backend["backend_state"] == "Running" else {
      "funnel_enabled": False,
      "funnel_url": "",
      "funnel_proxy": "",
    }
    if funnel["funnel_enabled"]:
      with self._lock:
        if self._funnel_approval_url:
          self._funnel_approval_url = ""

    with self._lock:
      busy = self._busy
      action = self._action
      message = self._message
      error = self._error
      cached_auth_url = self._auth_url
      funnel_approval_url = self._funnel_approval_url
      progress = self._progress
      progress_detail = self._progress_detail

    auth_url = backend["auth_url"] or cached_auth_url
    if backend["backend_state"] == "Running":
      auth_url = ""

    return {
      "installed": installed,
      "install_dir": self.base_dir,
      "version": version,
      "running": backend["running"],
      "backend_state": backend["backend_state"],
      "auth_url": auth_url,
      "tailscale_ips": backend["tailscale_ips"],
      "dns_name": backend["dns_name"],
      "hostname": backend["hostname"],
      "tailnet": backend["tailnet"],
      "funnel_enabled": funnel["funnel_enabled"],
      "funnel_url": funnel["funnel_url"],
      "funnel_proxy": funnel["funnel_proxy"],
      "funnel_approval_url": funnel_approval_url,
      "busy": busy,
      "action": action,
      "message": message,
      "error": error,
      "progress": progress,
      "progress_detail": progress_detail,
      "auto_start": os.path.exists(self.enabled_flag),
      "server_ts": round(time.time(), 3),
    }
