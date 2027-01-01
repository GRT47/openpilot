#!/usr/bin/env python3
import argparse
import json
import os
import tempfile
import threading
import time
import uuid
import numpy as np

from openpilot.cereal import messaging
from openpilot.common.params import Params
from openpilot.common.realtime import Ratekeeper
from openpilot.tools.joystick.bt_gamepad import (
  LIVE_STATUS_PATH,
  LiveJoystickConfig,
  UniversalGamepad,
  read_combined_joystick,
)
from openpilot.tools.lib.kbhit import KBHit

EXPO = 0.4
JOYSTICK_CRUISE_PATH = "/dev/shm/carrot-bluetooth/joystick_cruise.json"


def _atomic_write_json(path: str, data: dict) -> None:
  parent = os.path.dirname(path)
  os.makedirs(parent, exist_ok=True)
  payload = json.dumps(data, ensure_ascii=False)
  fd, tmp_path = tempfile.mkstemp(prefix=".btjoy_", suffix=".tmp", dir=parent)
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
      f.write(payload)
      f.flush()
    os.replace(tmp_path, path)
  finally:
    if os.path.exists(tmp_path):
      try:
        os.unlink(tmp_path)
      except OSError:
        pass


class JoystickCruiseEmitter:
  """Publishes rising-edge A/B cruise actions consumed by cruise.py CommandReader('joystick_cruise')."""

  def __init__(self, path: str = JOYSTICK_CRUISE_PATH) -> None:
    self.path = path
    self.session = uuid.uuid4().hex[:10]
    self.seq = 0
    self.events: list[dict] = []
    self._prev_cancel = False
    self._prev_engage = False

  def update(self, snap: dict, cfg: dict, now: float | None = None) -> str | None:
    t = time.monotonic() if now is None else float(now)
    connected = bool(snap.get("connected", False))
    cancel = bool(snap.get("cancel_pressed", False))
    engage = bool(snap.get("engage_pressed", False))
    brake = float(snap.get("brake_norm", 0.0))
    deadman_ok = (not bool(cfg.get("deadman_required", True))) or bool(snap.get("deadman_held", False))

    action = None
    if connected and cancel and not self._prev_cancel:
      action = "cancel"
    elif connected and engage and not self._prev_engage and brake < 0.05 and deadman_ok:
      action = "decelCruise"

    self._prev_cancel = cancel if connected else False
    self._prev_engage = engage if connected else False

    if action is not None:
      self.seq += 1
      self.events = [e for e in self.events if 0.0 <= t - e["time"] <= 1.0][-15:]
      self.events.append({
        "id": f"{self.session}:{self.seq}",
        "time": t,
        "action": action,
        "address": snap.get("mac") or "gamepad",
        "hold": None,
        "repeat": False,
      })
      try:
        _atomic_write_json(self.path, {"events": self.events})
      except OSError:
        pass
    return action


class Keyboard:
  def __init__(self):
    self.kb = KBHit()
    self.axis_increment = 0.05  # 5% of full actuation each key press
    self.axes_map = {'w': 'gb', 's': 'gb',
                     'a': 'steer', 'd': 'steer'}
    self.axes_values = {'gb': 0., 'steer': 0.}
    self.axes_order = ['gb', 'steer']
    self.cancel = False

  def update(self):
    key = self.kb.getch().lower()
    self.cancel = False
    if key == 'r':
      self.axes_values = dict.fromkeys(self.axes_values, 0.)
    elif key == 'c':
      self.cancel = True
    elif key in self.axes_map:
      axis = self.axes_map[key]
      incr = self.axis_increment if key in ['w', 'a'] else -self.axis_increment
      self.axes_values[axis] = float(np.clip(self.axes_values[axis] + incr, -1, 1))
    else:
      return False
    return True


def keyboard_send_thread(keyboard: Keyboard):
  pm = messaging.PubMaster(['testJoystick'])
  rk = Ratekeeper(100, print_delay_threshold=None)
  while True:
    if rk.frame % 20 == 0:
      print('\n' + ', '.join(f'{name}: {round(v, 3)}' for name, v in keyboard.axes_values.items()))
    joystick_msg = messaging.new_message('testJoystick')
    joystick_msg.valid = True
    joystick_msg.testJoystick.axes = [keyboard.axes_values[ax] for ax in keyboard.axes_order]
    joystick_msg.testJoystick.buttons = [True, True, bool(keyboard.cancel), False]
    pm.send('testJoystick', joystick_msg)
    rk.keep_time()


def gamepad_loop():
  pm = messaging.PubMaster(['testJoystick'])
  live_cfg = LiveJoystickConfig()
  gamepad = UniversalGamepad()
  cruise_emitter = JoystickCruiseEmitter()
  rk = Ratekeeper(100, print_delay_threshold=None)

  try:
    while True:
      now = time.monotonic()
      cfg = live_cfg.get(now)
      snap = read_combined_joystick(gamepad, cfg, now=now)
      cruise_emitter.update(snap, cfg, now=now)

      joystick_msg = messaging.new_message('testJoystick')
      joystick_msg.valid = bool(snap["connected"])
      joystick_msg.testJoystick.axes = [float(snap["gb_norm"]), float(snap["steer_norm"])]
      joystick_msg.testJoystick.buttons = [
        bool(snap["connected"]),
        bool(snap["deadman_held"]),
        bool(snap["cancel_pressed"]),
        bool(snap["engage_pressed"]),
      ]
      pm.send('testJoystick', joystick_msg)

      if rk.frame % 10 == 0:
        status = dict(snap)
        status["monotonic"] = now
        try:
          _atomic_write_json(LIVE_STATUS_PATH, status)
        except OSError:
          pass
      rk.keep_time()
  finally:
    gamepad.close()


def joystick_control_thread(keyboard=None):
  Params().put_bool('JoystickDebugMode', True)
  if keyboard is not None:
    threading.Thread(target=keyboard_send_thread, args=(keyboard,), daemon=True).start()
    while True:
      keyboard.update()
  else:
    gamepad_loop()


def main():
  gamepad_loop()


if __name__ == '__main__':
  parser = argparse.ArgumentParser(description='Publishes events from a Bluetooth/USB gamepad or keyboard to test vehicle controls.',
                                   formatter_class=argparse.ArgumentDefaultsHelpFormatter)
  parser.add_argument('--keyboard', action='store_true', help='Use your keyboard instead of a gamepad')
  args = parser.parse_args()

  if not Params().get_bool("IsOffroad") and "ZMQ" not in os.environ:
    print("The car must be off before running joystick_control.")
    exit()

  print()
  if args.keyboard:
    print('Gas/brake control: `W` and `S` keys')
    print('Steering control: `A` and `D` keys')
    print('Buttons: `R` resets axes, `C` cancels cruise control')
    joystick_control_thread(Keyboard())
  else:
    print('Universal Bluetooth/USB gamepad mode active.')
    print('Use GRT Config -> 조이스틱 tab to pair/monitor and adjust limits.')
    joystick_control_thread(None)
