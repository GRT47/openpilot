"""Verify manager boot preimport filtering skips spawned and inactive optional services."""
import ast
from pathlib import Path
from types import SimpleNamespace as NS
import unittest

from openpilot.cereal import car


MANAGER_PATH = Path(__file__).resolve().parents[1] / "manager.py"


def _load_should_preimport():
  tree = ast.parse(MANAGER_PATH.read_text(encoding="utf-8"))
  fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "should_preimport_process")
  ns = {
    "Params": object,
    "car": car,
    "enable_webrtc": lambda started, params, cp: params.get_bool("CarrotVisionEnabled") and not params.get_bool("_native_web"),
    "cluster_hud_active": lambda params: params.get_int("ClusterHud") == 1,
  }
  exec(compile(ast.Module(body=[fn], type_ignores=[]), str(MANAGER_PATH), "exec"), ns)
  return ns["should_preimport_process"]


class FakeParams:
  def __init__(self, **values):
    self.values = values

  def get_bool(self, key: str) -> bool:
    return bool(self.values.get(key, False))

  def get_int(self, key: str) -> int:
    return int(self.values.get(key, 0))


class TestPreimportFilter(unittest.TestCase):
  def test_normal_boot_skips_spawn_and_disabled_optional_processes(self):
    should_preimport = _load_should_preimport()
    params = FakeParams(
      CarrotVisionEnabled=True,
      _native_web=True,
      DriverMonitoringEnabled=False,
      IsDriverViewEnabled=False,
      ClusterHud=0,
      JoystickDebugMode=False,
      LongitudinalManeuverMode=False,
      LateralManeuverMode=False,
      HardwareC3xLite=False,
      SoftwareMenu=True,
    )

    for core in ("modeld", "ui", "selfdrived", "controlsd", "card", "plannerd", "radard", "radarcan", "pandad", "updated"):
      self.assertTrue(should_preimport(NS(name=core, enabled=True, spawn=False), params), core)

    for skipped in (
      NS(name="carrot_man", enabled=True, spawn=True),
      NS(name="signalcolord", enabled=True, spawn=True),
      NS(name="webrtcd", enabled=True, spawn=False),
      NS(name="carrot_webrtcd", enabled=True, spawn=False),
      NS(name="dmonitoringmodeld", enabled=True, spawn=False),
      NS(name="carrot_cluster", enabled=True, spawn=False),
      NS(name="joystickd", enabled=True, spawn=False),
      NS(name="joystick", enabled=True, spawn=False),
      NS(name="maneuversd", enabled=True, spawn=False),
      NS(name="lateral_maneuversd", enabled=True, spawn=False),
      NS(name="beep", enabled=True, spawn=False),
      NS(name="modeld", enabled=False, spawn=False),
    ):
      self.assertFalse(should_preimport(skipped, params), skipped.name)

  def test_prepare_only_still_imports_every_enabled_process(self):
    should_preimport = _load_should_preimport()
    params = FakeParams()
    for proc in (
      NS(name="webrtcd", enabled=True, spawn=False),
      NS(name="carrot_man", enabled=True, spawn=True),
      NS(name="dmonitoringmodeld", enabled=True, spawn=False),
    ):
      self.assertTrue(should_preimport(proc, params, prepare_only=True), proc.name)
    self.assertFalse(should_preimport(NS(name="webcamerad", enabled=False, spawn=False), params, prepare_only=True))


if __name__ == "__main__":
  unittest.main()
