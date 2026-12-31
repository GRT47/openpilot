import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import admin_server  # noqa: E402


class TestJetsonAdminServer(unittest.TestCase):
  def setUp(self):
    self._tmp = tempfile.TemporaryDirectory()
    self.tmp = Path(self._tmp.name)
    self.state_dir = self.tmp / "state"
    self.sysroot = self.tmp / "sysroot"
    (self.sysroot / "proc").mkdir(parents=True)
    (self.sysroot / "etc" / "systemd" / "system").mkdir(parents=True)
    (self.sysroot / "opt" / "carrot-jetlink" / "current").mkdir(parents=True)
    (self.sysroot / "opt" / "carrot-jetlink" / "current" / "release.json").write_text(
      json.dumps({"source_commit": "aaa111222333"}), encoding="utf-8"
    )
    (self.sysroot / "proc" / "mounts").write_text("/dev/mmcblk0p1 / ext4 ro,relatime 0 0\n", encoding="utf-8")
    (self.sysroot / "proc" / "uptime").write_text("42.5 100.0\n", encoding="utf-8")
    (self.sysroot / "etc" / "nv_tegra_release").write_text("# R36 (release), REVISION: 4.7\n", encoding="utf-8")
    (self.sysroot / "etc" / "carrot-jetlink-protected.json").write_text('{"format":2}\n', encoding="utf-8")

    self.patches = [
      mock.patch.object(admin_server, "_DATA_ROOT", self.state_dir),
      mock.patch.object(admin_server, "_ROOT_FS", self.sysroot),
      mock.patch.object(admin_server, "_run", return_value=None),
    ]
    for p in self.patches:
      p.start()

    self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), admin_server.JetsonAdminHandler)
    self.port = self.httpd.server_address[1]
    self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
    self.thread.start()

  def tearDown(self):
    self.httpd.shutdown()
    self.httpd.server_close()
    for p in reversed(self.patches):
      p.stop()
    self._tmp.cleanup()

  def _req(self, method: str, path: str, body: dict | None = None, headers: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
    hdrs = dict(headers or {})
    data = None
    if body is not None:
      data = json.dumps(body).encode("utf-8")
      hdrs["Content-Type"] = "application/json"
    conn.request(method, path, body=data, headers=hdrs)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8")
    conn.close()
    return resp.status, raw

  def test_health_and_html_serve(self):
    code, raw = self._req("GET", "/api/health")
    self.assertEqual(code, 200)
    self.assertEqual(json.loads(raw)["port"], 7011)

    code, html = self._req("GET", "/")
    self.assertEqual(code, 200)
    self.assertIn("Jetson Admin", html)
    self.assertIn("쿨링팬", html)

  def test_external_request_requires_bearer_while_lan_token_blocked_externally(self):
    # Loopback is intentionally NOT in _LAN_BYPASS_NETS (same rule as GRT Config).
    code, _ = self._req("GET", "/api/status")
    self.assertEqual(code, 401)
    code, _ = self._req("GET", "/api/token")
    self.assertEqual(code, 403)

    tok = admin_server._ensure_api_token()
    code, raw = self._req("GET", "/api/status", headers={"Authorization": f"Bearer {tok}"})
    self.assertEqual(code, 200)
    data = json.loads(raw)
    self.assertFalse(data["fan_control_enabled"])
    opt_ids = [o["id"] for o in data["optimizations"]]
    self.assertNotIn("fan", opt_ids)
    self.assertNotIn("pwm_fan", opt_ids)
    self.assertEqual(opt_ids, ["utmp_delay", "fast_boot", "power_setup"])

  def test_protected_readonly_blocks_apply_and_logs_audit(self):
    tok = admin_server._ensure_api_token()
    code, raw = self._req(
      "POST",
      "/api/optimizations/apply",
      body={"id": "utmp_delay"},
      headers={"Authorization": f"Bearer {tok}"},
    )
    self.assertEqual(code, 409)
    self.assertEqual(json.loads(raw)["code"], "blocked_read_only")

    code, logs_raw = self._req("GET", "/api/logs", headers={"Authorization": f"Bearer {tok}"})
    self.assertEqual(code, 200)
    events = [e["event"] for e in json.loads(logs_raw)["audit"]]
    self.assertIn("opt_blocked_ro", events)

  def test_baseline_and_release_drift_detection(self):
    tok = admin_server._ensure_api_token()
    code, _ = self._req("POST", "/api/baseline/save", body={}, headers={"Authorization": f"Bearer {tok}"})
    self.assertEqual(code, 200)

    # Same release -> no drift
    _, raw1 = self._req("GET", "/api/optimizations", headers={"Authorization": f"Bearer {tok}"})
    self.assertFalse(json.loads(raw1)["drift"]["release_changed"])

    # Simulate signed runtime update changing release metadata
    (self.sysroot / "opt" / "carrot-jetlink" / "current" / "release.json").write_text(
      json.dumps({"source_commit": "bbb444555666"}), encoding="utf-8"
    )
    _, raw2 = self._req("GET", "/api/optimizations", headers={"Authorization": f"Bearer {tok}"})
    drift = json.loads(raw2)["drift"]
    self.assertTrue(drift["has_baseline"])
    self.assertTrue(drift["release_changed"])
    self.assertEqual(drift["baseline_release"], "aaa111222333")
    self.assertEqual(drift["current_release"], "bbb444555666")

  def test_thermal_none_read_does_not_crash_status(self):
    tdir = self.sysroot / "sys" / "class" / "thermal"
    (tdir / "thermal_zone0").mkdir(parents=True)
    (tdir / "thermal_zone0" / "type").write_bytes(b"cpu-thermal\n")
    (tdir / "thermal_zone0" / "temp").write_bytes(b"61500\n")
    (tdir / "thermal_zone1").mkdir(parents=True)
    (tdir / "thermal_zone1" / "type").write_bytes(b"cv0-thermal\n")
    (tdir / "thermal_zone1" / "temp").write_bytes(b"0\n")

    orig_read_bytes = Path.read_bytes

    def fake_read_bytes(path_obj: Path):
      if path_obj.parent.name == "thermal_zone1" and path_obj.name == "temp":
        return None
      return orig_read_bytes(path_obj)

    tok = admin_server._ensure_api_token()
    with mock.patch.object(Path, "read_bytes", fake_read_bytes):
      code, raw = self._req("GET", "/api/status", headers={"Authorization": f"Bearer {tok}"})
    self.assertEqual(code, 200)
    thermals = json.loads(raw)["hardware"]["thermals"]
    self.assertEqual(thermals, [{"name": "cpu-thermal", "temp_c": 61.5}])


if __name__ == "__main__":
  unittest.main()
