"""Live DM mode and boot migration; the retired DisableDM never disables monitoring."""
import os


def experimental_mode(params):
  return params.get_int("DriverMonitoringMode") == 1


def _dm_default_off_marker_path() -> str:
  data_dir = os.environ.get("CARROT_DATA_DIR", "/data/carrot")
  return os.path.join(data_dir, "state", "dm_default_off_v1")


def migrate_driver_monitoring_default_off(params, marker_path=None):
  """One-time migration: turn DriverMonitoringEnabled off (0) on existing devices after pull.

  Uses a persistent marker outside /data/params/d so Params.clearAll() does not wipe it,
  allowing a user to manually re-enable DriverMonitoringEnabled later if desired.
  """
  path = marker_path or _dm_default_off_marker_path()
  if os.path.exists(path):
    return False
  params.put_bool("DriverMonitoringEnabled", False)
  if not params.get_bool("IsOnroad") and hasattr(params, "remove"):
    try:
      params.remove("Offroad_DriverMonitoringUncertain")
    except Exception:
      pass
  try:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
      f.write("1\n")
    os.replace(tmp, path)
  except OSError:
    pass
  return True


def configure_monitoring(params, environ=None):
  env = os.environ if environ is None else environ
  # Old mode 2 also enabled road streaming. Preserve only that independent feature.
  if params.get("DriverMonitoringMode") is None:
    if params.get("CarrotVisionEnabled") is None:
      params.put_bool("CarrotVisionEnabled", params.get_int("DisableDM") == 2)
    params.put_int("DriverMonitoringMode", 0)
  env.pop("CARROT_DM_MODE", None)  # Retired startup latch must not override live Params.
