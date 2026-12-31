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
    ]
    for p in self.patches:
      p.start()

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


if __name__ == "__main__":
  unittest.main()
