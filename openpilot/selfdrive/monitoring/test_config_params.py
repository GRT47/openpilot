"""Exercise boot migration with the native typed Params implementation."""
import pytest

from openpilot.selfdrive.monitoring.config import configure_monitoring, migrate_driver_monitoring_default_off


def test_migrate_driver_monitoring_default_off_runs_once(tmp_path):
  class _FakeParams:
    def __init__(self, values):
      self.values = dict(values)

    def get_bool(self, key):
      return bool(self.values.get(key, False))

    def put_bool(self, key, value):
      self.values[key] = bool(value)

    def remove(self, key):
      self.values.pop(key, None)

  marker = str(tmp_path / 'state' / 'dm_default_off_v1')
  params = _FakeParams({'DriverMonitoringEnabled': True, 'IsOnroad': False, 'Offroad_DriverMonitoringUncertain': '1'})

  assert migrate_driver_monitoring_default_off(params, marker_path=marker) is True
  assert params.get_bool('DriverMonitoringEnabled') is False
  assert 'Offroad_DriverMonitoringUncertain' not in params.values

  # Manual re-enable afterwards is preserved because marker exists.
  params.put_bool('DriverMonitoringEnabled', True)
  assert migrate_driver_monitoring_default_off(params, marker_path=marker) is False
  assert params.get_bool('DriverMonitoringEnabled') is True


@pytest.mark.parametrize('legacy', [None, 0, 1, 2])
def test_boot_configuration_with_native_params(tmp_path, legacy):
  native = pytest.importorskip('openpilot.common.params_pyx')
  params = native.Params(str(tmp_path / 'params'))
  if legacy is not None:
    params.put_int('DisableDM', legacy)
  env = {}
  configure_monitoring(params, env)
  assert type(params.get('DriverMonitoringMode')) is int
  assert params.get('DriverMonitoringMode') == 0
  assert params.get('CarrotVisionEnabled') is (legacy == 2)
  assert 'CARROT_DM_MODE' not in env
  params.put_int('DriverMonitoringMode', 1)
  params.put_bool('CarrotVisionEnabled', False)
  configure_monitoring(params, env)
  assert 'CARROT_DM_MODE' not in env
  assert params.get('CarrotVisionEnabled') is False
