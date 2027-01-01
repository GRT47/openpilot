import math
from types import SimpleNamespace

import numpy as np
import pytest

from openpilot.selfdrive.controls.lib.turn_limit import (
  DEFAULT_CONFIG,
  TurnAccelFactorAdjuster,
  TurnLimitSpeedLimiter,
  normalize_config,
)


def _make_model(
  *,
  speed: float = 10.0,
  curvature: float = 0.0,
  start_m: float = 0.0,
  length_m: float | None = None,
  lane_change_y: float = 0.0,
  spike_idx: int | None = None,
  spike_yaw: float = 0.0,
):
  n = 25
  s = np.linspace(0.0, length_m if length_m is not None else max(35.0, speed * 3.5), n)
  px = np.zeros(n)
  py = np.zeros(n)
  oz = np.zeros(n)
  orz = np.zeros(n)
  vx = np.full(n, speed)

  heading = 0.0
  for i in range(1, n):
    ds = s[i] - s[i - 1]
    if lane_change_y != 0.0:
      # Smooth S-curve lane change (~3.5m over 35m) with near-zero net heading delta
      t = s[i] / max(s[-1], 1e-3)
      py[i] = lane_change_y * 0.5 * (1.0 - math.cos(math.pi * min(1.0, max(0.0, t))))
      px[i] = s[i]
      dy_dx = lane_change_y * 0.5 * math.pi / max(s[-1], 1e-3) * math.sin(math.pi * min(1.0, max(0.0, t)))
      oz[i] = math.atan(dy_dx)
      d2y_dx2 = lane_change_y * 0.5 * (math.pi / max(s[-1], 1e-3)) ** 2 * math.cos(math.pi * min(1.0, max(0.0, t)))
      orz[i] = d2y_dx2 / ((1.0 + dy_dx * dy_dx) ** 1.5) * speed
    else:
      k = curvature if s[i] >= start_m else 0.0
      heading_mid = heading + 0.5 * k * ds
      px[i] = px[i - 1] + ds * math.cos(heading_mid)
      py[i] = py[i - 1] + ds * math.sin(heading_mid)
      heading += k * ds
      oz[i] = heading
      orz[i] = k * speed

  if spike_idx is not None and 0 <= spike_idx < n:
    orz[spike_idx] = spike_yaw
    py[spike_idx] += 1.5

  return SimpleNamespace(
    position=SimpleNamespace(x=px, y=py, z=np.zeros(n)),
    orientation=SimpleNamespace(z=oz),
    orientationRate=SimpleNamespace(z=orz),
    velocity=SimpleNamespace(x=vx),
  )


def _make_limiter(**cfg_overrides) -> TurnLimitSpeedLimiter:
  lim = TurnLimitSpeedLimiter()
  cfg = dict(DEFAULT_CONFIG)
  cfg["enabled"] = True
  cfg.update(cfg_overrides)
  lim._cfg = normalize_config(cfg)
  lim._last_check_t = 1e9
  lim._last_mtime_ns = 1
  return lim


def test_normalize_config_backward_compat_and_clamping():
  legacy = {
    "enabled": True,
    "speed_drop_enabled": True,
    "factor_start_angle_deg": 90,
    "factor_full_angle_deg": 95,
    "trigger_angle_deg": 80,
    "sat_torque_pct": 92,
  }
  out = normalize_config(legacy)
  assert out["pre_decel_enabled"] is True
  assert out["pre_angle_deg"] == 50
  assert out["pre_turn_lat_accel"] == 13
  assert out["pre_lead_sec"] == 18
  assert out["factor_full_angle_deg"] >= out["factor_start_angle_deg"] + 10

  clamped = normalize_config({"sat_torque_pct": 50, "pre_angle_deg": 10, "pre_lead_sec": 99})
  assert clamped["sat_torque_pct"] == 70
  assert clamped["pre_angle_deg"] == 35
  assert clamped["pre_lead_sec"] == 30


def test_pre_turn_deceleration_engages_before_wheel_turns():
  lim = _make_limiter()
  # R=12m sharp 90-deg turn starting 15m ahead while wheel is still straight (0 deg, 0% torque)
  model = _make_model(speed=10.0, curvature=1.0 / 12.0, start_m=15.0, length_m=38.0)

  v_cruise = 11.1  # 40 km/h
  v_ego = 8.5      # 30.6 km/h

  # Same model timestamp repeated twice must NOT confirm prematurely
  for _ in range(3):
    cap, ev = lim.update(
      v_cruise=v_cruise, v_ego=v_ego, angle_deg=0.0,
      torque_saturated=False, torque_output=0.0, lat_active=True,
      model_msg=model, model_mono_time=100, wheelbase=2.70, steer_ratio=13.6, now=1.0,
    )
    assert ev is None
    assert not lim.active
    assert cap == pytest.approx(v_cruise)

  # 2nd distinct model frame still waiting
  cap, ev = lim.update(
    v_cruise=v_cruise, v_ego=v_ego, angle_deg=0.0,
    torque_saturated=False, torque_output=0.0, lat_active=True,
    model_msg=model, model_mono_time=200, wheelbase=2.70, steer_ratio=13.6, now=1.05,
  )
  assert ev is None and not lim.active

  # 3rd distinct model frame triggers pre-turn deceleration ahead of steering wheel movement
  cap, ev = lim.update(
    v_cruise=v_cruise, v_ego=v_ego, angle_deg=0.0,
    torque_saturated=False, torque_output=0.0, lat_active=True,
    model_msg=model, model_mono_time=300, wheelbase=2.70, steer_ratio=13.6, now=1.10,
  )
  assert ev == "enter"
  assert lim.active is True
  assert lim.reason == "pre"
  assert lim.last_pre_estimate is not None
  assert lim.last_pre_estimate.eq_angle_deg > 100.0
  assert cap < v_ego


def test_no_false_positives_on_straight_gentle_curve_lane_change_spike_or_stopped():
  cases = [
    ("straight", _make_model(speed=25.0, curvature=0.0, length_m=45.0), 25.0),
    ("gentle_curve", _make_model(speed=20.0, curvature=0.008, length_m=45.0), 20.0),
    ("lane_change_s", _make_model(speed=18.0, lane_change_y=3.5, length_m=40.0), 18.0),
    ("yaw_spike", _make_model(speed=15.0, curvature=0.0, length_m=40.0, spike_idx=8, spike_yaw=4.0), 15.0),
    ("stopped_short", _make_model(speed=0.0, curvature=0.25, length_m=3.0), 0.2),
  ]
  for name, model, v_ego in cases:
    lim = _make_limiter()
    for i in range(6):
      cap, ev = lim.update(
        v_cruise=max(v_ego + 2.0, 11.1), v_ego=v_ego, angle_deg=0.0,
        torque_saturated=False, torque_output=0.0, lat_active=True,
        model_msg=model, model_mono_time=1000 + i * 50, wheelbase=2.70, steer_ratio=13.6, now=1.0,
      )
      assert not lim.active, f"false positive for {name}"
      assert ev is None, f"unexpected enter for {name}"
      assert cap == pytest.approx(max(v_ego + 2.0, 11.1))


def test_seamless_handoff_from_pre_to_sat_without_jump():
  lim = _make_limiter()
  model = _make_model(speed=8.0, curvature=1.0 / 12.0, start_m=10.0, length_m=35.0)
  vc = 11.1
  v_ego = 6.5

  for i in range(3):
    cap_pre, ev = lim.update(
      v_cruise=vc, v_ego=v_ego, angle_deg=20.0,
      torque_saturated=False, torque_output=0.2, lat_active=True,
      model_msg=model, model_mono_time=100 + i * 50, wheelbase=2.70, steer_ratio=13.6, now=1.0,
    )
  assert lim.active and lim.reason == "pre"
  prev_cap = cap_pre

  # Torque reaches 88% (>= 85% default) at 70 deg (>= 65 deg default) for 100ms (2x 50ms)
  for i in range(4):
    cap_sat, _ = lim.update(
      v_cruise=vc, v_ego=4.8, angle_deg=70.0,
      torque_saturated=False, torque_output=0.88, lat_active=True,
      model_msg=model, model_mono_time=300 + i * 50, wheelbase=2.70, steer_ratio=13.6, dt=0.05, now=1.0,
    )
    assert cap_sat <= prev_cap + 1e-6
    prev_cap = cap_sat

  assert lim.active and lim.reason == "sat"
  assert prev_cap < cap_pre


def test_driver_override_immediately_exits():
  lim = _make_limiter()
  model = _make_model(speed=9.0, curvature=1.0 / 10.0, start_m=12.0, length_m=35.0)
  vc = 11.1
  for i in range(3):
    lim.update(
      v_cruise=vc, v_ego=7.5, angle_deg=5.0,
      torque_saturated=False, torque_output=0.0, lat_active=True,
      model_msg=model, model_mono_time=100 + i * 50, wheelbase=2.70, steer_ratio=13.6, now=1.0,
    )
  assert lim.active

  for override in (
    {"gas_pressed": True},
    {"brake_pressed": True},
    {"steering_pressed": True},
    {"reset_state": True},
  ):
    lim2 = _make_limiter()
    for i in range(3):
      lim2.update(
        v_cruise=vc, v_ego=7.5, angle_deg=5.0,
        torque_saturated=False, torque_output=0.0, lat_active=True,
        model_msg=model, model_mono_time=100 + i * 50, wheelbase=2.70, steer_ratio=13.6, now=1.0,
      )
    assert lim2.active
    cap, ev = lim2.update(
      v_cruise=vc, v_ego=7.5, angle_deg=5.0,
      torque_saturated=False, torque_output=0.0, lat_active=True,
      model_msg=model, model_mono_time=300, wheelbase=2.70, steer_ratio=13.6, now=1.0, **override,
    )
    assert ev == "exit"
    assert not lim2.active
    assert cap == pytest.approx(vc)


def test_stage1_torque_factor_adjuster_scaling():
  adj = TurnAccelFactorAdjuster()
  cfg = dict(DEFAULT_CONFIG)
  cfg["enabled"] = True
  adj._cfg = normalize_config(cfg)
  adj._last_check_t = 1e9
  adj._last_mtime_ns = 1

  base_f, base_kf, base_fr = 2.30, 0.85, 0.05
  f0, kf0, fr0 = adj.update_torque_params(base_f, base_kf, base_fr, angle_deg=20.0, active=True, dt=0.5, now=1.0)
  assert f0 == pytest.approx(base_f)
  assert kf0 == pytest.approx(base_kf)
  assert fr0 == pytest.approx(base_fr)

  for _ in range(100):
    f1, kf1, fr1 = adj.update_torque_params(base_f, base_kf, base_fr, angle_deg=130.0, active=True, dt=0.01, now=1.0)
  assert f1 < base_f
  assert kf1 > base_kf
  assert fr1 > base_fr
  assert f1 >= 1.0
