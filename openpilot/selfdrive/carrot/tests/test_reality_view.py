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
from openpilot.selfdrive.carrot import vehicle_telemetry as vt  # noqa: E402
from tools.jetlink import reality_view_aux as rv_aux  # noqa: E402


def _pack_le(pairs: list[tuple[int, int, int]]) -> bytes:
  val = 0
  for start, length, field in pairs:
    val |= (field & ((1 << length) - 1)) << start
  return val.to_bytes(8, "little")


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

  def test_vehicle_telemetry_niro_ev_can_decode(self):
    col = vt.VehicleTelemetryCollector(ttl_s=1.5)
    cgw1 = _pack_le([
      (8, 2, 1),    # DrvDrSw (FL open)
      (10, 2, 0),   # DrvSeatBeltSw (unlatched)
      (12, 2, 1),   # TrunkTgSw (open)
      (17, 2, 0),   # HoodSw
      (19, 2, 0),   # TurnSigLh
      (25, 1, 1),   # WiperLowSw -> wiper=2
      (31, 1, 1),   # HeadLampLow
      (32, 1, 1),   # HeadLampHigh
      (33, 2, 1),   # HazardSw
      (35, 1, 0),   # AstDrSw
      (38, 2, 3),   # LightSwState = AUTO
      (40, 1, 1),   # Frt_Fog_Act
      (62, 2, 1),   # TurnSigRh (blinking right)
    ])
    cgw2 = _pack_le([
      (16, 1, 1),   # AutoLightValue (dark)
      (21, 1, 1),   # RearFogAct
      (23, 1, 1),   # RRDrSw (open)
      (24, 1, 0),   # RLDrSw
      (25, 1, 1),   # IntTailAct
    ])
    tcs13 = _pack_le([(11, 1, 1), (53, 1, 0)])
    b4a9 = bytes([0, 0, 0, 0, 0, 0, 0, 0x60])  # brake + reverse bits
    epb11 = _pack_le([(19, 3, 2)])[:7]
    tcs15 = _pack_le([(29, 3, 2)])[:4]
    ev_info = _pack_le([(17, 7, 99)])
    tpms11 = bytes([0, 0, 40, 39, 40, 255])  # RR=255 sentinel must become None
    d595 = bytes([0, 0]) + int(242).to_bytes(2, "little", signed=True) + int(4029).to_bytes(2, "little") + b"\x00\x00"
    d5c1 = bytes.fromhex("c9010000520f030a")

    col.update_can([
      SimpleNamespace(src=0, address=0x541, dat=cgw1),
      SimpleNamespace(src=0, address=0x553, dat=cgw2),
      SimpleNamespace(src=0, address=0x394, dat=tcs13),
      SimpleNamespace(src=0, address=0x4A9, dat=b4a9),
      SimpleNamespace(src=0, address=0x490, dat=epb11),
      SimpleNamespace(src=0, address=0x507, dat=tcs15),
      SimpleNamespace(src=0, address=0x50B, dat=ev_info),
      SimpleNamespace(src=0, address=0x593, dat=tpms11),
      SimpleNamespace(src=0, address=0x595, dat=d595),
      SimpleNamespace(src=0, address=0x5C1, dat=d5c1),
    ], now_s=10.0)

    cs = SimpleNamespace(
      gearShifter="drive",
      gearStep=0,
      vEgo=12.0,
      aEgo=-1.25,
      steeringAngleDeg=-14.5,
      steeringPressed=True,
      steeringTorque=2.1,
      steeringTouch=SimpleNamespace(valid=True, touched=True),
      gas=0.0,
      gasPressed=False,
      brake=0.0,
      brakePressed=False,  # SCC automated braking -> lamp must still be True via 0x394/0x4A9!
      brakeLights=False,
      regenBraking=True,
      brakeHoldActive=False,
      parkingBrake=False,
      standstill=False,
      doorOpen=False,
      seatbeltUnlatched=False,
      leftBlindspot=True,
      rightBlindspot=False,
      pcmCruiseGap=3,
      leftBlinker=False,
      rightBlinker=True,
      blinkerLamp=2,
      charging=False,
      fuelGauge=0.0,
      tpms=SimpleNamespace(fl=0.0, fr=0.0, rl=0.0, rr=0.0),
    )

    snap = col.build_snapshot(10.2, is_onroad=True, car_state=cs, road_limit_kph=60)
    lamps = snap["lamps"]
    veh = snap["vehicle"]
    bits = snap["lamp_bits"]

    self.assertTrue(lamps["head_low"])
    self.assertTrue(lamps["head_high"])
    self.assertTrue(lamps["tail"])
    self.assertTrue(lamps["brake"])
    self.assertTrue(lamps["reverse"])
    self.assertTrue(lamps["right_lamp"])
    self.assertTrue(lamps["hazard"])
    self.assertTrue(lamps["fog_front"])
    self.assertTrue(lamps["fog_rear"])
    self.assertTrue(lamps["auto_dark"])
    self.assertEqual(lamps["light_sw"], 3)
    for flag in (
      vt.LAMP_HEAD_LOW, vt.LAMP_HEAD_HIGH, vt.LAMP_TAIL, vt.LAMP_BRAKE,
      vt.LAMP_RIGHT_BLINKER, vt.LAMP_RIGHT_LIT, vt.LAMP_HAZARD,
      vt.LAMP_REVERSE, vt.LAMP_FOG_FRONT, vt.LAMP_FOG_REAR,
      vt.LAMP_AUTO_SW, vt.LAMP_AUTO_DARK,
    ):
      self.assertTrue(bits & flag, hex(flag))

    self.assertEqual(veh["gear"], "D")
    self.assertTrue(veh["auto_hold"])
    self.assertTrue(veh["parking_brake"])
    self.assertTrue(veh["bsm_left"])
    self.assertFalse(veh["bsm_right"])
    self.assertTrue(veh["doors"]["fl"])
    self.assertFalse(veh["doors"]["fr"])
    self.assertFalse(veh["doors"]["rl"])
    self.assertTrue(veh["doors"]["rr"])
    self.assertTrue(veh["doors"]["trunk"])
    self.assertFalse(veh["doors"]["hood"])
    self.assertTrue(veh["seatbelt_unlatched"])
    self.assertEqual(veh["wiper"], 2)
    self.assertEqual(veh["ev"]["soc_pct"], 99.0)
    self.assertAlmostEqual(veh["ev"]["hv_v"], 402.9, delta=0.05)
    self.assertAlmostEqual(veh["ev"]["hv_a"], 24.2, delta=0.05)
    self.assertAlmostEqual(veh["ev"]["hv_kw"], 9.75, delta=0.05)
    self.assertEqual(veh["ev"]["regen_level"], 3)
    self.assertEqual(veh["tpms_psi"], {"fl": 40.0, "fr": 39.0, "rl": 40.0, "rr": None})

    # Negative regen current on 0x595
    d595_neg = bytes([0, 0]) + int(-125).to_bytes(2, "little", signed=True) + int(4000).to_bytes(2, "little") + b"\x00\x00"
    col.update_can([SimpleNamespace(src=0, address=0x595, dat=d595_neg)], now_s=10.3)
    snap_neg = col.build_snapshot(10.3, is_onroad=True, car_state=cs, road_limit_kph=60)
    self.assertAlmostEqual(snap_neg["vehicle"]["ev"]["hv_kw"], -5.0, delta=0.05)

    # CAN TTL expiry clears raw lamp bits cleanly
    snap_exp = col.build_snapshot(12.5, is_onroad=True, car_state=cs, road_limit_kph=60)
    self.assertFalse(snap_exp["lamps"]["head_low"])
    self.assertFalse(snap_exp["lamps"]["fog_front"])
    self.assertIsNone(snap_exp["vehicle"]["ev"]["hv_kw"])

    # Offroad reset clears state
    col.reset()
    snap_off = col.build_snapshot(12.6, is_onroad=False, car_state=None)
    self.assertEqual(snap_off["lamp_bits"], 0)
    self.assertEqual(snap_off["vehicle"]["gear"], "U")

  def test_rvb1_ego_ext_roundtrip_and_legacy_compat(self):
    tracker = rv.RealityViewTracker()
    ego_extra = {
      "lamps": (
        vt.LAMP_HEAD_LOW | vt.LAMP_TAIL | vt.LAMP_BRAKE |
        vt.LAMP_RIGHT_BLINKER | vt.LAMP_RIGHT_LIT | vt.LAMP_AUTO_SW | vt.LAMP_AUTO_DARK
      ),
      "lsw": 3,
      "g": "D",
      "gap": 3,
      "hold": 1,
      "epb": 0,
      "bsm": 2,  # right BSM
      "door": 0x41,  # FL + any
      "belt": 0,
      "wip": 2,
      "gas": 18,
      "gp": 1,
      "bp": 0,
      "rb": 1,
      "sp": 1,
      "ss": 0,
      "chg": 0,
      "a": -0.85,
      "soc": 87.5,
      "kw": -12.4,
      "rgn": 3,
      "tpms": [40.0, 39.0, 40.0, 35.0],
    }
    scene = tracker.step(
      now_s=20.0, v_ego=15.0, v_cruise_kph=70.0, steer_deg=-3.2, ego_brake=1, active=1, ego_extra=ego_extra,
    )
    raw = rv.encode_rvb1(scene)
    self.assertLessEqual(len(raw), rv.RV_MAX_UDP_BYTES)
    self.assertEqual(len(raw), 32 + 144 + 16)
    self.assertTrue(raw[5] & rv.RVB1_FLAG_EGO_EXT)

    dec = rv.decode_rvb1(raw)
    ego = dec["ego"]
    self.assertEqual(ego["lamps"], ego_extra["lamps"])
    self.assertEqual(ego["g"], "D")
    self.assertEqual(ego["lsw"], 3)
    self.assertEqual(ego["wip"], 2)
    self.assertEqual(ego["hold"], 1)
    self.assertEqual(ego["epb"], 0)
    self.assertEqual(ego["bsm"], 2)
    self.assertEqual(ego["door"], 0x41)
    self.assertEqual(ego["gp"], 1)
    self.assertEqual(ego["rb"], 1)
    self.assertEqual(ego["sp"], 1)
    self.assertEqual(ego["gap"], 3)
    self.assertEqual(ego["rgn"], 3)
    self.assertAlmostEqual(ego["soc"], 87.5, delta=0.5)
    self.assertAlmostEqual(ego["a"], -0.85, delta=0.02)
    self.assertAlmostEqual(ego["kw"], -12.4, delta=0.15)
    self.assertEqual(ego["tpms"], [40.0, 39.0, 40.0, 35.0])

    # Strip trailing 16B and clear EGO_EXT flag to verify legacy 176B RVB1 compatibility
    legacy = bytearray(raw[:-16])
    legacy[5] &= ~rv.RVB1_FLAG_EGO_EXT
    dec_leg = rv.decode_rvb1(bytes(legacy))
    self.assertEqual(dec_leg["ego"]["brk"], 1)
    self.assertEqual(dec_leg["ego"]["act"], 1)
    self.assertNotIn("lamps", dec_leg["ego"])

  def test_udp_7705_payload_budget(self):
    col = vt.VehicleTelemetryCollector()
    cs = SimpleNamespace(
      gearShifter="drive", gearStep=0, vEgo=20.0, aEgo=0.25,
      steeringAngleDeg=12.4, steeringPressed=False, steeringTorque=0.4,
      steeringTouch=SimpleNamespace(valid=True, touched=False),
      gas=0.35, gasPressed=True, brake=0.0, brakePressed=False, brakeLights=False,
      regenBraking=False, brakeHoldActive=False, parkingBrake=False, standstill=False,
      doorOpen=False, seatbeltUnlatched=False, leftBlindspot=True, rightBlindspot=True,
      pcmCruiseGap=4, leftBlinker=True, rightBlinker=False, blinkerLamp=1,
      charging=False, fuelGauge=0.82,
      tpms=SimpleNamespace(fl=40.0, fr=39.0, rl=40.0, rr=35.0),
    )
    snap = col.build_snapshot(1.0, is_onroad=True, car_state=cs, road_limit_kph=100)
    msg = {
      "Carrot2": "0.11.1", "IsOnroad": True, "CarrotRouteActive": True,
      "ip": "192.168.1.124", "port": 7706, "navi_debug": 0, "navi_http_port": 7713,
      "rv_port": rv.RV_UDP_PORT, "rv_http_port": rv.RV_HTTP_PORT, "rv_ver": rv.RV_VERSION,
      "log_carrot": "", "v_cruise_kph": 100, "carcruiseSpeed": 100.0, "v_ego_kph": 72,
      "tbt_dist": 1250, "sdi_dist": 450, "active": True, "xState": 1, "trafficState": 0,
      "lamp_bits": snap["lamp_bits"], "lamps": snap["lamps"], "vehicle": snap["vehicle"],
    }
    raw = json.dumps(msg, separators=(",", ":")).encode("utf-8")
    self.assertLessEqual(len(raw), 1300)
    self.assertLessEqual(len(raw), rv.RV_MAX_UDP_BYTES)
    for k in ("Carrot2", "IsOnroad", "port", "navi_debug", "rv_port", "v_ego_kph", "lamp_bits", "lamps", "vehicle"):
      self.assertIn(k, msg)


if __name__ == "__main__":
  unittest.main()
