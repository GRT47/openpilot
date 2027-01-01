import math
from types import SimpleNamespace

import pytest

from openpilot.tools.joystick import bt_gamepad as bg


def _make_fake_vm(steer_ratio: float = 13.6, wheelbase: float = 2.7):
  class FakeVM:
    def get_steer_from_curvature(self, curv, v_ego, roll=0.0):
      return curv * wheelbase * steer_ratio

    def calc_curvature(self, steer_rad, v_ego, roll=0.0):
      return steer_rad / (wheelbase * steer_ratio)

  return FakeVM()


def _import_joystick_controller():
  import sys, types
  if "openpilot.cereal" not in sys.modules:
    cereal_mod = types.ModuleType("openpilot.cereal")
    long_state = types.SimpleNamespace(off=0, pid=1, stopping=2)
    cereal_mod.car = types.SimpleNamespace(
      CarControl=types.SimpleNamespace(Actuators=types.SimpleNamespace(LongControlState=long_state))
    )
    cereal_mod.messaging = types.SimpleNamespace()
    sys.modules["openpilot.cereal"] = cereal_mod
  if "opendbc.car.vehicle_model" not in sys.modules:
    vm_mod = types.ModuleType("opendbc.car.vehicle_model")
    vm_mod.VehicleModel = object
    sys.modules["opendbc.car.vehicle_model"] = vm_mod
  if "openpilot.common.realtime" not in sys.modules:
    rt_mod = types.ModuleType("openpilot.common.realtime")
    rt_mod.DT_CTRL = 0.01
    rt_mod.Ratekeeper = object
    sys.modules["openpilot.common.realtime"] = rt_mod
  if "openpilot.common.params" not in sys.modules:
    pm_mod = types.ModuleType("openpilot.common.params")
    pm_mod.Params = object
    sys.modules["openpilot.common.params"] = pm_mod
  if "openpilot.common.swaglog" not in sys.modules:
    sl_mod = types.ModuleType("openpilot.common.swaglog")
    sl_mod.cloudlog = types.SimpleNamespace(info=lambda *a, **kw: None)
    sys.modules["openpilot.common.swaglog"] = sl_mod
  from openpilot.tools.joystick.joystickd import JoystickActuatorController, LongCtrlState
  return JoystickActuatorController, LongCtrlState


def test_xbox_signed_and_sony_unsigned_zero_rest():
  xbox_ranges = {
    bg.ABS_X: (-32768, 32767),
    bg.ABS_Y: (-32768, 32767),
    bg.ABS_RX: (-32768, 32767),
    bg.ABS_RY: (-32768, 32767),
    bg.ABS_GAS: (0, 1023),
    bg.ABS_BRAKE: (0, 1023),
    bg.ABS_HAT0X: (-1, 1),
  }
  p_xbox = bg.detect_axis_profile(0x045E, 0x0B13, "Xbox Wireless Controller", xbox_ranges, {bg.BTN_SOUTH, bg.BTN_TL})
  assert p_xbox["kind"] == "gas_brake_triggers"
  cmd_xbox = bg.compute_gamepad_command(
    p_xbox,
    {bg.ABS_X: 0, bg.ABS_Y: 0, bg.ABS_GAS: 0, bg.ABS_BRAKE: 0, bg.ABS_HAT0X: 0},
    xbox_ranges,
    set(),
    bg.DEFAULT_CONFIG,
  )
  assert cmd_xbox["steer_norm"] == 0.0
  assert cmd_xbox["gas_norm"] == 0.0
  assert cmd_xbox["brake_norm"] == 0.0
  assert cmd_xbox["gb_norm"] == 0.0

  sony_ranges = {
    bg.ABS_X: (0, 255),
    bg.ABS_Y: (0, 255),
    bg.ABS_Z: (0, 255),
    bg.ABS_RZ: (0, 255),
    bg.ABS_RX: (0, 255),
    bg.ABS_RY: (0, 255),
  }
  p_sony = bg.detect_axis_profile(
    0x054C, 0x0CE6, "Wireless Controller", sony_ranges, {bg.BTN_SOUTH, bg.BTN_TL, bg.BTN_TL2, bg.BTN_C}
  )
  assert p_sony["kind"] == "sony_legacy_hid"
  cmd_sony = bg.compute_gamepad_command(
    p_sony,
    {bg.ABS_X: 128, bg.ABS_Y: 128, bg.ABS_RX: 0, bg.ABS_RY: 0, bg.ABS_Z: 128, bg.ABS_RZ: 128},
    sony_ranges,
    set(),
    bg.DEFAULT_CONFIG,
  )
  assert cmd_sony["steer_norm"] == 0.0
  assert cmd_sony["gb_norm"] == 0.0


def test_layouts_and_brake_overrides_gas():
  ranges = {
    bg.ABS_X: (-32768, 32767),
    bg.ABS_Y: (-32768, 32767),
    bg.ABS_RY: (-32768, 32767),
    bg.ABS_GAS: (0, 1023),
    bg.ABS_BRAKE: (0, 1023),
  }
  prof = bg.detect_axis_profile(0x045E, 0x0B13, "Xbox", ranges, {bg.BTN_SOUTH, bg.BTN_TL})

  # Racing: full gas + partial brake -> brake strictly wins
  cmd = bg.compute_gamepad_command(
    prof,
    {bg.ABS_X: -32768, bg.ABS_GAS: 1023, bg.ABS_BRAKE: 512},
    ranges,
    {bg.BTN_TL},
    {**bg.DEFAULT_CONFIG, "layout_mode": "racing"},
  )
  assert cmd["steer_norm"] == pytest.approx(1.0)
  assert cmd["gas_norm"] == 0.0
  assert cmd["brake_norm"] > 0.4
  assert cmd["gb_norm"] < -0.4

  # Twin-stick: right stick up = gas
  cmd_ts = bg.compute_gamepad_command(
    prof,
    {bg.ABS_X: 0, bg.ABS_RY: -32768},
    ranges,
    {bg.BTN_TL},
    {**bg.DEFAULT_CONFIG, "layout_mode": "twinstick"},
  )
  assert cmd_ts["gas_norm"] == pytest.approx(1.0)
  assert cmd_ts["gb_norm"] == pytest.approx(1.0)

  # Single-stick: left stick down = brake
  cmd_ss = bg.compute_gamepad_command(
    prof,
    {bg.ABS_X: 0, bg.ABS_Y: 32767},
    ranges,
    set(),
    {**bg.DEFAULT_CONFIG, "layout_mode": "singlestick"},
  )
  assert cmd_ss["brake_norm"] == pytest.approx(1.0)
  assert cmd_ss["gb_norm"] == pytest.approx(-1.0)


def test_deadman_blocks_gas_and_steer_but_never_brake_or_cancel():
  Ctrl, LongCtrlState = _import_joystick_controller()
  cfg = dict(bg.DEFAULT_CONFIG)
  loader = SimpleNamespace(get=lambda now=None: cfg)
  CP = SimpleNamespace(vEgoStopping=0.25)
  ctrl = Ctrl(CP, _make_fake_vm(), config_loader=loader)

  # Deadman released with full gas & steer -> no positive accel, torque=0
  out = ctrl.step(
    fresh=True, axes=[1.0, 1.0], buttons=[True, False, False, False],
    v_ego=2.0, standstill=False, steering_angle_deg=0.0, steering_rate_deg=0.0,
    angle_offset_deg=0.0, roll=0.0, long_active=True, lat_active=True, dt=0.01,
  )
  assert out["deadman_ok"] is False
  assert out["torque"] == 0.0
  assert out["accel"] <= 0.0

  # Deadman released with brake & B cancel -> brake and cancel ALWAYS pass through
  out_b = ctrl.step(
    fresh=True, axes=[-1.0, 1.0], buttons=[True, False, True, False],
    v_ego=3.0, standstill=False, steering_angle_deg=0.0, steering_rate_deg=0.0,
    angle_offset_deg=0.0, roll=0.0, long_active=True, lat_active=True, dt=0.01,
  )
  assert out_b["cancel"] is True
  assert out_b["accel"] < 0.0
  assert out_b["torque"] == 0.0


def test_angle_steering_tracks_target_and_returns_to_zero():
  Ctrl, _ = _import_joystick_controller()
  cfg = {**bg.DEFAULT_CONFIG, "steer_mode": "angle", "max_steer_angle_deg": 120, "max_torque_pct": 75}
  ctrl = Ctrl(SimpleNamespace(vEgoStopping=0.25), _make_fake_vm(), config_loader=SimpleNamespace(get=lambda now=None: cfg))

  # Left stick full left -> positive target angle & positive torque clamped to 0.75
  for _ in range(100):
    out = ctrl.step(
      fresh=True, axes=[0.0, 1.0], buttons=[True, True, False, False],
      v_ego=1.0, standstill=False, steering_angle_deg=0.0, steering_rate_deg=0.0,
      angle_offset_deg=0.0, roll=0.0, long_active=True, lat_active=True, dt=0.01,
    )
  assert out["target_angle_deg"] == pytest.approx(120.0, abs=1.0)
  assert 0.0 < out["torque"] <= 0.75

  # Stick released while wheel is still at +60 deg -> target returns to 0 deg, negative torque pulls back to center
  for _ in range(100):
    out_r = ctrl.step(
      fresh=True, axes=[0.0, 0.0], buttons=[True, True, False, False],
      v_ego=1.0, standstill=False, steering_angle_deg=60.0, steering_rate_deg=0.0,
      angle_offset_deg=0.0, roll=0.0, long_active=True, lat_active=True, dt=0.01,
    )
  assert out_r["target_angle_deg"] == pytest.approx(0.0, abs=1.0)
  assert out_r["torque"] < 0.0


def test_standstill_hold_and_launch_creep_fix_compatibility():
  Ctrl, LongCtrlState = _import_joystick_controller()
  cfg = dict(bg.DEFAULT_CONFIG)
  ctrl = Ctrl(SimpleNamespace(vEgoStopping=0.25), _make_fake_vm(), config_loader=SimpleNamespace(get=lambda now=None: cfg))

  # Stopped with no gas -> stopping hold <= -0.60
  for _ in range(20):
    out = ctrl.step(
      fresh=True, axes=[0.0, 0.0], buttons=[True, True, False, False],
      v_ego=0.0, standstill=True, steering_angle_deg=0.0, steering_rate_deg=0.0,
      angle_offset_deg=0.0, roll=0.0, long_active=True, lat_active=True, dt=0.01,
    )
  assert out["long_state"] == LongCtrlState.stopping
  assert out["accel"] <= -0.60
  assert out["resume"] is False

  # Pull gas with deadman -> switches to pid, positive accel, resume=True
  for _ in range(60):
    out_go = ctrl.step(
      fresh=True, axes=[0.8, 0.0], buttons=[True, True, False, False],
      v_ego=0.0, standstill=True, steering_angle_deg=0.0, steering_rate_deg=0.0,
      angle_offset_deg=0.0, roll=0.0, long_active=True, lat_active=True, dt=0.01,
    )
  assert out_go["long_state"] == LongCtrlState.pid
  assert out_go["accel"] > 0.5
  assert out_go["resume"] is True


def test_speed_cap_and_disconnect_failsafe():
  Ctrl, LongCtrlState = _import_joystick_controller()
  cfg = {**bg.DEFAULT_CONFIG, "max_speed_kph": 25}
  ctrl = Ctrl(SimpleNamespace(vEgoStopping=0.25), _make_fake_vm(), config_loader=SimpleNamespace(get=lambda now=None: cfg))

  # At 27 km/h (> 25 + 1.5), pulling full gas gently brakes instead of accelerating
  for _ in range(30):
    out = ctrl.step(
      fresh=True, axes=[1.0, 0.0], buttons=[True, True, False, False],
      v_ego=27.0 / 3.6, standstill=False, steering_angle_deg=0.0, steering_rate_deg=0.0,
      angle_offset_deg=0.0, roll=0.0, long_active=True, lat_active=True, dt=0.01,
    )
  assert out["accel"] < 0.0
  assert out["resume"] is False

  # Link lost while moving -> gentle stop (-1.0) and torque ramps to 0
  ctrl.cmd_torque = 0.5
  for _ in range(25):
    out_lost = ctrl.step(
      fresh=False, axes=(), buttons=(),
      v_ego=4.0, standstill=False, steering_angle_deg=20.0, steering_rate_deg=0.0,
      angle_offset_deg=0.0, roll=0.0, long_active=True, lat_active=True, dt=0.01,
    )
  assert out_lost["connected"] is False
  assert out_lost["torque"] == 0.0
  assert out_lost["accel"] <= -0.95


def test_switch_pro_hid_generic_profile_sticks_and_buttons():
  ranges = {
    bg.ABS_X: (0, 65535),
    bg.ABS_Y: (0, 65535),
    bg.ABS_Z: (0, 65535),
    bg.ABS_RZ: (0, 65535),
    bg.ABS_HAT0X: (-1, 1),
    bg.ABS_HAT0Y: (-1, 1),
  }
  keys = {bg.BTN_TRIGGER, bg.BTN_THUMB, bg.BTN_TOP2, bg.BTN_BASE, bg.BTN_BASE2, bg.BTN_BASE4}
  prof = bg.detect_axis_profile(0x057E, 0x2009, "Pro Controller", ranges, keys)
  assert prof["kind"] == "switch_pro_hid_generic"
  assert prof["stick_scale"] == pytest.approx(1.32)

  # Center rest produces 0.0
  cmd_mid = bg.compute_gamepad_command(
    prof, {bg.ABS_X: 32768, bg.ABS_Y: 32768, bg.ABS_HAT0X: 0}, ranges, set(), bg.DEFAULT_CONFIG
  )
  assert cmd_mid["steer_norm"] == 0.0
  assert cmd_mid["gas_norm"] == 0.0
  assert cmd_mid["brake_norm"] == 0.0

  # Switch Pro ~7500 left / ~58000 right reaches full +/-1.0 with stick_scale=1.32
  cmd_left = bg.compute_gamepad_command(
    prof, {bg.ABS_X: 7500, bg.ABS_Y: 32768}, ranges, {bg.BTN_TOP2, bg.BTN_BASE2, bg.BTN_TRIGGER},
    bg.DEFAULT_CONFIG, digital_gas_ramp=0.7,
  )
  assert cmd_left["steer_norm"] == pytest.approx(1.0)
  assert cmd_left["deadman_held"] is True
  assert cmd_left["gas_norm"] == pytest.approx(0.7)
  assert cmd_left["engage_pressed"] is True
  assert cmd_left["cancel_pressed"] is False

  # Digital brake (294=ZL) + A cancel (289=BTN_THUMB) override gas and engage
  cmd_cancel = bg.compute_gamepad_command(
    prof, {bg.ABS_X: 58000, bg.ABS_Y: 32768}, ranges, {bg.BTN_BASE, bg.BTN_BASE2, bg.BTN_THUMB, bg.BTN_BASE4},
    bg.DEFAULT_CONFIG, digital_gas_ramp=0.8, digital_brake_ramp=0.6,
  )
  assert cmd_cancel["steer_norm"] == pytest.approx(-1.0)
  assert cmd_cancel["gas_norm"] == 0.0
  assert cmd_cancel["brake_norm"] == pytest.approx(0.6)
  assert cmd_cancel["cancel_pressed"] is True
  assert cmd_cancel["engage_pressed"] is False


def test_sony_hid_generic_buttons():
  ranges = {bg.ABS_X: (0, 255), bg.ABS_Y: (0, 255), bg.ABS_Z: (0, 255), bg.ABS_RZ: (0, 255)}
  keys = {bg.BTN_TRIGGER, bg.BTN_THUMB, bg.BTN_THUMB2, bg.BTN_TOP2, bg.BTN_BASE, bg.BTN_BASE2, bg.BTN_BASE4}
  prof = bg.detect_axis_profile(0x054C, 0x09CC, "Wireless Controller", ranges, keys)
  assert prof["kind"] == "sony_hid_generic"

  cmd_e = bg.compute_gamepad_command(
    prof, {bg.ABS_X: 128, bg.ABS_Y: 128}, ranges, {bg.BTN_TOP2, bg.BTN_THUMB}, bg.DEFAULT_CONFIG
  )
  assert cmd_e["deadman_held"] is True
  assert cmd_e["engage_pressed"] is True
  assert cmd_e["cancel_pressed"] is False

  cmd_c = bg.compute_gamepad_command(
    prof, {bg.ABS_X: 128, bg.ABS_Y: 128}, ranges, {bg.BTN_THUMB2}, bg.DEFAULT_CONFIG
  )
  assert cmd_c["cancel_pressed"] is True
  assert cmd_c["engage_pressed"] is False


def test_bt_manager_hci_handle_extraction_and_bytes():
  from openpilot.selfdrive.carrot.server import bt_joystick_manager as mgr

  dmesg = "\n".join([
    "[ 7100.100000] Bluetooth: hci0 ACL packet for unknown connection handle 3804",
    "[ 7589.128587] Bluetooth: hci0 advertising data length corrected",
    "[ 7958.182137] Bluetooth: hci0 ACL packet for unknown connection handle 3804",
    "[ 7960.000000] Bluetooth: hci0 ACL packet for unknown connection handle 16",
    "[ 7961.000000] Bluetooth: hci0 ACL packet for unknown connection handle 16",
  ])
  handles = mgr._extract_recent_unknown_handles(dmesg, uptime_s=8000.0, max_age_s=120.0)
  assert handles == [16, 3804]
  assert mgr._format_hci_disconnect_bytes(3804) == ("dc", "0e")
  assert mgr._format_hci_disconnect_bytes(16) == ("10", "00")
  assert mgr._input_conf_allows_unbonded("#ClassicBondedOnly=true\nClassicBondedOnly=false\n") is True
  assert mgr._input_conf_allows_unbonded("#ClassicBondedOnly=false\n") is False
  assert mgr._is_known_bredr({"SupportedTechnologies": ["BR/EDR"]}) is True
  assert mgr._is_known_bredr({"Class": 0x002508}) is True
  assert mgr._is_known_bredr({}, "98:B6:E9:FD:32:D1") is True
  assert mgr._is_known_bredr({"SupportedTechnologies": ["LE"]}, "41:42:75:B2:FB:4D") is False


def test_bt_manager_format_error_and_b1_discovery_pause(tmp_path=None):
  import json
  import os
  import tempfile
  from openpilot.selfdrive.carrot.server import bt_joystick_manager as mgr

  err = mgr._format_pair_error(RuntimeError("org.bluez.Error.AuthenticationTimeout"))
  assert "SYNC" in err
  assert "AuthenticationTimeout" in err

  with tempfile.TemporaryDirectory() as td:
    lock_p = os.path.join(td, "joystick-pairing.lock")
    disc_p = os.path.join(td, "b1-discovery.json")

    # Case 1: file did not exist -> created temporarily, deleted on exit
    with mgr._pause_b1_discovery(lock_path=lock_p, discovery_path=disc_p):
      assert os.path.exists(lock_p)
      assert os.path.exists(disc_p)
      with open(disc_p, "r", encoding="utf-8") as f:
        data = json.load(f)
      assert data["disabled"] is True
      assert data["_temp_joystick_pair"] is True
    assert not os.path.exists(lock_p)
    assert not os.path.exists(disc_p)

    # Case 2: file existed with disabled=False -> temporarily disabled, restored on exit
    with open(disc_p, "w", encoding="utf-8") as f:
      json.dump({"disabled": False, "selected": "AA:BB:CC:DD:EE:FF"}, f)
    with mgr._pause_b1_discovery(lock_path=lock_p, discovery_path=disc_p):
      with open(disc_p, "r", encoding="utf-8") as f:
        patched = json.load(f)
      assert patched["disabled"] is True
      assert patched["selected"] == "AA:BB:CC:DD:EE:FF"
    with open(disc_p, "r", encoding="utf-8") as f:
      restored = json.load(f)
    assert restored == {"disabled": False, "selected": "AA:BB:CC:DD:EE:FF"}
    assert not os.path.exists(lock_p)


def test_switch_pro_gamepad_hid_0501_0905_profile():
  # Exact Usage Game Pad (05 01 09 05) mapping emitted by hid-generic for 98:B6:E9:FD:32:D1 (057E:2009)
  ranges = {
    bg.ABS_X: (0, 65535),
    bg.ABS_Y: (0, 65535),
    bg.ABS_RX: (0, 65535),
    bg.ABS_RY: (0, 65535),
    bg.ABS_HAT0X: (-1, 1),
    bg.ABS_HAT0Y: (-1, 1),
  }
  keys = {
    bg.BTN_SOUTH, bg.BTN_EAST, bg.BTN_C, bg.BTN_NORTH,
    bg.BTN_WEST, bg.BTN_Z, bg.BTN_TL, bg.BTN_TR, bg.BTN_TL2, bg.BTN_TR2,
  }
  prof = bg.detect_axis_profile(0x057E, 0x2009, "Pro Controller", ranges, keys)
  assert prof["kind"] == "switch_pro_gamepad_hid"
  assert prof["stick_scale"] == pytest.approx(1.32)
  assert prof["deadman_keys"] == (bg.BTN_WEST,)
  assert prof["gas_keys"] == (bg.BTN_TR,)
  assert prof["brake_keys"] == (bg.BTN_TL,)

  # Neutral center
  cmd_mid = bg.compute_gamepad_command(
    prof, {bg.ABS_X: 32768, bg.ABS_Y: 32768, bg.ABS_RX: 32768, bg.ABS_RY: 32768}, ranges, set(), bg.DEFAULT_CONFIG
  )
  assert cmd_mid["steer_norm"] == 0.0
  assert cmd_mid["gas_norm"] == 0.0
  assert cmd_mid["brake_norm"] == 0.0

  # L deadman (BTN_WEST=308) + ZR gas (BTN_TR=311) + + engage (BTN_TR2=313)
  cmd_go = bg.compute_gamepad_command(
    prof, {bg.ABS_X: 7500, bg.ABS_Y: 32768}, ranges, {bg.BTN_WEST, bg.BTN_TR, bg.BTN_TR2},
    bg.DEFAULT_CONFIG, digital_gas_ramp=0.75,
  )
  assert cmd_go["steer_norm"] == pytest.approx(1.0)
  assert cmd_go["deadman_held"] is True
  assert cmd_go["gas_norm"] == pytest.approx(0.75)
  assert cmd_go["engage_pressed"] is True
  assert cmd_go["cancel_pressed"] is False

  # ZL brake (BTN_TL=310) + A right cancel (BTN_EAST=305) strictly override gas/engage
  cmd_stop = bg.compute_gamepad_command(
    prof, {bg.ABS_X: 58000, bg.ABS_Y: 32768}, ranges, {bg.BTN_TL, bg.BTN_TR, bg.BTN_EAST, bg.BTN_SOUTH},
    bg.DEFAULT_CONFIG, digital_gas_ramp=0.9, digital_brake_ramp=0.5,
  )
  assert cmd_stop["steer_norm"] == pytest.approx(-1.0)
  assert cmd_stop["gas_norm"] == 0.0
  assert cmd_stop["brake_norm"] == pytest.approx(0.5)
  assert cmd_stop["cancel_pressed"] is True
  assert cmd_stop["engage_pressed"] is False


def test_is_hid_profile_connected_rejects_bare_dying_acl():
  from openpilot.selfdrive.carrot.server import bt_joystick_manager as mgr
  from openpilot.tools.joystick import bt_uhid_bridge as ub

  # Bare ACL Connected=True with empty UUIDs and failed Connect call MUST be rejected!
  assert mgr._is_hid_profile_connected({"Connected": True, "UUIDs": []}, False, {"connected": False}) is False
  assert mgr._is_hid_profile_connected({"Connected": True, "UUIDs": []}, True, {"connected": False}) is False
  assert mgr._is_hid_profile_connected({"Connected": False, "UUIDs": ["00001124-0000-1000-8000-00805f9b34fb"]}, True, {}) is False
  # Valid HID UUID or live evdev input MUST pass
  assert mgr._is_hid_profile_connected({"Connected": True, "UUIDs": ["00001124-0000-1000-8000-00805f9b34fb"]}, True, {}) is True
  assert mgr._is_hid_profile_connected({"Connected": False, "UUIDs": []}, False, {"connected": True}) is True
  # Exact 170-byte report descriptor check
  assert len(ub.SWITCH_PRO_057E_2009_RDESC) == 170
  pkt = ub.build_uhid_create2("Pro Controller", "98:B6:E9:FD:32:D1", ub.SWITCH_PRO_057E_2009_RDESC)
  assert len(pkt) == 4 + 128 + 64 + 64 + 2 + 2 + 16 + 170
  # Pre-seeded SDP record lengths (384B HID + 143B PnP) & Switch Pro detector
  assert len(bytes.fromhex(ub.SWITCH_PRO_SDP_RECORD_00010000)) == 384
  assert len(bytes.fromhex(ub.SWITCH_PRO_SDP_RECORD_00010001)) == 143
  assert mgr._is_switch_pro_device({}, "98:B6:E9:FD:32:D1") is True


def test_switch_pro_uhid_handshake_and_0x30_translation():
  import inspect
  import struct
  from openpilot.selfdrive.carrot.server import bt_joystick_manager as mgr
  from openpilot.tools.joystick import bt_uhid_bridge as ub

  # Safe default: never send 0xA2 vendor output reports to Switch Pro clones (crashes 0x05D6)
  assert inspect.signature(ub.connect_and_serve).parameters["allow_switch_output"].default is False
  assert inspect.signature(ub._publish_status).parameters["in_reports"].default == 0

  # 50-byte Switch Pro Bluetooth HID_Interrupt (0xA2) Output Report 0x01 for Player 1 LED
  led_pkt = ub.build_switch_subcmd_output_report(0, 0x30, 0x01)
  assert len(led_pkt) == 50
  assert led_pkt[0:3] == bytes([0xA2, 0x01, 0x00])
  assert led_pkt[11:13] == bytes([0x30, 0x01])
  assert led_pkt[13:] == bytes(37)

  # Security mode order: auto and low MUST try BT_SECURITY_LOW (1) first
  assert ub._sec_levels_for_mode("auto") == (ub.BT_SECURITY_LOW, ub.BT_SECURITY_MEDIUM)
  assert ub._sec_levels_for_mode("low") == (ub.BT_SECURITY_LOW,)
  assert ub._sec_levels_for_mode("medium") == (ub.BT_SECURITY_MEDIUM,)

  # 0x3F passthrough
  assert ub.translate_switch_input_to_0x3f(ub.NEUTRAL_0X3F_REPORT) == ub.NEUTRAL_0X3F_REPORT
  assert len(ub.NEUTRAL_0X3F_REPORT) == 12

  # 0x30 neutral report (lx=ly=rx=ry=2048 -> 32768, hat=0x08, btns=0)
  def pack_12bit(x, y):
    return bytes([x & 0xFF, ((x >> 8) & 0x0F) | ((y & 0x0F) << 4), (y >> 4) & 0xFF])

  rep30_neutral = bytes([0x30, 0x00, 0x80, 0x00, 0x00, 0x00]) + pack_12bit(2048, 2048) + pack_12bit(2048, 2048) + bytes(37)
  out_n = ub.translate_switch_input_to_0x3f(rep30_neutral)
  assert out_n is not None and len(out_n) == 12
  rid, btns, hat, lx16, ly16, rx16, ry16 = struct.unpack("<BHBHHHH", out_n)
  assert rid == 0x3F
  assert btns == 0
  assert hat == 0x08
  assert lx16 == 32768 and rx16 == 32768
  assert ly16 == (4095 - 2048) * 16 and ry16 == (4095 - 2048) * 16

  # 0x30 active: L(deadman r5&0x40), ZL(brake r5&0x80), ZR(gas r3&0x80), Plus(engage r4&0x02), A(cancel r3&0x08), Up(r5&0x02)
  rep30_act = bytes([0x30, 0x01, 0x80, 0x88, 0x02, 0xC2]) + pack_12bit(0, 4095) + pack_12bit(4095, 0) + bytes(37)
  out_a = ub.translate_switch_input_to_0x3f(rep30_act)
  assert out_a is not None
  rid, btns, hat, lx16, ly16, rx16, ry16 = struct.unpack("<BHBHHHH", out_a)
  assert rid == 0x3F
  assert btns & (1 << 1)   # A / cancel -> BTN_EAST
  assert btns & (1 << 4)   # L / deadman -> BTN_WEST
  assert btns & (1 << 6)   # ZL / brake -> BTN_TL
  assert btns & (1 << 7)   # ZR / gas -> BTN_TR
  assert btns & (1 << 9)   # Plus / engage -> BTN_TR2
  assert hat == 0          # Up
  assert (lx16, ly16, rx16, ry16) == (0, 0, 65520, 65520)

  # 0x21 subcommand ACK report also translates cleanly
  rep21 = bytes([0x21]) + rep30_neutral[1:]
  out_21 = ub.translate_switch_input_to_0x3f(rep21)
  assert out_21 == out_n

  # SSP status parser
  assert mgr._parse_hci_ssp_enabled("\tSimple Pairing mode: Enabled\n") is True
  assert mgr._parse_hci_ssp_enabled("\tSimple Pairing mode: Disabled\n") is False
  assert mgr._parse_hci_ssp_enabled("unrelated output\n") is None
  assert mgr._is_switch_pro_device({"Name": "Xbox Wireless Controller"}, "AA:BB:CC:11:22:33") is False


def test_lan_joystick_session_and_packet_lifecycle():
  import os
  import tempfile
  from openpilot.tools.joystick import lan_joystick as lj

  with tempfile.TemporaryDirectory() as td:
    shm = os.path.join(td, "lan.bin")
    srv = lj.LanJoystickServer(shm_path=shm, telemetry_provider=lambda: {
      "onroad": False, "jmode": False, "en": False, "v_kph": 0.0, "ang_deg": 0.0,
      "steer_mode": "angle", "max_kph": 25, "max_ang": 120, "deadman_req": True,
    })
    # Missing/unknown sid rejected with 401
    st, rep = srv.process_packet({"t": "joy", "sid": "deadbeef", "seq": 1, "steer": 0.5}, "192.168.1.50", now_mono=100.0)
    assert st == 401 and rep["code"] == "no_session"

    sess = srv.create_session("192.168.1.50", "GRT Portal Test", now_mono=100.0)
    sid = sess["sid"]
    st, rep = srv.process_packet({
      "t": "joy", "sid": sid, "seq": 1, "ts_ms": 12345,
      "steer": 0.4, "gas": 0.3, "brake": 0.0,
      "deadman": True, "engage": True, "cancel": False,
      "raw": False, "mode": "touch", "dev": "GRT Portal (터치)",
    }, "192.168.1.50", now_mono=100.1)
    assert st == 200 and rep["ok"] is True and rep["t"] == "ack" and rep["ts_ms"] == 12345

    snap = lj.read_lan_snapshot(bg.DEFAULT_CONFIG, now=100.15, shm_path=shm)
    assert snap is not None and snap["connected"] is True
    assert snap["steer_norm"] == pytest.approx(0.4, abs=1e-3)
    assert snap["gas_norm"] == pytest.approx(0.3, abs=1e-3)
    assert snap["brake_norm"] == 0.0
    assert snap["deadman_held"] is True and snap["engage_pressed"] is True
    assert snap["profile"] == "lan_touch"
    assert snap["mac"] == "192.168.1.50"

    # Bye clears immediately
    st, rep = srv.process_packet({"t": "bye", "sid": sid}, "192.168.1.50", now_mono=100.2)
    assert st == 200 and rep["t"] == "bye_ack"
    assert lj.read_lan_snapshot(bg.DEFAULT_CONFIG, now=100.2, shm_path=shm) is None


def test_lan_joystick_deadzone_invert_and_brake_override():
  import os
  import tempfile
  from openpilot.tools.joystick import lan_joystick as lj

  with tempfile.TemporaryDirectory() as td:
    shm = os.path.join(td, "lan.bin")
    srv = lj.LanJoystickServer(shm_path=shm)
    sid = srv.create_session("192.168.1.55", "GRT Portal", now_mono=200.0)["sid"]

    # NaN rejected without updating shm
    st, rep = srv.process_packet({"t": "joy", "sid": sid, "seq": 1, "steer": float("nan")}, "192.168.1.55", now_mono=200.1)
    assert st == 400 and rep["code"] == "bad_value"
    assert lj.read_lan_snapshot(bg.DEFAULT_CONFIG, now=200.1, shm_path=shm) is None

    # Valid raw gamepad packet with gas + brake simultaneously -> brake wins unconditionally
    st, _ = srv.process_packet({
      "t": "joy", "sid": sid, "seq": 20, "steer": 0.5, "gas": 0.9, "brake": 0.4,
      "deadman": True, "raw": True, "mode": "gamepad", "dev": "GRT Portal · Pro Controller",
    }, "192.168.1.55", now_mono=200.2)
    assert st == 200

    # Stale out-of-order seq dropped (15 < 20 and not reset)
    st, rep = srv.process_packet({
      "t": "joy", "sid": sid, "seq": 15, "steer": -0.9, "gas": 0.5, "brake": 0.0,
      "raw": True, "mode": "gamepad",
    }, "192.168.1.55", now_mono=200.25)
    assert st == 200 and rep["seq"] == 20

    cfg = {**bg.DEFAULT_CONFIG, "deadzone_pct": 10, "expo_pct": 0, "steer_invert": True}
    snap = lj.read_lan_snapshot(cfg, now=200.3, shm_path=shm)
    assert snap is not None
    assert snap["profile"] == "lan_gamepad"
    # raw=True applies deadzone 10% then steer_invert flips sign
    expected_steer = -bg.apply_deadzone_and_expo(0.5, 10, 0)
    assert snap["steer_norm"] == pytest.approx(expected_steer, abs=1e-3)
    assert snap["gas_norm"] == 0.0
    assert snap["brake_norm"] == pytest.approx(0.4, abs=1e-3)
    assert snap["gb_norm"] == pytest.approx(-0.4, abs=1e-3)


def test_lan_joystick_watchdog_timeout():
  import os
  import tempfile
  from openpilot.tools.joystick import lan_joystick as lj

  class _DummyPad:
    def read(self, cfg, now=None):
      return {"connected": False, "name": "", "mac": "", "profile": "", "path": "",
              "steer_norm": 0.0, "gas_norm": 0.0, "brake_norm": 0.0, "gb_norm": 0.0,
              "deadman_held": False, "engage_pressed": False, "cancel_pressed": False, "error": ""}

  with tempfile.TemporaryDirectory() as td:
    shm = os.path.join(td, "lan.bin")
    lj.write_lan_state(
      seq=1, raw_steer=0.8, gas=0.5, brake=0.0, deadman_held=True,
      engage_pressed=False, cancel_pressed=False, updated_mono_ns=int(50.0 * 1e9), shm_path=shm,
    )
    assert lj.read_lan_snapshot(bg.DEFAULT_CONFIG, now=50.20, shm_path=shm) is not None
    assert lj.read_lan_snapshot(bg.DEFAULT_CONFIG, now=50.26, shm_path=shm) is None
    comb = bg.read_combined_joystick(_DummyPad(), bg.DEFAULT_CONFIG, now=50.30, lan_shm_path=shm)
    assert comb["connected"] is False


def test_combined_joystick_safety_union():
  import os
  import tempfile
  from openpilot.tools.joystick import lan_joystick as lj

  class _FakeEvdev:
    def __init__(self, snap):
      self._snap = snap
    def read(self, cfg, now=None):
      return dict(self._snap)

  with tempfile.TemporaryDirectory() as td:
    shm = os.path.join(td, "lan.bin")
    lj.write_lan_state(
      seq=1, raw_steer=0.6, gas=0.7, brake=0.0, deadman_held=True,
      engage_pressed=False, cancel_pressed=False, updated_mono_ns=int(80.0 * 1e9), shm_path=shm,
    )
    ev = _FakeEvdev({
      "connected": True, "name": "BT Pad", "mac": "AA:BB:CC:DD:EE:FF", "profile": "generic",
      "steer_norm": -0.2, "gas_norm": 0.0, "brake_norm": 0.55, "gb_norm": -0.55,
      "deadman_held": False, "engage_pressed": False, "cancel_pressed": True, "error": "",
    })
    comb = bg.read_combined_joystick(ev, bg.DEFAULT_CONFIG, now=80.05, lan_shm_path=shm)
    assert comb["connected"] is True
    assert comb["transport"] == "lan_udp"
    assert comb["steer_norm"] == pytest.approx(0.6, abs=1e-3)
    assert comb["cancel_pressed"] is True
    assert comb["gas_norm"] == 0.0
    assert comb["brake_norm"] == pytest.approx(0.55, abs=1e-3)
    assert comb["gb_norm"] == pytest.approx(-0.55, abs=1e-3)
