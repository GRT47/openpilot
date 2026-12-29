"""One-time device upgrade, under the launcher's boot lock and before either UI starts."""
import os
from pathlib import Path

LEGACY_UI_MARKER = Path(os.environ.get("CARROT_DATA_DIR", "/data/carrot")) / "state" / "legacy_mici_ui_v1"
_DISPLAY_TARGETS = (("CarrotWebMode", 1), ("CarrotUiRenderer", 0))


def _touch_synced(marker: Path) -> None:
  marker.parent.mkdir(parents=True, exist_ok=True)
  marker.touch(exist_ok=False)
  if os.name == "posix":
    fd = os.open(marker.parent, os.O_RDONLY)
    try:
      os.fsync(fd)
    finally:
      os.close(fd)


def migrate_display_modes(params, marker: Path) -> None:
  if marker.exists():
    return

  # Keep this outside Params and the checkout. Restoring a profile or running an
  # older branch that removes unknown Params must not re-arm the upgrade.
  marker.parent.mkdir(parents=True, exist_ok=True)
  for key, target in _DISPLAY_TARGETS:
    if params.get(key) != target:
      params.put_int(key, target)
      if params.get(key) != target:
        raise OSError(f"Failed to save {key}")

  _touch_synced(marker)


def migrate_legacy_mici_ui_default(params, marker: Path | None = None) -> bool:
  """One-time switch from modern native renderer (1) to Python mici UI (0)."""
  target_marker = LEGACY_UI_MARKER if marker is None else marker
  if target_marker.exists():
    return False

  if params.get("CarrotUiRenderer") != 0:
    params.put_int("CarrotUiRenderer", 0)
    if params.get("CarrotUiRenderer") != 0:
      raise OSError("Failed to save CarrotUiRenderer")

  _touch_synced(target_marker)
  return True


if __name__ == "__main__":
  import sys
  from openpilot.common.params import Params

  p = Params()
  migrate_display_modes(p, Path(sys.argv[1]))
  migrate_legacy_mici_ui_default(p)
