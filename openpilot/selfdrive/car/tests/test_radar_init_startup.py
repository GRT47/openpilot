"""Verify classic-CAN Hyundai radar-track startup cycle breaking and radarcan startup drain."""
import ast
from pathlib import Path
from types import SimpleNamespace as NS
import unittest

from opendbc.car.hyundai.values import HyundaiExtFlags, HyundaiFlags


CARD_PATH = Path(__file__).resolve().parents[1] / "card.py"
RADARCAN_PATH = Path(__file__).resolve().parents[2] / "carrot" / "radar" / "radarcan.py"


def _load_card_startup_helpers():
  tree = ast.parse(CARD_PATH.read_text(encoding="utf-8"))
  const_node = next(
    n for n in tree.body
    if isinstance(n, ast.Assign)
    and any(isinstance(t, ast.Name) and t.id == "RADAR_INIT_READY_SERVICES" for t in n.targets)
  )
  helper_node = next(
    n for n in tree.body
    if isinstance(n, ast.FunctionDef) and n.name == "radar_tracks_need_car_init"
  )
  car_cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Car")
  step_node = next(n for n in car_cls.body if isinstance(n, ast.FunctionDef) and n.name == "step")
  ns = {
    "REPLAY": False,
    "car": NS(CarParams=object),
    "CAN_BACKEND": "test",
    "EventName": NS(selfdriveInitializing="selfdriveInitializing"),
    "time": NS(thread_time=lambda: 0.0, monotonic_ns=lambda: 1_000_000),
    "cloudlog": NS(warning=lambda *a, **k: None),
  }
  exec(compile(ast.Module(body=[const_node, helper_node, step_node], type_ignores=[]), str(CARD_PATH), "exec"), ns)
  return ns["RADAR_INIT_READY_SERVICES"], ns["radar_tracks_need_car_init"], ns["step"]


def _cp(**overrides):
  base = dict(
    brand="hyundai",
    passive=False,
    radarUnavailable=False,
    flags=int(HyundaiFlags.EV | HyundaiFlags.MANDO_RADAR),
    extFlags=int(HyundaiExtFlags.NAVI_CLUSTER | HyundaiExtFlags.HAS_LFAHDA),
    dashcamOnly=False,
    openpilotLongitudinalControl=True,
  )
  base.update(overrides)
  return NS(**base)


class TestRadarInitStartup(unittest.TestCase):
  def test_radar_tracks_need_car_init_matches_hyundai_uds_radar_cars(self):
    _, pred, _ = _load_card_startup_helpers()
    self.assertTrue(pred(_cp(), 3, replay=False))
    self.assertTrue(pred(_cp(), 1, replay=False))
    self.assertFalse(pred(_cp(), 0, replay=False))
    self.assertFalse(pred(_cp(), 3, replay=True))
    self.assertFalse(pred(_cp(brand="toyota"), 3, replay=False))
    self.assertFalse(pred(_cp(passive=True), 3, replay=False))
    self.assertFalse(pred(_cp(radarUnavailable=True), 3, replay=False))
    self.assertFalse(pred(_cp(flags=int(HyundaiFlags.CANFD)), 3, replay=False))
    self.assertFalse(pred(_cp(flags=int(HyundaiFlags.PEDAL_INTERCEPTOR)), 3, replay=False))
    self.assertFalse(pred(_cp(extFlags=int(HyundaiExtFlags.BOSCH_RADAR)), 3, replay=False))

  def test_card_step_breaks_hyundai_radar_init_cycle_and_latches(self):
    services, _, step = _load_card_startup_helpers()
    controls_calls = []
    outer = self

    class FakeSM(dict):
      def __init__(self):
        super().__init__(
          onroadEvents=[NS(name="selfdriveInitializing")],
          carControl=NS(enabled=False),
        )
        self.seen = {s: True for s in (*services, "onroadEvents")}
        self.healthy = False

      def all_checks(self, svc_list):
        outer.assertEqual(tuple(svc_list), services)
        return self.healthy

    sm = FakeSM()
    cs = NS(canValid=True, buttonEvents=[])
    stage_names = ("publish", "total")
    self_obj = NS(
      apply_detail={},
      state_update=lambda: cs,
      cruise_main_toggle=NS(update=lambda *a: False),
      state_publish=lambda _cs: None,
      card_diag_stage_names=stage_names,
      card_diag_stage_current=dict.fromkeys(stage_names, 0),
      card_diag_recv_ns=500_000,
      sm=sm,
      CP=_cp(),
      radar_tracks_need_car_init=True,
      initialized_prev=False,
      CS_prev=None,
      controls_update=lambda _cs, _cc: controls_calls.append((_cs, _cc)),
      v_cruise_helper=NS(frame=1, runtime_timing={}),
      runtime_diagnostics=NS(record=lambda **kw: None),
    )

    # Before non-radar services are healthy, CI.init()/controls_update must wait.
    step(self_obj)
    self.assertEqual(controls_calls, [])
    self.assertFalse(self_obj.initialized_prev)

    # Invalid CAN still blocks early CI.init() even if services report healthy.
    sm.healthy = True
    cs.canValid = False
    step(self_obj)
    self.assertEqual(controls_calls, [])
    self.assertFalse(self_obj.initialized_prev)

    # Once CAN and all non-radar control/model services are healthy, controls_update
    # runs while selfdriveInitializing is still present, and stays latched.
    cs.canValid = True
    step(self_obj)
    self.assertEqual(len(controls_calls), 1)
    self.assertTrue(self_obj.initialized_prev)

    sm.healthy = False
    step(self_obj)
    self.assertEqual(len(controls_calls), 2)
    self.assertTrue(self_obj.initialized_prev)

  def test_non_radar_init_car_still_waits_for_selfdrive_initializing_to_clear(self):
    services, _, step = _load_card_startup_helpers()
    controls_calls = []

    class FakeSM(dict):
      def __init__(self):
        super().__init__(
          onroadEvents=[NS(name="selfdriveInitializing")],
          carControl=NS(enabled=False),
        )
        self.seen = {s: True for s in (*services, "onroadEvents")}

      def all_checks(self, svc_list):
        return True

    sm = FakeSM()
    cs = NS(canValid=True, buttonEvents=[])
    self_obj = NS(
      apply_detail={},
      state_update=lambda: cs,
      cruise_main_toggle=NS(update=lambda *a: False),
      state_publish=lambda _cs: None,
      card_diag_stage_names=("publish",),
      card_diag_stage_current={"publish": 0},
      card_diag_recv_ns=500_000,
      sm=sm,
      CP=_cp(flags=int(HyundaiFlags.CANFD)),
      radar_tracks_need_car_init=False,
      initialized_prev=False,
      CS_prev=None,
      controls_update=lambda _cs, _cc: controls_calls.append(1),
      v_cruise_helper=NS(frame=1, runtime_timing={}),
      runtime_diagnostics=NS(record=lambda **kw: None),
    )

    step(self_obj)
    self.assertEqual(controls_calls, [])
    self.assertFalse(self_obj.initialized_prev)

    sm["onroadEvents"] = []
    step(self_obj)
    self.assertEqual(len(controls_calls), 1)
    self.assertTrue(self_obj.initialized_prev)

  def test_radarcan_drains_preinit_socket_backlog_only_in_live_mode(self):
    tree = ast.parse(RADARCAN_PATH.read_text(encoding="utf-8"))
    main_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    guard = next(
      n for n in main_fn.body
      if isinstance(n, ast.If) and ast.unparse(n.test) == "not replay"
    )
    for is_replay, expected in ((False, ["can_sock_obj", "state_sock_obj"]), (True, [])):
      drained = []
      ns = {
        "replay": is_replay,
        "can_sock": "can_sock_obj",
        "state_sock": "state_sock_obj",
        "messaging": NS(drain_sock_raw=lambda sock: drained.append(sock)),
      }
      exec(compile(ast.Module(body=[guard], type_ignores=[]), str(RADARCAN_PATH), "exec"), ns)
      self.assertEqual(drained, expected)


if __name__ == "__main__":
  unittest.main()
