#!/usr/bin/env python3

import math
import time
import numpy as np

from openpilot.cereal import messaging, car
from opendbc.car.vehicle_model import VehicleModel
from openpilot.common.realtime import DT_CTRL, Ratekeeper
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.tools.joystick.bt_gamepad import DEFAULT_CONFIG, LiveJoystickConfig

LongCtrlState = car.CarControl.Actuators.LongControlState
MAX_LAT_ACCEL = 3.0

_ANGLE_KP = 0.022
_ANGLE_KD = 0.0030
_ANGLE_STICTION = 0.06
_ANGLE_STICTION_DEADBAND_DEG = 0.8
_ANGLE_LAT_FF_GAIN = 0.22
_TORQUE_DROP_STEP = 0.10      # 100% -> 0% in 100ms when deadman released / disconnected
_ACCEL_DOWN_RATE = 6.0        # m/s^3
_ACCEL_UP_RATE = 2.5          # m/s^3
_DISCONNECT_DECEL = -1.0      # m/s^2 gentle stop on link loss
_STANDSTILL_HOLD_ACCEL = -0.60
_ACCEL_MIN = -3.5
_ACCEL_MAX = 2.0
_FRESH_TIMEOUT_S = 0.20


class JoystickActuatorController:
  """Safe angle/torque steering and longitudinal controller for gamepad testing."""

  def __init__(self, CP, VM, config_loader=None) -> None:
    self.CP = CP
    self.VM = VM
    self.config_loader = config_loader if config_loader is not None else LiveJoystickConfig()
    self.cmd_accel = 0.0
    self.cmd_torque = 0.0
    self.target_angle_deg = 0.0

  def _parse_input(self, fresh: bool, axes, buttons, cfg: dict) -> tuple[bool, bool, bool, float, float]:
    if not fresh:
      return False, False, False, 0.0, 0.0
    gb = float(np.clip(axes[0], -1.0, 1.0)) if len(axes) >= 1 else 0.0
    steer_in = float(np.clip(axes[1], -1.0, 1.0)) if len(axes) >= 2 else 0.0
    if len(buttons) >= 4:
      connected = bool(buttons[0])
      deadman_held = bool(buttons[1])
      cancel_pressed = bool(buttons[2])
    else:
      connected = True
      deadman_held = not bool(cfg.get("deadman_required", True))
      cancel_pressed = False
    deadman_ok = connected and ((not bool(cfg.get("deadman_required", True))) or deadman_held)
    if not connected:
      gb = 0.0
      steer_in = 0.0
    return connected, deadman_ok, cancel_pressed, gb, steer_in

  def step(
    self,
    *,
    fresh: bool,
    axes,
    buttons,
    v_ego: float,
    standstill: bool,
    steering_angle_deg: float,
    steering_rate_deg: float,
    angle_offset_deg: float,
    roll: float,
    long_active: bool,
    lat_active: bool,
    dt: float = DT_CTRL,
    now: float | None = None,
  ) -> dict:
    cfg = self.config_loader.get(now) if hasattr(self.config_loader, "get") else dict(DEFAULT_CONFIG)
    dt_s = max(0.001, float(dt))
    connected, deadman_ok, cancel_pressed, gb, steer_in = self._parse_input(fresh, axes, buttons, cfg)

    # --- Longitudinal ---
    long_state = LongCtrlState.off
    resume = False
    if long_active:
      if not connected:
        raw_target_accel = _DISCONNECT_DECEL
      elif gb < -0.01:
        # Brake ALWAYS overrides deadman so releasing L1/LB never disables stopping.
        raw_target_accel = gb * (float(cfg["max_decel_mps2"]) * 0.1)
      elif gb > 0.01 and deadman_ok:
        v_kph = max(0.0, float(v_ego)) * 3.6
        cap_kph = float(cfg["max_speed_kph"])
        taper = float(np.interp(v_kph, [max(0.0, cap_kph - 2.5), cap_kph], [1.0, 0.0]))
        if v_kph > cap_kph + 1.5:
          raw_target_accel = -0.4
        else:
          raw_target_accel = gb * (float(cfg["max_accel_mps2"]) * 0.1) * taper
      else:
        raw_target_accel = 0.0

      v_stop = max(float(getattr(self.CP, "vEgoStopping", 0.25) or 0.25), 0.25)
      near_stop = (float(v_ego) <= v_stop) or bool(standstill)
      if near_stop and raw_target_accel <= 0.02:
        long_state = LongCtrlState.stopping
        desired_accel = min(raw_target_accel, _STANDSTILL_HOLD_ACCEL)
      else:
        long_state = LongCtrlState.pid
        desired_accel = raw_target_accel

      desired_accel = float(np.clip(desired_accel, _ACCEL_MIN, _ACCEL_MAX))
      if desired_accel < self.cmd_accel:
        self.cmd_accel = max(desired_accel, self.cmd_accel - _ACCEL_DOWN_RATE * dt_s)
      else:
        self.cmd_accel = min(desired_accel, self.cmd_accel + _ACCEL_UP_RATE * dt_s)
      self.cmd_accel = float(np.clip(self.cmd_accel, _ACCEL_MIN, _ACCEL_MAX))
      resume = self.cmd_accel > 0.02
    else:
      self.cmd_accel = 0.0
      long_state = LongCtrlState.off

    # --- Lateral ---
    target_curv = 0.0
    if lat_active:
      torque_cap = float(cfg["max_torque_pct"]) * 0.01
      max_curv_phys = MAX_LAT_ACCEL / max(float(v_ego) ** 2, 5.0)
      max_ang_phys = abs(math.degrees(self.VM.get_steer_from_curvature(max_curv_phys, float(v_ego), float(roll))))

      if not deadman_ok:
        drop = _TORQUE_DROP_STEP * (dt_s / DT_CTRL)
        if self.cmd_torque > 0.0:
          self.cmd_torque = max(0.0, self.cmd_torque - drop)
        elif self.cmd_torque < 0.0:
          self.cmd_torque = min(0.0, self.cmd_torque + drop)
        self.target_angle_deg = float(steering_angle_deg)
        target_curv = -float(self.VM.calc_curvature(
          math.radians(self.target_angle_deg - float(angle_offset_deg)), float(v_ego), float(roll)
        ))
      elif cfg.get("steer_mode", "angle") == "angle":
        eff_max_ang = min(float(cfg["max_steer_angle_deg"]), max_ang_phys)
        raw_target_ang = float(np.clip(steer_in, -1.0, 1.0)) * eff_max_ang
        prev_target = self.target_angle_deg
        max_step = float(cfg["max_steer_rate_deg_s"]) * dt_s
        self.target_angle_deg = float(np.clip(raw_target_ang, prev_target - max_step, prev_target + max_step))
        target_rate_deg_s = (self.target_angle_deg - prev_target) / dt_s

        ang_err = self.target_angle_deg - float(steering_angle_deg)
        rate_err = target_rate_deg_s - float(steering_rate_deg)
        stiction = (_ANGLE_STICTION * math.tanh(ang_err / 3.0)) if abs(ang_err) > _ANGLE_STICTION_DEADBAND_DEG else 0.0
        target_curv = -float(self.VM.calc_curvature(
          math.radians(self.target_angle_deg - float(angle_offset_deg)), float(v_ego), float(roll)
        ))
        a_lat_ff = (float(v_ego) ** 2) * (-target_curv)
        raw_tau = _ANGLE_KP * ang_err + _ANGLE_KD * rate_err + _ANGLE_LAT_FF_GAIN * a_lat_ff + stiction
        self.cmd_torque = float(np.clip(raw_tau, -torque_cap, torque_cap))
      else:
        self.cmd_torque = float(np.clip(steer_in * torque_cap, -torque_cap, torque_cap))
        self.target_angle_deg = self.cmd_torque * max_ang_phys
        target_curv = -float(self.VM.calc_curvature(
          math.radians(self.target_angle_deg - float(angle_offset_deg)), float(v_ego), float(roll)
        ))
    else:
      self.cmd_torque = 0.0
      self.target_angle_deg = float(steering_angle_deg)
      target_curv = -float(self.VM.calc_curvature(
        math.radians(self.target_angle_deg - float(angle_offset_deg)), float(v_ego), float(roll)
      ))

    return {
      "connected": connected,
      "deadman_ok": deadman_ok,
      "cancel": cancel_pressed,
      "resume": resume,
      "long_state": long_state,
      "accel": self.cmd_accel,
      "torque": self.cmd_torque,
      "target_angle_deg": self.target_angle_deg,
      "curvature": target_curv,
      "steer_mode": str(cfg.get("steer_mode", "angle")),
    }


def joystickd_thread():
  params = Params()
  cloudlog.info("joystickd is waiting for CarParams")
  CP = messaging.log_from_bytes(params.get("CarParams", block=True), car.CarParams)
  VM = VehicleModel(CP)
  controller = JoystickActuatorController(CP, VM)

  sm = messaging.SubMaster(['carState', 'onroadEvents', 'liveParameters', 'selfdriveState', 'testJoystick'], frequency=1. / DT_CTRL)
  pm = messaging.PubMaster(['carControl', 'controlsState'])

  rk = Ratekeeper(100, print_delay_threshold=None)
  while True:
    sm.update(0)
    now = time.monotonic()

    cs = sm['carState']
    lp = sm['liveParameters']
    ss = sm['selfdriveState']

    cc_msg = messaging.new_message('carControl')
    cc_msg.valid = True
    CC = cc_msg.carControl
    CC.enabled = ss.enabled
    CC.latActive = ss.active and not cs.steerFaultTemporary and not cs.steerFaultPermanent
    CC.longActive = CC.enabled and not any(e.overrideLongitudinal for e in sm['onroadEvents']) and CP.openpilotLongitudinalControl
    CC.cruiseControl.cancel = cs.cruiseState.enabled and (not CC.enabled or not CP.pcmCruise)
    CC.hudControl.leadDistanceBars = 2

    fresh = (
      sm.recv_frame['testJoystick'] > 0
      and (sm.frame - sm.recv_frame['testJoystick']) * DT_CTRL <= _FRESH_TIMEOUT_S
      and bool(sm.valid['testJoystick'])
    )
    out = controller.step(
      fresh=fresh,
      axes=sm['testJoystick'].axes if fresh else (),
      buttons=sm['testJoystick'].buttons if fresh else (),
      v_ego=float(cs.vEgo),
      standstill=bool(cs.standstill),
      steering_angle_deg=float(cs.steeringAngleDeg),
      steering_rate_deg=float(cs.steeringRateDeg),
      angle_offset_deg=float(lp.angleOffsetDeg),
      roll=float(lp.roll),
      long_active=bool(CC.longActive),
      lat_active=bool(CC.latActive),
      dt=DT_CTRL,
      now=now,
    )

    if out["cancel"]:
      CC.cruiseControl.cancel = True

    actuators = CC.actuators
    if CC.longActive:
      actuators.accel = float(out["accel"])
      actuators.aTarget = float(out["accel"])
      actuators.longControlState = out["long_state"]
      CC.cruiseControl.resume = bool(out["resume"])

    if CC.latActive:
      actuators.torque = float(out["torque"])
      actuators.steeringAngleDeg = float(out["target_angle_deg"])
      actuators.curvature = float(out["curvature"])

    pm.send('carControl', cc_msg)

    cs_msg = messaging.new_message('controlsState')
    cs_msg.valid = True
    controlsState = cs_msg.controlsState
    controlsState.lateralControlState.init('debugState')
    steer_angle_without_offset = math.radians(cs.steeringAngleDeg - lp.angleOffsetDeg)
    controlsState.curvature = -VM.calc_curvature(steer_angle_without_offset, cs.vEgo, lp.roll)
    pm.send('controlsState', cs_msg)

    rk.keep_time()


def main():
  joystickd_thread()


if __name__ == "__main__":
  main()
