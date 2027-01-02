package com.example.grtportal.data

import android.content.Context
import android.hardware.input.InputManager
import android.view.InputDevice
import android.view.KeyEvent
import android.view.MotionEvent
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.min

data class GamepadInputSnapshot(
  val connected: Boolean = false,
  val deviceName: String = "",
  val steer: Float = 0f,
  val gas: Float = 0f,
  val brake: Float = 0f,
  val deadman: Boolean = false,
  val engage: Boolean = false,
  val cancel: Boolean = false,
  val active: Boolean = false,
)

/**
 * Pure Kotlin state machine for phone-connected Bluetooth/USB gamepads
 * (Nintendo Switch Pro / Jieli clones, Xbox, DualSense, 8BitDo).
 * Safe to unit-test on JVM without Android framework dependencies.
 */
class GamepadInputCore {
  companion object {
    const val DIGITAL_RAMP_UP_PER_S = 2.0f
    const val DIGITAL_RAMP_DOWN_PER_S = 4.0f

    const val KEYCODE_BUTTON_A = 96
    const val KEYCODE_BUTTON_B = 97
    const val KEYCODE_BUTTON_L1 = 102
    const val KEYCODE_BUTTON_R1 = 103
    const val KEYCODE_BUTTON_L2 = 104
    const val KEYCODE_BUTTON_R2 = 105
    const val KEYCODE_BUTTON_START = 108
    const val KEYCODE_BUTTON_SELECT = 109
    const val KEYCODE_DPAD_LEFT = 21
    const val KEYCODE_DPAD_RIGHT = 22
    const val KEYCODE_BACK = 4
    const val KEYCODE_HOME = 3
    const val KEYCODE_VOLUME_UP = 24
    const val KEYCODE_VOLUME_DOWN = 25
    const val KEYCODE_POWER = 26

    const val SOURCE_DPAD = 0x00000201
    const val SOURCE_GAMEPAD = 0x00000401
    const val SOURCE_JOYSTICK = 0x01000010

    fun isGamepadSource(source: Int): Boolean {
      return (source and SOURCE_GAMEPAD) == SOURCE_GAMEPAD ||
        (source and SOURCE_JOYSTICK) == SOURCE_JOYSTICK
    }

    fun isAllowedKeySource(source: Int): Boolean {
      return isGamepadSource(source) || (source and SOURCE_DPAD) == SOURCE_DPAD
    }

    fun isProtectedSystemKey(keyCode: Int): Boolean {
      return keyCode == KEYCODE_BACK ||
        keyCode == KEYCODE_HOME ||
        keyCode == KEYCODE_VOLUME_UP ||
        keyCode == KEYCODE_VOLUME_DOWN ||
        keyCode == KEYCODE_POWER
    }

    fun normalizeTriggerRange(value: Float, minVal: Float, maxVal: Float): Float {
      if (!value.isFinite() || maxVal <= minVal) return 0f
      return ((value - minVal) / (maxVal - minVal)).coerceIn(0f, 1f)
    }
  }

  private val lock = Any()
  private var connectedName: String? = null
  private var stickX: Float = 0f
  private var hatX: Float = 0f
  private var dpadLeft: Boolean = false
  private var dpadRight: Boolean = false
  private var analogGas: Float = 0f
  private var analogBrake: Float = 0f
  private var r2Held: Boolean = false
  private var l2Held: Boolean = false
  private var digitalGasRamp: Float = 0f
  private var digitalBrakeRamp: Float = 0f
  private var engageHeld: Boolean = false
  private var cancelHeld: Boolean = false

  fun setConnectedDeviceName(name: String?) {
    synchronized(lock) {
      if (connectedName != name) {
        connectedName = name
        if (name == null) {
          resetInputsLocked()
        }
      }
    }
  }

  fun onMotion(
    axisX: Float,
    axisHatX: Float,
    axisGasNorm: Float,
    axisBrakeNorm: Float,
    deviceName: String? = null,
  ) {
    synchronized(lock) {
      if (!deviceName.isNullOrBlank()) connectedName = deviceName
      stickX = if (axisX.isFinite()) axisX.coerceIn(-1f, 1f) else 0f
      hatX = if (axisHatX.isFinite()) axisHatX.coerceIn(-1f, 1f) else 0f
      analogGas = if (axisGasNorm.isFinite()) axisGasNorm.coerceIn(0f, 1f) else 0f
      analogBrake = if (axisBrakeNorm.isFinite()) axisBrakeNorm.coerceIn(0f, 1f) else 0f
    }
  }

  /** Returns true if the key event belongs to controller controls and should be consumed. */
  fun onKey(keyCode: Int, isDown: Boolean, source: Int, deviceName: String? = null): Boolean {
    if (isProtectedSystemKey(keyCode)) return false
    if (!isAllowedKeySource(source)) return false
    synchronized(lock) {
      if (isDown && !deviceName.isNullOrBlank() && connectedName.isNullOrBlank()) {
        connectedName = deviceName
      }
      return when (keyCode) {
        KEYCODE_BUTTON_R2 -> {
          r2Held = isDown
          true
        }
        KEYCODE_BUTTON_L2 -> {
          l2Held = isDown
          true
        }
        KEYCODE_BUTTON_A, KEYCODE_BUTTON_START -> {
          engageHeld = isDown
          true
        }
        KEYCODE_BUTTON_B, KEYCODE_BUTTON_SELECT -> {
          cancelHeld = isDown
          true
        }
        KEYCODE_DPAD_LEFT -> {
          dpadLeft = isDown
          true
        }
        KEYCODE_DPAD_RIGHT -> {
          dpadRight = isDown
          true
        }
        else -> false
      }
    }
  }

  fun tick(dtSeconds: Float): GamepadInputSnapshot {
    val dt = dtSeconds.coerceIn(0f, 0.1f)
    synchronized(lock) {
      val name = connectedName
      if (name == null) {
        return GamepadInputSnapshot(connected = false)
      }

      if (analogGas < 0.02f) {
        digitalGasRamp = if (r2Held) {
          min(1f, digitalGasRamp + DIGITAL_RAMP_UP_PER_S * dt)
        } else {
          max(0f, digitalGasRamp - DIGITAL_RAMP_DOWN_PER_S * dt)
        }
      } else {
        digitalGasRamp = 0f
      }

      if (analogBrake < 0.02f) {
        digitalBrakeRamp = if (l2Held) {
          min(1f, digitalBrakeRamp + DIGITAL_RAMP_UP_PER_S * dt)
        } else {
          max(0f, digitalBrakeRamp - DIGITAL_RAMP_DOWN_PER_S * dt)
        }
      } else {
        digitalBrakeRamp = 0f
      }

      val steerRaw = when {
        abs(stickX) > 0.02f -> -stickX // Left = +1, Right = -1 (openpilot convention)
        abs(hatX) > 0.05f -> -hatX
        dpadLeft && !dpadRight -> 1f
        dpadRight && !dpadLeft -> -1f
        else -> 0f
      }.coerceIn(-1f, 1f)

      val gasRaw = max(analogGas, digitalGasRamp).coerceIn(0f, 1f)
      val brakeRaw = max(analogBrake, digitalBrakeRamp).coerceIn(0f, 1f)
      val finalGas = if (brakeRaw > 0.04f) 0f else gasRaw
      val active = abs(steerRaw) > 0.02f ||
        finalGas > 0.01f ||
        brakeRaw > 0.01f ||
        engageHeld ||
        cancelHeld

      return GamepadInputSnapshot(
        connected = true,
        deviceName = name,
        steer = steerRaw,
        gas = finalGas,
        brake = brakeRaw,
        deadman = true,
        engage = engageHeld,
        cancel = cancelHeld,
        active = active,
      )
    }
  }

  fun reset() {
    synchronized(lock) {
      resetInputsLocked()
    }
  }

  private fun resetInputsLocked() {
    stickX = 0f
    hatX = 0f
    dpadLeft = false
    dpadRight = false
    analogGas = 0f
    analogBrake = 0f
    r2Held = false
    l2Held = false
    digitalGasRamp = 0f
    digitalBrakeRamp = 0f
    engageHeld = false
    cancelHeld = false
  }
}

/** Android InputManager + MotionEvent/KeyEvent bridge around [GamepadInputCore]. */
class PhoneGamepadMapper(context: Context) {
  private val inputManager = context.applicationContext.getSystemService(Context.INPUT_SERVICE) as InputManager
  private val core = GamepadInputCore()

  private val _connectedPadName = MutableStateFlow<String?>(null)
  val connectedPadName: StateFlow<String?> = _connectedPadName.asStateFlow()

  private var registered = false

  private val listener = object : InputManager.InputDeviceListener {
    override fun onInputDeviceAdded(deviceId: Int) = refreshDevices()
    override fun onInputDeviceRemoved(deviceId: Int) = refreshDevices()
    override fun onInputDeviceChanged(deviceId: Int) = refreshDevices()
  }

  fun start() {
    if (!registered) {
      inputManager.registerInputDeviceListener(listener, null)
      registered = true
    }
    refreshDevices()
  }

  fun stop() {
    if (registered) {
      runCatching { inputManager.unregisterInputDeviceListener(listener) }
      registered = false
    }
    core.reset()
  }

  fun refreshDevices() {
    val found = findBestGamepadDevice()
    val name = found?.name?.trim()?.takeIf { it.isNotEmpty() }
    core.setConnectedDeviceName(name)
    _connectedPadName.value = name
  }

  private fun findBestGamepadDevice(): InputDevice? {
    var fallback: InputDevice? = null
    for (id in inputManager.inputDeviceIds) {
      val dev = InputDevice.getDevice(id) ?: continue
      if (dev.isVirtual) continue
      val src = dev.sources
      val isPad = (src and InputDevice.SOURCE_GAMEPAD) == InputDevice.SOURCE_GAMEPAD
      val isJoy = (src and InputDevice.SOURCE_JOYSTICK) == InputDevice.SOURCE_JOYSTICK
      if (!isPad && !isJoy) continue
      if (isPad && isJoy) return dev
      if (fallback == null) fallback = dev
    }
    return fallback
  }

  fun onGenericMotionEvent(event: MotionEvent): Boolean {
    if (!GamepadInputCore.isGamepadSource(event.source)) return false
    if (event.action != MotionEvent.ACTION_MOVE) return false
    val dev = event.device
    val axisX = getCenteredAxis(event, dev, MotionEvent.AXIS_X)
    val hatX = getCenteredAxis(event, dev, MotionEvent.AXIS_HAT_X)
    val gasNorm = max(
      getNormalizedTrigger(event, dev, MotionEvent.AXIS_RTRIGGER),
      getNormalizedTrigger(event, dev, MotionEvent.AXIS_GAS),
    )
    val brakeNorm = max(
      getNormalizedTrigger(event, dev, MotionEvent.AXIS_LTRIGGER),
      getNormalizedTrigger(event, dev, MotionEvent.AXIS_BRAKE),
    )
    val name = dev?.name?.trim()?.takeIf { it.isNotEmpty() }
    if (name != null && _connectedPadName.value == null) {
      _connectedPadName.value = name
    }
    core.onMotion(axisX, hatX, gasNorm, brakeNorm, name)
    return true
  }

  fun onKeyEvent(event: KeyEvent): Boolean {
    val isDown = when (event.action) {
      KeyEvent.ACTION_DOWN -> true
      KeyEvent.ACTION_UP -> false
      else -> return false
    }
    val devName = event.device?.name?.trim()?.takeIf { it.isNotEmpty() }
    val consumed = core.onKey(event.keyCode, isDown, event.source, devName)
    if (consumed && devName != null && _connectedPadName.value == null) {
      _connectedPadName.value = devName
    }
    return consumed
  }

  fun tick(dtSeconds: Float): GamepadInputSnapshot = core.tick(dtSeconds)

  fun reset() = core.reset()

  private fun getCenteredAxis(event: MotionEvent, dev: InputDevice?, axis: Int): Float {
    val value = event.getAxisValue(axis)
    val range = dev?.getMotionRange(axis, event.source) ?: return if (abs(value) < 0.04f) 0f else value
    val flat = max(0.02f, range.flat)
    return if (abs(value) <= flat) 0f else value
  }

  private fun getNormalizedTrigger(event: MotionEvent, dev: InputDevice?, axis: Int): Float {
    val range = dev?.getMotionRange(axis, event.source) ?: return 0f
    return GamepadInputCore.normalizeTriggerRange(event.getAxisValue(axis), range.min, range.max)
  }
}
