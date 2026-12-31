import base64
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import jetson_admin_bridge as bridge  # noqa: E402

_VALID_KEY_B64 = base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00 " + b"K" * 32).decode("ascii")


class TestJetsonAdminBridge(unittest.TestCase):
  def setUp(self):
    self._tmp = tempfile.TemporaryDirectory()
    self.tmp = Path(self._tmp.name)
    self.ssh_dir = self.tmp / "jetson_ssh"
    self.status_path = self.tmp / "carrot-jetlink.json"
    self.patches = [
      mock.patch.object(bridge, "_SSH_DIR", self.ssh_dir),
      mock.patch.object(bridge, "_JETLINK_STATUS_PATH", self.status_path),
      mock.patch.object(bridge, "_read_ip_neigh", return_value=[]),
    ]
    for p in self.patches:
      p.start()
    with bridge._AUTO_LOCK:
      bridge._AUTO_STATE.update({
        "phase": "idle",
        "last_check_at": 0.0,
        "last_deploy_at": 0.0,
        "last_ip": "",
        "last_error": "",
        "last_notice": "",
        "fail_count": 0,
        "next_retry_mono": 0.0,
        "last_ip_seen": "",
        "last_jetlink_state": "",
        "force_next": False,
      })

  def tearDown(self):
    for p in reversed(self.patches):
      p.stop()
    self._tmp.cleanup()

  def test_validate_public_key_and_ip(self):
    good = f"ssh-ed25519 {_VALID_KEY_B64} test@host"
    self.assertEqual(bridge.validate_public_key(good), good)
    for bad in ("", "command=\"x\" " + good, good + "\nextra", f"ssh-dss {_VALID_KEY_B64}"):
      with self.assertRaises(ValueError):
        bridge.validate_public_key(bad)

    self.assertEqual(bridge.validate_jetson_ip("192.168.1.14"), "192.168.1.14")
    self.assertEqual(bridge.validate_jetson_ip("100.69.1.2"), "100.69.1.2")
    for bad_ip in ("-oProxyCommand=x", "8.8.8.8", "127.0.0.1", "not-an-ip"):
      with self.assertRaises(ValueError):
        bridge.validate_jetson_ip(bad_ip)

  def test_setup_json_format_without_bom_and_no_private_key(self):
    pub = f"ssh-ed25519 {_VALID_KEY_B64} carrot"
    code, res = bridge.save_custom_public_key(pub)
    self.assertEqual(code, 200)
    self.assertTrue(res["custom"]["exists"])

    code, raw = bridge.build_setup_json_bytes("custom", hostname="carrot-jetson-01")
    self.assertEqual(code, 200)
    self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
    parsed = json.loads(raw.decode("utf-8"))
    self.assertEqual(parsed, {"ssh_public_keys": [pub], "hostname": "carrot-jetson-01"})

  def test_status_reads_nested_carrot_health_addresses(self):
    self.status_path.write_text(json.dumps({
      "state": "ready",
      "configured_transport": "usb",
      "transport": "usb",
      "model": "Light speed 2",
      "updated": 18.2,
      "peer": {
        "protocol": 2,
        "telemetry": {
          "carrot_health": {
            "temp_c": 61.1,
            "storage_mode": "protected",
            "addresses": [{"interface": "wlP1p1s0", "address": "192.168.1.14"}],
            "performance": {"power_setup": {"state": "ready", "updated": 59.5}},
          }
        },
      },
    }), encoding="utf-8")
    st = bridge.get_status(check_admin=False)
    self.assertTrue(st["ok"])
    self.assertTrue(st["fan_control_excluded"])
    self.assertEqual(st["primary_ip"], "192.168.1.14")
    self.assertEqual(st["jetlink"]["storage_mode"], "protected")
    self.assertEqual(st["jetlink"]["power_setup_state"], "ready")

  def test_deploy_tar_contains_expected_files(self):
    import io, tarfile
    blob = bridge._build_deploy_tar()
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r") as tf:
      names = sorted(tf.getnames())
    self.assertEqual(names, sorted(n for n, _ in bridge._DEPLOY_FILES))

  def _write_status(self, state="ready", ip="192.168.1.14"):
    addrs = [{"interface": "wlP1p1s0", "address": ip}] if ip else []
    self.status_path.write_text(json.dumps({
      "state": state,
      "peer": {"protocol": 2, "telemetry": {"carrot_health": {"addresses": addrs}}},
    }), encoding="utf-8")

  def _write_fake_key(self):
    self.ssh_dir.mkdir(parents=True, exist_ok=True)
    (self.ssh_dir / "id_jetson").write_text("dummy", encoding="utf-8")
    (self.ssh_dir / "id_jetson.pub").write_text(f"ssh-ed25519 {_VALID_KEY_B64} test\n", encoding="utf-8")

  def test_auto_deploy_waits_for_key_ip_and_respects_disable(self):
    self.assertTrue(bridge.is_auto_deploy_enabled())
    st = bridge.auto_deploy_step(now_mono=10.0, now_wall=100.0)
    self.assertEqual(st["phase"], "waiting_key")

    self._write_fake_key()
    self._write_status(ip="")
    st = bridge.auto_deploy_step(now_mono=20.0, now_wall=110.0)
    self.assertEqual(st["phase"], "waiting_ip")

    code, res = bridge.set_auto_deploy_enabled(False)
    self.assertEqual(code, 200)
    self.assertFalse(res["auto_deploy"]["enabled"])
    with mock.patch.object(bridge, "_probe_admin_http") as probe:
      st = bridge.auto_deploy_step(now_mono=30.0, now_wall=120.0)
      self.assertEqual(st["phase"], "disabled")
      probe.assert_not_called()

  def test_auto_deploy_skips_ssh_when_admin_already_running(self):
    self._write_fake_key()
    self._write_status()
    with mock.patch.object(bridge, "_probe_admin_http", return_value={"reachable": True, "http_status": 200}), \
         mock.patch.object(bridge, "_test_ssh_connection_unlocked") as ssh_test:
      st = bridge.auto_deploy_step(now_mono=10.0, now_wall=100.0)
      self.assertEqual(st["phase"], "running")
      ssh_test.assert_not_called()

  def test_auto_deploy_backoff_and_deploy_on_ssh_ready(self):
    self._write_fake_key()
    self._write_status()
    # 1) Permission denied enters waiting_ssh with 15s backoff.
    with mock.patch.object(bridge, "_probe_admin_http", return_value={"reachable": False, "http_status": 0}), \
         mock.patch.object(bridge, "_test_ssh_connection_unlocked", return_value=(200, {"ok": False, "connected": False, "error": "jetlink@192.168.1.14: Permission denied (publickey)."})) as ssh_test:
      st = bridge.auto_deploy_step(now_mono=10.0, now_wall=100.0)
      self.assertEqual(st["phase"], "waiting_ssh")
      self.assertIn("setup.json", st["last_error"])
      self.assertEqual(ssh_test.call_count, 1)

      # Inside backoff window: skips SSH probe.
      bridge.auto_deploy_step(now_mono=15.0, now_wall=105.0)
      self.assertEqual(ssh_test.call_count, 1)

    # 2) Trigger reset or reboot transition lets SSH proceed and auto-deploy.
    bridge.trigger_auto_deploy_now()
    with mock.patch.object(bridge, "_probe_admin_http", return_value={"reachable": False, "http_status": 0}), \
         mock.patch.object(bridge, "_test_ssh_connection_unlocked", return_value=(200, {"ok": True, "connected": True, "ip": "192.168.1.14"})) as ssh_test, \
         mock.patch.object(bridge, "_deploy_admin_to_jetson_unlocked", return_value=(200, {"ok": True, "ip": "192.168.1.14", "admin": {"reachable": True}})) as deploy:
      st = bridge.auto_deploy_step(now_mono=16.0, now_wall=106.0)
      self.assertEqual(ssh_test.call_count, 1)
      self.assertEqual(deploy.call_count, 1)
      self.assertEqual(st["phase"], "running")
      self.assertEqual(st["last_deploy_at"], 106.0)

  def test_discover_candidates_network_agnostic_mac_and_wljetson0(self):
    self._write_fake_key()
    self._write_status(ip="")
    neigh = [
      {"ip": "172.29.77.67", "iface": "wljetson0", "mac": "f0:68:e3:7e:b2:87", "state": "REACHABLE"},
      {"ip": "10.20.30.40", "iface": "wlan0", "mac": "f0:68:e3:7e:b2:87", "state": "DELAY"},
      {"ip": "10.20.30.1", "iface": "wlan0", "mac": "aa:bb:cc:dd:ee:ff", "state": "REACHABLE"},
    ]
    with mock.patch.object(bridge, "_read_ip_neigh", return_value=neigh):
      cands = bridge.discover_jetson_candidates()
    self.assertEqual([c["ip"] for c in cands], ["10.20.30.40", "172.29.77.67"])
    self.assertEqual([c["source"] for c in cands], ["neigh_mac", "wljetson0"])

    # Simulate switching to a different hotspot without wljetson0: persisted last_mac still matches.
    bridge.set_auto_deploy_enabled(False)
    bridge._save_auto_config(last_mac="f0:68:e3:7e:b2:87", last_ip="10.20.30.40")
    self.assertFalse(bridge.is_auto_deploy_enabled())
    hotspot_neigh = [
      {"ip": "192.168.43.88", "iface": "wlan0", "mac": "f0:68:e3:7e:b2:87", "state": "REACHABLE"},
    ]
    with mock.patch.object(bridge, "_read_ip_neigh", return_value=hotspot_neigh):
      cands2 = bridge.discover_jetson_candidates()
    self.assertEqual([c["ip"] for c in cands2], ["192.168.43.88"])
    self.assertEqual(cands2[0]["source"], "neigh_mac")

  def test_auto_deploy_falls_back_to_wljetson0_when_telemetry_empty(self):
    self._write_fake_key()
    self._write_status(ip="")
    neigh = [{"ip": "172.29.77.67", "iface": "wljetson0", "mac": "f0:68:e3:7e:b2:87", "state": "REACHABLE"}]
    with mock.patch.object(bridge, "_read_ip_neigh", return_value=neigh), \
         mock.patch.object(bridge, "_probe_admin_http", return_value={"reachable": False, "http_status": 0}), \
         mock.patch.object(bridge, "_test_ssh_connection_unlocked", return_value=(200, {"ok": True, "connected": True, "ip": "172.29.77.67"})), \
         mock.patch.object(bridge, "_deploy_admin_to_jetson_unlocked", return_value=(200, {"ok": True, "ip": "172.29.77.67", "admin": {"reachable": True}})) as deploy:
      st = bridge.auto_deploy_step(now_mono=10.0, now_wall=100.0)
    self.assertEqual(deploy.call_count, 1)
    deploy.assert_called_with("172.29.77.67")
    self.assertEqual(st["phase"], "running")
    self.assertEqual(st["last_ip"], "172.29.77.67")
    self.assertEqual(bridge._load_auto_config()["last_mac"], "f0:68:e3:7e:b2:87")

  def test_deploy_retries_health_probe_until_bound(self):
    self._write_fake_key()
    fake_proc = mock.Mock(returncode=0, stdout=b"ok", stderr=b"")
    probes = [
      {"reachable": False, "http_status": 0},
      {"reachable": True, "http_status": 200, "url": "http://172.29.77.67:7011/"},
    ]
    with mock.patch.object(bridge, "_run", return_value=fake_proc), \
         mock.patch.object(bridge, "_probe_admin_http", side_effect=probes) as probe_mock, \
         mock.patch.object(bridge.time, "sleep"):
      code, payload = bridge.deploy_admin_to_jetson("172.29.77.67")
    self.assertEqual(code, 200)
    self.assertTrue(payload["ok"])
    self.assertTrue(payload["admin"]["reachable"])
    self.assertEqual(probe_mock.call_count, 2)

  def test_proxy_allowlist_and_lan_only_token(self):
    code, _, _ = bridge.proxy_jetson_admin("GET", "/etc/passwd", is_direct_lan=True)
    self.assertEqual(code, 404)
    code, _, _ = bridge.proxy_jetson_admin("GET", "/api/token", is_direct_lan=False)
    self.assertEqual(code, 403)


if __name__ == "__main__":
  unittest.main()
