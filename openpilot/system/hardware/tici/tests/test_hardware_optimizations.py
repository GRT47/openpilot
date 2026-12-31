import shlex
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openpilot.system.hardware.tici import hardware as tici_hw


class TestHardwareOptimizations(unittest.TestCase):
  def setUp(self):
    tici_hw._WIFI_METERED_CACHE.update({"key": None, "value": None})

  def test_build_sudo_batch_script_quotes_and_preserves_order(self):
    script = tici_hw._build_sudo_batch_script(
      [("1", "/sys/devices/system/cpu/cpu4/online"), ("performance", "/tmp/a b/c'd")],
      pre_cmds=["chmod a+w /dev/kmsg"],
      post_cmds=["chrt -f -p 1 123; taskset -pc 3 123"],
    )
    self.assertTrue(script.startswith("chmod a+w /dev/kmsg; "))
    self.assertIn("printf '%s' 1 > /sys/devices/system/cpu/cpu4/online", script)
    self.assertIn(shlex.quote("/tmp/a b/c'd"), script)
    self.assertLess(script.index("cpu4/online"), script.index("performance"))
    self.assertTrue(script.endswith("chrt -f -p 1 123; taskset -pc 3 123"))

  def test_sudo_batch_write_runs_single_sudo_preserving_tail_order(self):
    calls = []

    def fake_open(path, mode='r'):
      if path == "/first":
        return mock.MagicMock(__enter__=lambda s: mock.MagicMock(), __exit__=lambda *a: False)
      raise PermissionError(path)

    with mock.patch("builtins.open", side_effect=fake_open), \
         mock.patch.object(tici_hw.subprocess, "run", side_effect=lambda cmd, **kw: calls.append(cmd)):
      tici_hw._sudo_batch_write([("a", "/first"), ("1", "/second"), ("perf", "/third")])

    self.assertEqual(len(calls), 1)
    self.assertEqual(calls[0][:3], ["sudo", "sh", "-c"])
    script = calls[0][3]
    self.assertNotIn("/first", script)
    self.assertLess(script.index("/second"), script.index("/third"))

  def test_get_network_metered_caches_and_invalidates_on_change(self):
    with tempfile.TemporaryDirectory() as tmp:
      p = Path(tmp) / "wifi.nmconnection"
      p.write_text("[wifi]\nssid=HomeWiFi\n[connection]\nmetered=2\n", encoding="utf-8")
      read_calls = []

      def fake_sudo_read(path):
        read_calls.append(path)
        return Path(path).read_text(encoding="utf-8")

      hw = object.__new__(tici_hw.Tici)
      with mock.patch.object(tici_hw, "_NM_CONNECTION_DIRS", (tmp,)), \
           mock.patch.object(tici_hw, "wpa_supplicant_cmd", return_value={"ssid": "HomeWiFi"}), \
           mock.patch.object(tici_hw, "sudo_read", side_effect=fake_sudo_read):
        self.assertFalse(hw.get_network_metered(tici_hw.NetworkType.wifi))
        self.assertFalse(hw.get_network_metered(tici_hw.NetworkType.wifi))
        self.assertEqual(len(read_calls), 1)

        # Updating file size/content invalidates cache immediately.
        p.write_text("[wifi]\nssid=HomeWiFi\n[connection]\nmetered=1\n# modified\n", encoding="utf-8")
        self.assertTrue(hw.get_network_metered(tici_hw.NetworkType.wifi))
        self.assertEqual(len(read_calls), 2)

        # Third poll hits updated cache.
        self.assertTrue(hw.get_network_metered(tici_hw.NetworkType.wifi))
        self.assertEqual(len(read_calls), 2)

  def test_get_network_metered_caches_no_match_but_not_read_error(self):
    with tempfile.TemporaryDirectory() as tmp:
      p = Path(tmp) / "other.nmconnection"
      p.write_text("[wifi]\nssid=Other\n[connection]\nmetered=1\n", encoding="utf-8")
      read_calls = []
      hw = object.__new__(tici_hw.Tici)

      # Transient empty read on non-empty file must NOT poison the cache.
      with mock.patch.object(tici_hw, "_NM_CONNECTION_DIRS", (tmp,)), \
           mock.patch.object(tici_hw, "wpa_supplicant_cmd", return_value={"ssid": "HomeWiFi"}), \
           mock.patch.object(tici_hw, "sudo_read", side_effect=lambda path: (read_calls.append(path), "")[1]):
        self.assertFalse(hw.get_network_metered(tici_hw.NetworkType.wifi))
        self.assertIsNone(tici_hw._WIFI_METERED_CACHE["key"])

      # Successful read with no matching SSID caches the fallback cleanly.
      read_calls.clear()
      with mock.patch.object(tici_hw, "_NM_CONNECTION_DIRS", (tmp,)), \
           mock.patch.object(tici_hw, "wpa_supplicant_cmd", return_value={"ssid": "HomeWiFi"}), \
           mock.patch.object(tici_hw, "sudo_read", side_effect=lambda path: (read_calls.append(path), Path(path).read_text(encoding="utf-8"))[1]):
        self.assertFalse(hw.get_network_metered(tici_hw.NetworkType.wifi))
        self.assertFalse(hw.get_network_metered(tici_hw.NetworkType.wifi))
        self.assertEqual(len(read_calls), 1)

  def test_set_power_save_and_init_batch_sudo_calls(self):
    hw = object.__new__(tici_hw.Tici)
    hw.amplifier = None
    calls = []
    with mock.patch.object(tici_hw, "_sudo_batch_write", side_effect=lambda pairs, **kw: calls.append((pairs, kw))), \
         mock.patch.object(tici_hw, "get_irqs_for_action", return_value=["42"]), \
         mock.patch.object(tici_hw, "gpio_init"), \
         mock.patch.object(tici_hw, "gpio_set"), \
         mock.patch.object(tici_hw.subprocess, "check_output", return_value="777\n"):
      hw.initialize_hardware()
      hw.set_power_save(False)

    self.assertEqual(len(calls), 2)
    init_pairs, init_kw = calls[0]
    self.assertEqual(init_kw["pre_cmds"], ["chmod a+w /dev/kmsg"])
    self.assertEqual(init_kw["post_cmds"], ["chrt -f -p 1 777; taskset -pc 3 777"])
    self.assertIn(("f", "/proc/irq/default_smp_affinity"), init_pairs)
    self.assertIn(("Y", "/sys/kernel/debug/msm_vidc/disable_thermal_mitigation"), init_pairs)

    ps_pairs, _ = calls[1]
    self.assertIn(("1", "/sys/devices/system/cpu/cpu4/online"), ps_pairs)
    self.assertIn(("1689600", "/sys/devices/system/cpu/cpufreq/policy4/scaling_max_freq"), ps_pairs)
    # Camera IRQ pinning to Core 6 must remain intact.
    self.assertIn(("6", "/proc/irq/42/smp_affinity_list"), ps_pairs)
    self.assertIn(("7", "/proc/irq/42/smp_affinity_list"), ps_pairs)


if __name__ == "__main__":
  unittest.main()
