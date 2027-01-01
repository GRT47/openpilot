import json
import math
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

_ROOT = Path(__file__).resolve().parents[4]
if str(_ROOT) not in sys.path:
  sys.path.insert(0, str(_ROOT))

from openpilot.selfdrive.carrot import reality_view as rv  # noqa: E402
from tools.jetlink import reality_view_aux as rv_aux  # noqa: E402


def _make_mfc_triplet(hdr: int, d_m: float, v_rel: float, cls_raw: int, f1_ang: float, f2_ang: float, flags: int = 0x61):
  d12 = int(round(d_m * 10.0))
  v12 = int(round(v_rel * 10.0)) + 1000
  f0_u = 2000
  f1_u = int(round(f1_ang / rv.MFC_ANG_SCALE)) + 2000
  f2_u = int(round(f2_ang / rv.MFC_ANG_SCALE)) + 2000
  m0 = bytes([hdr, (d12 >> 4) & 0xFF, ((d12 & 0x0F) << 4) | ((v12 >> 8) & 0x0F), v12 & 0xFF, 0, 0, cls_raw & 0x0F, flags])
  m1 = bytes([hdr, (f0_u >> 4) & 0xFF, ((f0_u & 0x0F) << 4) | ((f1_u >> 8) & 0x0F), f1_u & 0xFF, (f2_u >> 4) & 0xFF, (f2_u & 0x0F) << 4, 0xFE, 0x20])
  return m0, m1


class TestRealityView(unittest.TestCase):
  def test_mfc_238_decode_and_sentinel(self):
    # Empty slot sentinel
    m0_empty = bytes.fromhex("030003e800000000")
    m1_empty = bytes.fromhex("037d07d07d000000")
    self.assertIsNone(rv.decode_mfc_238_triplet(m0_empty, m1_empty))

    # Header mismatch rejected
    m0, m1 = _make_mfc_triplet(0x21, 15.0, -2.0, 0x2, -0.05, 0.05)
    self.assertIsNone(rv.decode_mfc_238_triplet(m0, bytes([0x22]) + m1[1:]))

    # Bus (0x2), Car (0x1), Motorcycle (0x3), Pedestrian (0x5), Bike (0x6)
    expected = {1: rv.CLS_CAR, 2: rv.CLS_BUS, 3: rv.CLS_MOTO, 5: rv.CLS_PED, 6: rv.CLS_BIKE}
    for raw_c, uni_c in expected.items():
      a, b = _make_mfc_triplet(0x11, 20.0, 0.0, raw_c, -0.02, 0.06)
      dec = rv.decode_mfc_238_triplet(a, b)
      self.assertIsNotNone(dec)
      self.assertEqual(dec["cls"], uni_c)
      self.assertAlmostEqual(dec["x"], 19.1, delta=0.15)
      self.assertGreater(dec["y"], 0.0)  # positive center angle -> right (+Y)

  def test_fusion_nms_oncoming_and_jetson_override(self):
    tracker = rv.RealityViewTracker(dt=0.05)
    road = {
      "l": [[-5.0] * 10, [-1.7] * 10, [1.7] * 10, [5.0] * 10],
      "lp": [0.4, 0.9, 0.9, 0.4],
      "e": [[-8.0] * 10, [7.0] * 10],
      "p": [0.0] * 10,
    }
    cam = [
      {"x": 14.8, "y": 0.1, "vr": -1.0, "w": 1.85, "cls": rv.CLS_CAR},
      {"x": 22.0, "y": 3.2, "vr": 0.5, "w": 2.35, "cls": rv.CLS_BUS},
    ]
    # Duplicate radar returns near lead + static guardrail clutter + oncoming car
    radar = [
      (15.0, 0.05, -1.0),
      (15.4, 0.12, -1.0),   # duplicate behind lead -> must NMS dedup
      (25.0, 8.8, -10.0),   # outside right road edge -> must reject
      (28.0, -9.0, -22.0),  # oncoming across left divider (v_gnd = -12 m/s)
    ]
    leads = [(15.0, 0.05, -1.0)]

    for k in range(3):
      scene = tracker.step(
        now_s=10.0 + k * 0.05, v_ego=10.0, road=road, cam_objs=cam, radar_pts=radar, leads=leads,
      )

    # Expect exactly 3 stabilized objects: fused lead, bus, oncoming (no duplicate, no guardrail clutter)
    self.assertEqual(len(scene["o"]), 3)
    self.assertEqual(sum(1 for o in scene["o"] if o["lead"] == 1), 1)
    lead_obj = next(o for o in scene["o"] if o["lead"] == 1)
    self.assertEqual(lead_obj["src"], "F")
    bus_obj = next(o for o in scene["o"] if o["cls"] == rv.CLS_BUS)
    self.assertEqual(bus_obj["src"], "C")
    onc_obj = next(o for o in scene["o"] if o["y"] < -6.0)
    self.assertGreater(abs(onc_obj["yaw"]), 2.8)  # facing oncoming (~180 deg)

    # Inject Jetson auxiliary packet with a stopped cross-street car at +90 deg and road decals
    ok = tracker.update_jetson_aux({
      "type": "jetson_rv_aux",
      "o": [{"x": 42.0, "y": -10.5, "cls": rv.CLS_CAR, "yaw": math.pi / 2, "v": 0.0, "w": 1.88, "l": 4.5, "brk": 1}],
      "ar": [{"x": 20.0, "y": 0.0, "t": rv.ARROW_STRAIGHT, "rec": 1, "yaw": 0.0}],
      "sg": [{"x": 32.0, "y": 7.5, "st": rv.SIG_RED, "rem": 18}],
      "sl": [26.0],
    }, now_s=10.15)
    self.assertTrue(ok)

    scene_j = tracker.step(now_s=10.20, v_ego=10.0, road=road, cam_objs=cam, radar_pts=radar, leads=leads)
    self.assertEqual(scene_j["jetson"], 1)
    cross = next(o for o in scene_j["o"] if o["src"] == "J")
    self.assertAlmostEqual(cross["yaw"], math.pi / 2, delta=0.05)
    self.assertEqual(cross["brk"], 1)
    self.assertEqual(scene_j["ar"][0]["t"], rv.ARROW_STRAIGHT)
    self.assertEqual(scene_j["sg"][0]["st"], rv.SIG_RED)
    self.assertEqual(scene_j["sg"][0]["rem"], 18)

    # After TTL expiry (>0.45s), Jetson flags turn off cleanly
    scene_exp = tracker.step(now_s=10.75, v_ego=10.0, road=road, cam_objs=cam, radar_pts=radar, leads=leads)
    self.assertEqual(scene_exp["jetson"], 0)

  def test_tmap_navi_decals_and_rvb1_roundtrip(self):
    tracker = rv.RealityViewTracker()
    navi = {
      "road_limit_kph": 60,
      "lane": {
        "visible": True,
        "distance_m": 40,
        "current_lane": 2,
        "turn_info": [0x02, 0x08, 0x28],  # L, S, SR
        "available": [0, 1, 0],
      },
      "signal": {"visible": True, "distance_m": 45, "red_on": False, "green_on": True, "green_remain": 12, "left_on": False},
    }
    scene = tracker.step(now_s=5.0, v_ego=12.0, v_cruise_kph=60.0, steer_deg=2.5, ego_brake=0, active=1, navi=navi)
    arrow_types = {a["t"] for a in scene["ar"]}
    self.assertIn(rv.ARROW_LEFT, arrow_types)
    self.assertIn(rv.ARROW_STRAIGHT, arrow_types)
    self.assertIn(rv.ARROW_STRAIGHT_RIGHT, arrow_types)
    self.assertEqual(scene["sg"][0]["st"], rv.SIG_GREEN)
    self.assertEqual(scene["sg"][0]["rem"], 12)
    self.assertEqual(scene["ego"]["lim"], 60)

    # Add synthetic objects to verify RVB1 roundtrip & MTU <= 1400 bytes
    scene["o"] = [
      {"id": i + 1, "cls": rv.CLS_CAR if i % 3 else rv.CLS_BUS, "x": 8.0 + i * 3.0, "y": (i % 3 - 1) * 3.2,
       "yaw": 0.05 if i % 2 else -math.pi + 0.04, "v": 10.5, "w": 1.88, "l": 4.45, "brk": i % 2, "lead": 1 if i == 0 else 0, "src": "F"}
      for i in range(18)
    ]
    raw_bin = rv.encode_rvb1(scene)
    self.assertLessEqual(len(raw_bin), rv.RV_MAX_UDP_BYTES)
    dec = rv.decode_rvb1(raw_bin)
    self.assertEqual(dec["seq"], scene["seq"])
    self.assertEqual(dec["ego"]["lim"], 60)
    self.assertEqual(len(dec["o"]), 18)
    self.assertEqual(dec["o"][0]["lead"], 1)
    self.assertEqual(dec["o"][0]["src"], "F")
    self.assertAlmostEqual(dec["o"][0]["x"], 8.0, delta=0.02)
    self.assertEqual(len(dec["ar"]), len(scene["ar"]))
    self.assertEqual(dec["sg"][0]["st"], rv.SIG_GREEN)

    raw_json = rv.encode_json_frame(scene)
    self.assertLessEqual(len(raw_json), rv.RV_MAX_UDP_BYTES)

  def test_subscription_security_and_jetson_thermal_hysteresis(self):
    with tempfile.TemporaryDirectory() as td:
      srv = rv.RealityViewServer(
        snapshot_path=Path(td) / "snap.json",
        demand_path=Path(td) / "demand",
        enable_cereal=False,
      )
      # Reject broadcast, multicast, cellular NAT 10.x, and public IPs
      for bad_ip in ("255.255.255.255", "192.168.1.255", "224.0.0.1", "8.8.8.8", "10.12.34.56"):
        res = srv.handle_control_dict({"cmd": "subscribe", "format": "rvb1"}, (bad_ip, 50000))
        self.assertFalse(res["ok"])

      # Accept RFC1918 LAN and Tailscale CGNAT
      ack = srv.handle_control_dict({"cmd": "subscribe", "format": "rvb1", "hz": 20, "reply_port": 7705}, ("192.168.1.50", 51234))
      self.assertTrue(ack["ok"])
      self.assertEqual(ack["dest_port"], 7705)
      self.assertTrue(srv._has_demand(time.monotonic()))

      un = srv.handle_control_dict({"cmd": "unsubscribe", "reply_port": 7705}, ("192.168.1.50", 51234))
      self.assertTrue(un["ok"])
      self.assertTrue(un["removed"])
      self.assertFalse(srv._has_demand(time.monotonic()))

    # Jetson thermal hysteresis check
    self.assertEqual(rv_aux.compute_target_hz(62.0, False, demand_active=True), (10, False))
    self.assertEqual(rv_aux.compute_target_hz(62.0, False, demand_active=False), (0, False))
    self.assertEqual(rv_aux.compute_target_hz(77.0, False, demand_active=True), (5, False))
    self.assertEqual(rv_aux.compute_target_hz(83.0, False, demand_active=True), (0, True))
    self.assertEqual(rv_aux.compute_target_hz(79.0, True, demand_active=True), (0, True))
    self.assertEqual(rv_aux.compute_target_hz(76.5, True, demand_active=True), (5, False))
    self.assertEqual(rv_aux.compute_target_hz(70.0, True, demand_active=True, slow_infer=True), (5, False))

  def test_mfc_assembler(self):
    asm = rv.Mfc238Assembler(max_age_s=0.1)
    m0, m1 = _make_mfc_triplet(0x05, 12.0, -0.5, 0x1, -0.04, 0.04)
    asm.update_can([
      SimpleNamespace(src=1, address=0x238, dat=m0),
      SimpleNamespace(src=1, address=0x239, dat=m1),
    ], now_s=1.0)
    self.assertEqual(len(asm.active(1.02)), 1)
    self.assertEqual(len(asm.active(1.25)), 0)


if __name__ == "__main__":
  unittest.main()
