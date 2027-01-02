package com.example.grtportal

import com.example.grtportal.data.ControllerCommandMerger
import com.example.grtportal.data.GamepadInputCore
import com.example.grtportal.data.GamepadInputSnapshot
import com.example.grtportal.data.TouchInputState
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ControllerProtocolTest {

  @Test
  fun switchProDigitalTriggersAndButtonsMapCorrectly() {
    val core = GamepadInputCore()
    core.setConnectedDeviceName("Pro Controller")

    // Protected system keys must never be consumed
    assertFalse(core.onKey(GamepadInputCore.KEYCODE_BACK, true, GamepadInputCore.SOURCE_GAMEPAD))
    assertFalse(core.onKey(GamepadInputCore.KEYCODE_VOLUME_UP, true, GamepadInputCore.SOURCE_GAMEPAD))

    // Left stick full left -> +1.0 steering; ZR gas digital ramp; no L1 deadman required
    core.onMotion(axisX = -1.0f, axisHatX = 0f, axisGasNorm = 0f, axisBrakeNorm = 0f)
    assertFalse(core.onKey(GamepadInputCore.KEYCODE_BUTTON_L1, true, GamepadInputCore.SOURCE_GAMEPAD))
    assertTrue(core.onKey(GamepadInputCore.KEYCODE_BUTTON_R2, true, GamepadInputCore.SOURCE_GAMEPAD))
    assertTrue(core.onKey(GamepadInputCore.KEYCODE_BUTTON_A, true, GamepadInputCore.SOURCE_GAMEPAD))

    // Ramp for 0.1s x 3 steps = 0.3s -> 0.6 gas
    repeat(3) { core.tick(0.1f) }
    val snapGo = core.tick(0.0f)
    assertTrue(snapGo.connected)
    assertEquals(1.0f, snapGo.steer, 0.001f)
    assertEquals(0.6f, snapGo.gas, 0.01f)
    assertEquals(0f, snapGo.brake, 0.001f)
    assertTrue(snapGo.deadman)
    assertTrue(snapGo.engage)
    assertFalse(snapGo.cancel)

    // ZL brake + B cancel strictly override gas
    assertTrue(core.onKey(GamepadInputCore.KEYCODE_BUTTON_L2, true, GamepadInputCore.SOURCE_GAMEPAD))
    assertTrue(core.onKey(GamepadInputCore.KEYCODE_BUTTON_B, true, GamepadInputCore.SOURCE_GAMEPAD))
    repeat(2) { core.tick(0.1f) }
    val snapStop = core.tick(0.0f)
    assertEquals(0f, snapStop.gas, 0.001f)
    assertEquals(0.4f, snapStop.brake, 0.01f)
    assertTrue(snapStop.cancel)
  }

  @Test
  fun analogTriggerNormalizationHandlesMinusOneToOneRange() {
    assertEquals(0f, GamepadInputCore.normalizeTriggerRange(-1f, -1f, 1f), 0.001f)
    assertEquals(0.5f, GamepadInputCore.normalizeTriggerRange(0f, -1f, 1f), 0.001f)
    assertEquals(1f, GamepadInputCore.normalizeTriggerRange(1f, -1f, 1f), 0.001f)
    assertEquals(0.75f, GamepadInputCore.normalizeTriggerRange(0.75f, 0f, 1f), 0.001f)
  }

  @Test
  fun mergerBrakeAlwaysOverridesGasAndEncodesCleanJson() {
    val touch = TouchInputState(steer = 0.5f, steerActive = true, gas = 0.8f, gasActive = true, brake = 0f)
    val pad = GamepadInputSnapshot(connected = true, deviceName = "Pro Controller", steer = -0.3f, gas = 0f, brake = 0.45f, cancel = true, active = true)
    val merged = ControllerCommandMerger.merge(touch, pad)

    assertEquals(0.5f, merged.steer, 0.001f)
    assertEquals(0f, merged.gas, 0.001f)
    assertEquals(0.45f, merged.brake, 0.001f)
    assertTrue(merged.cancel)
    assertTrue(merged.deadman)
    assertEquals("touch", merged.mode)

    val json = ControllerCommandMerger.encodeJoyJson("abc123", 42L, 999L, merged)
    assertTrue(json.contains("\"t\":\"joy\""))
    assertTrue(json.contains("\"sid\":\"abc123\""))
    assertTrue(json.contains("\"seq\":42"))
    assertTrue(json.contains("\"brake\":0.4500"))
    assertTrue(json.contains("\"gas\":0.0000"))
    assertTrue(json.contains("\"cancel\":true"))
  }
}
