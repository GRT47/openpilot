package com.example.grtportal.data

import com.example.grtportal.data.TiltSteering.Phase
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.cos
import kotlin.math.sin
import kotlin.math.sqrt

class TiltSteeringTest {
  private val tilt = TiltSteering { now }
  private var now = 5_000_000_000L
  private val phase get() = tilt.phase.value
  private fun steer() = requireNotNull(tilt.read(true))

  private fun feed(deg: Int, rotation: Int = 0, samples: Int = 1, projection: Float = 9.81f) {
    val radians = Math.toRadians(deg.toDouble())
    val right = sin(radians).toFloat() * projection
    val up = cos(radians).toFloat() * projection
    val z = sqrt(9.81f * 9.81f - projection * projection)
    val (x, y) = when (rotation) {
      0 -> right to up
      1 -> up to -right
      2 -> -right to -up
      else -> -up to right
    }
    repeat(samples) {
      now += 20_000_000L
      tilt.sample(x, y, z, rotation, now, now)
    }
  }

  private fun center(rotation: Int = 0, deg: Int = 0) {
    tilt.press(rotation, now)
    feed(deg, rotation, 12)
    assertEquals(Phase.ACTIVE, phase)
    assertEquals(0f, steer(), 0f)
  }

  @Test fun leftIsPositiveInBothLandscapeAndPortraitOrientations() {
    for (rotation in 0..3) {
      center(rotation)
      feed(50, rotation, 30)
      assertEquals(1f, steer(), 0.001f)
      feed(-50, rotation, 50)
      assertEquals(-1f, steer(), 0.001f)
      tilt.release()
      assertNull(tilt.read(true))
    }
  }

  @Test fun calibratesEachHoldAndFiltersCenterNoiseEvenWhenPitched() {
    center(deg = 12)
    feed(10, samples = 15, projection = 7f)
    assertEquals(0f, steer(), 0f)
    feed(36, samples = 30, projection = 7f)
    assertEquals(0.5f, steer(), 0.002f)
    tilt.release()
    center(deg = -12)
    feed(-36, samples = 30)
    assertEquals(-0.5f, steer(), 0.002f)
  }

  @Test fun movingDuringCalibrationDoesNotSteer() {
    tilt.press(0, now)
    repeat(12) { feed(if (it % 2 == 0) 8 else -8) }
    assertEquals(Phase.CENTERING, phase)
    assertEquals(0f, steer(), 0f)
    feed(0, samples = 12)
    assertEquals(Phase.ACTIVE, phase)
    feed(50)
    assertTrue(steer() in 0.001f..0.061f)
  }

  @Test fun staleSamplesLatchZeroEvenWhenSensorResumes() {
    center()
    feed(30, samples = 10)
    assertTrue(steer() > 0f)
    now += 151_000_000L
    assertEquals(0f, steer(), 0f)
    feed(20, samples = 20)
    assertEquals(Phase.INTERRUPTED, phase)
    assertEquals(0f, steer(), 0f)
    tilt.release()
    center()
  }

  @Test fun rejectsMissingInitialSampleAndLateEventBatches() {
    tilt.press(0, now)
    now += 200_000_000L
    assertEquals(0f, steer(), 0f)
    assertEquals(Phase.INTERRUPTED, phase)
    tilt.release()
    center()
    tilt.sample(5f, 8f, 0f, 0, now + 1L, now + 200_000_000L)
    assertEquals(Phase.INTERRUPTED, phase)
    tilt.release()
    center()
    now += 170_000_000L
    feed(15)
    assertEquals(Phase.INTERRUPTED, phase)
  }

  @Test fun rejectsFlatInvertedBadAndOutOfOrderData() {
    for ((x, y, z) in listOf(Triple(0f, 0f, 9.81f), Triple(0f, -9.8f, 0f),
      Triple(0f, Float.NaN, 0f), Triple(0f, 14f, 0f), Triple(0f, 0f, 0f))) {
      center()
      now += 10_000_000L
      tilt.sample(x, y, z, 0, now, now)
      assertEquals(Phase.INTERRUPTED, phase)
      assertEquals(0f, steer(), 0f)
      tilt.release()
    }
    center()
    tilt.sample(0f, 9.81f, 0f, 0, now - 1L, now)
    assertEquals(Phase.INTERRUPTED, phase)
  }

  @Test fun linkLossRotationAndCancelRequireNewPress() {
    center(1)
    feed(35, 1, 20)
    assertEquals(0f, tilt.read(false)!!, 0f)
    feed(35, 1, 20)
    assertEquals(0f, steer(), 0f)
    tilt.release()
    center(1)
    feed(0, 3)
    assertEquals(Phase.INTERRUPTED, phase)
    tilt.release()
    center(3)
    tilt.interrupt()
    tilt.press(3, now)
    feed(0, 3, 20)
    assertEquals(Phase.INTERRUPTED, phase)
    tilt.release()
    feed(25, 3)
    assertNull(tilt.read(true))
  }

  @Test fun blockedHoldNeverInheritsRawStickOrGasAndBrakeWins() {
    val pad = GamepadInputSnapshot(connected = true, active = true, steer = -0.8f, gas = 0.9f)
    val touch = TouchInputState()
    val held = ControllerCommandMerger.merge(touch, pad, 0f)
    assertEquals(0f, held.steer, 0f)
    assertEquals(0f, held.gas, 0f)
    assertFalse(held.rawAxes)
    val pedal = touch.copy(gasActive = true, gas = 0.6f)
    val driving = ControllerCommandMerger.merge(pedal, pad, 0.5f)
    assertEquals(0.5f, driving.steer, 0f)
    assertEquals(0.6f, driving.gas, 0f)
    assertEquals("touch", driving.mode)
    val stop = ControllerCommandMerger.merge(pedal, pad.copy(brake = 0.5f, cancel = true), 0.5f)
    assertEquals(0f, stop.steer, 0f)
    assertEquals(0f, stop.gas, 0f)
    assertTrue(stop.cancel)
    assertEquals(0.5f, stop.brake, 0f)
    assertEquals(-0.8f, ControllerCommandMerger.merge(touch, pad).steer, 0f)
    assertEquals(0f, ControllerCommandMerger.merge(touch, pad, Float.NaN).steer, 0f)
    assertEquals(-0.4f, ControllerCommandMerger.merge(touch.copy(steerActive = true, steer = -0.4f), pad, 0.5f).steer, 0f)
  }
}
