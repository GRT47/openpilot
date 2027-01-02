package com.example.grtportal.ui

import android.content.Context
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.os.SystemClock
import android.view.View
import android.view.ViewTreeObserver
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.platform.LocalView
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import com.example.grtportal.data.ControllerClient
import com.example.grtportal.data.TiltSteering

/** Sensors are confined to this screen and only sampled during a deliberate steering press. */
internal class TiltInput(
  private val view: View,
  private val lifecycle: Lifecycle,
  private val client: ControllerClient,
) : SensorEventListener, ViewTreeObserver.OnWindowFocusChangeListener {
  private val manager = view.context.getSystemService(Context.SENSOR_SERVICE) as SensorManager
  private val sensor = manager.getDefaultSensor(Sensor.TYPE_ACCELEROMETER)
  val available get() = sensor != null
  val phase get() = client.tilt.phase

  fun press() {
    val accelerometer = sensor ?: return
    val rotation = view.display?.rotation ?: return
    if (!view.hasWindowFocus() || !lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED)) return
    client.tilt.press(rotation, SystemClock.elapsedRealtimeNanos())
    val telemetry = client.state.value
    if (!telemetry.connected || !telemetry.joystickMode ||
      !runCatching { manager.registerListener(this, accelerometer, SensorManager.SENSOR_DELAY_GAME) }.getOrDefault(false)) {
      client.tilt.interrupt()
    }
  }

  fun release() {
    client.releaseTilt()
    stopListening()
  }

  fun stopListening() = manager.unregisterListener(this)

  override fun onWindowFocusChanged(hasFocus: Boolean) {
    client.setControllerFocus(hasFocus)
    if (!hasFocus) stopListening()
  }

  override fun onSensorChanged(event: SensorEvent) {
    val v = event.values
    client.tilt.sample(v[0], v[1], v[2], view.display?.rotation ?: -1,
      event.timestamp, SystemClock.elapsedRealtimeNanos())
  }

  override fun onAccuracyChanged(sensor: Sensor, accuracy: Int) {
    if (accuracy == SensorManager.SENSOR_STATUS_UNRELIABLE) client.tilt.interrupt()
  }
}

@Composable
internal fun rememberTiltInput(client: ControllerClient): TiltInput {
  val view = LocalView.current
  val lifecycle = LocalLifecycleOwner.current.lifecycle
  val input = remember(view, lifecycle, client) { TiltInput(view, lifecycle, client) }
  val phase by input.phase.collectAsState()
  DisposableEffect(input) {
    val observer = view.viewTreeObserver
    observer.addOnWindowFocusChangeListener(input)
    client.setControllerFocus(view.hasWindowFocus())
    onDispose {
      if (observer.isAlive) observer.removeOnWindowFocusChangeListener(input)
      client.setControllerFocus(false)
      input.release()
    }
  }
  DisposableEffect(input, phase) {
    if (phase == TiltSteering.Phase.INTERRUPTED) input.stopListening()
    onDispose {}
  }
  return input
}
