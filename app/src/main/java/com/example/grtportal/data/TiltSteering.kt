package com.example.grtportal.data

import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlin.math.abs
import kotlin.math.atan2
import kotlin.math.exp
import kotlin.math.hypot

/** One press owns one calibration. All times use the SensorEvent elapsed-realtime clock. */
class TiltSteering(private val elapsedNs: () -> Long) {
  enum class Phase { IDLE, CENTERING, ACTIVE, INTERRUPTED }

  private val _phase = MutableStateFlow(Phase.IDLE)
  val phase = _phase.asStateFlow()

  private var rotation = 0
  private var pressedAt = 0L
  private var lastSample = 0L
  private var steadySince = 0L
  private var count = 0
  private var center = 0f
  private var filtered = 0f
  private var output = 0f

  @Synchronized
  fun press(displayRotation: Int, nowNs: Long) {
    if (_phase.value != Phase.IDLE) return
    rotation = displayRotation
    pressedAt = nowNs
    lastSample = nowNs
    count = 0
    output = 0f
    filtered = 0f
    _phase.value = Phase.CENTERING
  }

  @Synchronized
  fun release() {
    output = 0f
    _phase.value = Phase.IDLE
  }

  @Synchronized
  fun interrupt() {
    if (_phase.value == Phase.IDLE) return
    output = 0f
    _phase.value = Phase.INTERRUPTED
  }

  @Synchronized
  fun sample(x: Float, y: Float, z: Float, displayRotation: Int, timeNs: Long, nowNs: Long) {
    if (_phase.value != Phase.CENTERING && _phase.value != Phase.ACTIVE) return
    if (timeNs <= pressedAt) return // Flush events queued before the current press.
    if (displayRotation != rotation || timeNs <= lastSample || nowNs - timeNs !in 0L..TIMEOUT_NS ||
        timeNs - lastSample > TIMEOUT_NS) return interrupt()

    // Android's sensor axes stay fixed to the natural display. Rotate into screen coordinates.
    // Left edge down = positive, matching the touch track and the LAN joystick receiver.
    val (right, up) = when (rotation) {
      0 -> x to y
      1 -> -y to x
      2 -> -x to -y
      3 -> y to -x
      else -> return interrupt()
    }
    val inPlane = hypot(right, up)
    val gravity = hypot(inPlane, z)
    val angle = Math.toDegrees(atan2(right.toDouble(), up.toDouble())).toFloat()
    // Reject a flat phone, strong acceleration/free fall and an upside-down display.
    if (gravity !in 7.8f..11.8f || inPlane < 4.9f || !angle.isFinite() || abs(angle) > 75f) return interrupt()

    val dt = (timeNs - lastSample) / 1_000_000_000f
    lastSample = timeNs
    if (_phase.value == Phase.CENTERING) {
      if (abs(angle) > 20f || timeNs - pressedAt > 2_000_000_000L) return interrupt()
      if (count == 0 || abs(angle - center) > 2f) {
        steadySince = timeNs
        center = angle
        count = 1
      } else {
        count++
        center += (angle - center) / count
      }
      if (count >= 6 && timeNs - steadySince >= 180_000_000L) _phase.value = Phase.ACTIVE
      return
    }

    // Time-based low pass, small center dead zone, then slew-limit the normalized target.
    filtered += (angle - center - filtered) * (1f - exp(-dt / 0.07f))
    val target = ((abs(filtered) - DEAD_ZONE_DEG) / (FULL_LOCK_DEG - DEAD_ZONE_DEG))
      .coerceIn(0f, 1f) * if (filtered < 0f) -1f else 1f
    val step = 3f * dt.coerceAtMost(0.04f)
    output += (target - output).coerceIn(-step, step)
  }

  /** Checked on every transmit tick, including when the main thread or sensor stops delivering events.
   *  Null returns control to ordinary touch/gamepad. A failed hold stays at zero until released. */
  @Synchronized
  fun read(linkReady: Boolean): Float? {
    if (_phase.value == Phase.IDLE) return null
    if (!linkReady || elapsedNs() - lastSample !in 0L..TIMEOUT_NS) interrupt()
    return output
  }

  private companion object {
    const val TIMEOUT_NS = 150_000_000L
    const val DEAD_ZONE_DEG = 3f
    const val FULL_LOCK_DEG = 45f
  }
}
