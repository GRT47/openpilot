package com.example.grtportal.ui

import android.app.Activity
import android.content.Context
import android.content.ContextWrapper
import android.content.pm.ActivityInfo
import android.view.WindowManager
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.systemBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Icon
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.SwitchDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.hapticfeedback.HapticFeedbackType
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalHapticFeedback
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Dialog
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner
import com.example.grtportal.R
import com.example.grtportal.data.ConnectionMode
import com.example.grtportal.data.ControllerClient
import com.example.grtportal.data.ControllerTelemetry
import com.example.grtportal.data.JoystickTuningConfig
import com.example.grtportal.data.TiltSteering
import com.example.grtportal.theme.CwAccent
import com.example.grtportal.theme.CwAccentFg
import com.example.grtportal.theme.CwAccentSoft
import com.example.grtportal.theme.CwBlue
import com.example.grtportal.theme.CwBlueSoft
import com.example.grtportal.theme.CwBorderDefault
import com.example.grtportal.theme.CwBorderSubtle
import com.example.grtportal.theme.CwCanvas
import com.example.grtportal.theme.CwFg
import com.example.grtportal.theme.CwGreen
import com.example.grtportal.theme.CwGreenSoft
import com.example.grtportal.theme.CwInset
import com.example.grtportal.theme.CwMuted
import com.example.grtportal.theme.CwOnAccent
import com.example.grtportal.theme.CwRaised
import com.example.grtportal.theme.CwRed
import com.example.grtportal.theme.CwRedSoft
import com.example.grtportal.theme.CwSubtle
import com.example.grtportal.theme.CwSurface
import java.util.Locale
import kotlin.math.abs
import kotlin.math.roundToInt

private fun Context.findActivity(): Activity? {
  var ctx = this
  while (ctx is ContextWrapper) {
    if (ctx is Activity) return ctx
    ctx = ctx.baseContext
  }
  return null
}

@Composable
fun ControllerScreen(
  mode: ConnectionMode,
  host: String,
  client: ControllerClient,
  onBack: () -> Unit,
) {
  val context = LocalContext.current
  val activity = remember(context) { context.findActivity() }
  val lifecycleOwner = LocalLifecycleOwner.current
  val haptic = LocalHapticFeedback.current
  val telemetry by client.state.collectAsState()

  val tilt = rememberTiltInput(client)
  var useTilt by remember(client) { mutableStateOf(false) }
  var showConfigDialog by rememberSaveable { mutableStateOf(false) }
  var lockLandscape by rememberSaveable { mutableStateOf(true) }
  var engageHeld by remember { mutableStateOf(false) }
  var cancelHeld by remember { mutableStateOf(false) }
  var touchSteer by remember { mutableStateOf(0f) }
  var touchGas by remember { mutableStateOf(0f) }
  var touchBrake by remember { mutableStateOf(0f) }

  // Keep screen awake while in controller cockpit
  DisposableEffect(activity) {
    val window = activity?.window
    window?.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
    onDispose {
      window?.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
    }
  }

  // Optional landscape lock for comfortable two-thumb cockpit
  DisposableEffect(activity, lockLandscape) {
    val prevOrientation = activity?.requestedOrientation ?: ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED
    activity?.requestedOrientation = if (lockLandscape) {
      ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE
    } else {
      ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED
    }
    onDispose {
      activity?.requestedOrientation = prevOrientation
    }
  }

  fun updateTouchSteer(value: Float, active: Boolean) {
    if (active && ((touchSteer > 0.05f && value <= 0f) || (touchSteer < -0.05f && value >= 0f))) {
      haptic.performHapticFeedback(HapticFeedbackType.TextHandleMove)
    }
    touchSteer = value
    client.updateTouch { it.copy(steer = value, steerActive = active) }
  }

  fun selectSteering(sensor: Boolean) {
    if (sensor == useTilt) return
    tilt.release()
    updateTouchSteer(0f, false)
    useTilt = sensor
  }

  fun resetLocalControls() {
    engageHeld = false
    cancelHeld = false
    touchSteer = 0f
    touchGas = 0f
    touchBrake = 0f
    client.updateTouch {
      it.copy(
        steer = 0f, steerActive = false,
        gas = 0f, gasActive = false,
        brake = 0f,
        engage = false, cancel = false,
      )
    }
    tilt.release()
  }

  // Start/stop UDP 7720 session strictly bound to lifecycle visibility (ON_PAUSE zeroes immediately!)
  DisposableEffect(lifecycleOwner, client) {
    val observer = LifecycleEventObserver { _, event ->
      when (event) {
        Lifecycle.Event.ON_RESUME -> client.start()
        Lifecycle.Event.ON_PAUSE, Lifecycle.Event.ON_STOP -> {
          resetLocalControls()
          client.sendImmediateZeroAndDisconnect()
        }
        else -> Unit
      }
    }
    lifecycleOwner.lifecycle.addObserver(observer)
    client.start()
    onDispose {
      lifecycleOwner.lifecycle.removeObserver(observer)
      resetLocalControls()
      client.stop()
    }
  }

  BackHandler {
    resetLocalControls()
    client.stop()
    onBack()
  }

  Column(
    modifier = Modifier
      .fillMaxSize()
      .background(CwCanvas)
      .systemBarsPadding(),
  ) {
    ControllerTopBar(
      mode = mode,
      host = host,
      telemetry = telemetry,
      lockLandscape = lockLandscape,
      onBack = {
        resetLocalControls()
        client.stop()
        onBack()
      },
      onToggleOrientation = {
        resetLocalControls()
        lockLandscape = !lockLandscape
      },
      onToggleMode = { want ->
        tilt.release()
        client.setJoystickMode(want)
      },
      onOpenSettings = {
        resetLocalControls()
        showConfigDialog = true
      },
      onEmergencyCancelDown = {
        haptic.performHapticFeedback(HapticFeedbackType.LongPress)
        cancelHeld = true
        client.updateTouch { it.copy(cancel = true, gas = 0f, gasActive = false) }
      },
      onEmergencyCancelUp = {
        cancelHeld = false
        client.updateTouch { it.copy(cancel = false) }
      },
    )

    // Display notices in the telemetry strip so a message never shifts the controls.
    Box(Modifier.fillMaxWidth()) {
      TelemetryStrip(telemetry = telemetry)

      if (telemetry.error != null || telemetry.notice != null) {
        val isErr = telemetry.error != null
        Row(
          modifier = Modifier
            .matchParentSize()
            .background(CwCanvas).background(if (isErr) CwRedSoft else CwGreenSoft)
            .border(1.dp, if (isErr) CwRed.copy(alpha = 0.4f) else CwGreen.copy(alpha = 0.35f))
            .clickable { client.clearNotice() }
            .padding(horizontal = 12.dp, vertical = 5.dp),
          horizontalArrangement = Arrangement.SpaceBetween,
          verticalAlignment = Alignment.CenterVertically,
        ) {
          Text(
            text = telemetry.error ?: telemetry.notice.orEmpty(),
            color = if (isErr) CwRed else CwGreen,
            fontSize = 11.5.sp,
            fontWeight = FontWeight.SemiBold,
            maxLines = 1,
            overflow = TextOverflow.Ellipsis,
            modifier = Modifier.weight(1f),
          )
          Text("닫기", color = CwSubtle, fontSize = 10.5.sp, modifier = Modifier.padding(start = 8.dp))
        }
      }
    }

    // Main Cockpit Area
    BoxWithConstraints(
      modifier = Modifier
        .fillMaxSize()
        .weight(1f)
        .padding(10.dp),
    ) {
      val threeColumns = maxWidth >= 540.dp && maxWidth >= maxHeight
      val shortScreen = maxHeight < 440.dp
      val twoColumns = !threeColumns && maxHeight < 295.dp
      val displaySteer = telemetry.activeCmd.steer
      val displayGas = telemetry.activeCmd.gas
      val displayBrake = telemetry.activeCmd.brake

      if (threeColumns || twoColumns) {
        val compact = maxWidth < 680.dp
        Row(
          modifier = Modifier.fillMaxSize(),
          horizontalArrangement = Arrangement.spacedBy(10.dp),
        ) {
          // Reserve space even when the camera is off or reconnecting. A pedal or
          // steering track must not move underneath a held pointer on lens change.
          Column(
            modifier = Modifier
              .weight(if (twoColumns) 0.56f else if (compact) 0.41f else 0.35f)
              .fillMaxHeight(),
            verticalArrangement = Arrangement.spacedBy(10.dp),
          ) {
            SafetyActionRow(
              engageHeld = engageHeld,
              cancelHeld = cancelHeld,
              onEngageChange = { held ->
                engageHeld = held
                client.updateTouch { it.copy(engage = held) }
              },
              onCancelChange = { held ->
                cancelHeld = held
                client.updateTouch { it.copy(cancel = held) }
              },
            )
            SteeringTrackCard(
              modifier = Modifier
                .fillMaxWidth()
                .weight(1f),
              steerNorm = displaySteer,
              touchActive = abs(touchSteer) > 0.001f,
              steerMode = telemetry.config.steerMode,
              maxSteerAngleDeg = telemetry.config.maxSteerAngleDeg,
              tilt = tilt,
              useTilt = useTilt,
              onSelect = ::selectSteering,
              connected = telemetry.connected,
              joystickMode = telemetry.joystickMode,
              onSteerUpdate = ::updateTouchSteer,
            )
          }

          // Very small split windows only have room for the original controls.
          if (threeColumns) {
            ControllerPreview(
              client = client,
              connected = telemetry.connected,
              onroad = telemetry.isOnroad,
              modifier = Modifier.weight(if (compact) 0.27f else 0.38f).fillMaxHeight(),
            )
          }

          Row(
            modifier = Modifier
              .weight(if (twoColumns) 0.44f else if (compact) 0.32f else 0.27f)
              .fillMaxHeight(),
            horizontalArrangement = Arrangement.spacedBy(10.dp),
          ) {
            VerticalPedalCard(
              modifier = Modifier
                .weight(1.15f)
                .fillMaxHeight(),
              label = "브레이크",
              subLabel = "최우선 제동",
              value = displayBrake,
              maxMps2Tenths = telemetry.config.maxDecelMps2Tenths,
              isBrake = true,
              blockedText = null,
              onPedalChange = { v, _ ->
                touchBrake = v
                client.updateTouch { it.copy(brake = v) }
              },
            )
            VerticalPedalCard(
              modifier = Modifier
                .weight(1.0f)
                .fillMaxHeight(),
              label = "악셀",
              subLabel = "제한 ${telemetry.config.maxSpeedKph} km/h",
              value = displayGas,
              maxMps2Tenths = telemetry.config.maxAccelMps2Tenths,
              isBrake = false,
              blockedText = if (displayBrake > 0.04f) "브레이크 우선 차단" else null,
              onPedalChange = { v, active ->
                touchGas = v
                client.updateTouch { it.copy(gas = v, gasActive = active) }
              },
            )
          }
        }
      } else {
        // In short portrait windows place the preview beside the pedals.
        val gap = if (shortScreen) 5.dp else 10.dp
        val steeringHeight = when {
          maxHeight < 350.dp -> 115.dp
          maxHeight < 520.dp -> 135.dp
          else -> 175.dp
        }
        val previewLimit = (maxWidth * 0.63f + 46.dp).coerceIn(102.dp, 340.dp)
        val previewHeight = (maxHeight - steeringHeight - 225.dp).coerceIn(102.dp, previewLimit)
        Column(
          modifier = Modifier.fillMaxSize(),
          verticalArrangement = Arrangement.spacedBy(gap),
        ) {
          if (!shortScreen) {
            ControllerPreview(
              client = client,
              connected = telemetry.connected,
              onroad = telemetry.isOnroad,
              modifier = Modifier.fillMaxWidth().height(previewHeight),
            )
          }
          Row(
            modifier = Modifier
              .fillMaxWidth()
              .weight(1.0f),
            horizontalArrangement = Arrangement.spacedBy(gap),
          ) {
            if (shortScreen) {
              ControllerPreview(
                client = client,
                connected = telemetry.connected,
                onroad = telemetry.isOnroad,
                modifier = Modifier.weight(2.1f).fillMaxHeight(),
              )
            }
            VerticalPedalCard(
              modifier = Modifier
                .weight(1.15f)
                .fillMaxHeight(),
              label = "브레이크",
              subLabel = "최우선 제동",
              value = displayBrake,
              maxMps2Tenths = telemetry.config.maxDecelMps2Tenths,
              isBrake = true,
              blockedText = null,
              onPedalChange = { v, _ ->
                touchBrake = v
                client.updateTouch { it.copy(brake = v) }
              },
            )
            VerticalPedalCard(
              modifier = Modifier
                .weight(1.0f)
                .fillMaxHeight(),
              label = "악셀",
              subLabel = "제한 ${telemetry.config.maxSpeedKph} km/h",
              value = displayGas,
              maxMps2Tenths = telemetry.config.maxAccelMps2Tenths,
              isBrake = false,
              blockedText = if (displayBrake > 0.04f) "브레이크 우선 차단" else null,
              onPedalChange = { v, active ->
                touchGas = v
                client.updateTouch { it.copy(gas = v, gasActive = active) }
              },
            )
          }

          SafetyActionRow(
            engageHeld = engageHeld,
            cancelHeld = cancelHeld,
            onEngageChange = { held ->
              engageHeld = held
              client.updateTouch { it.copy(engage = held) }
            },
            onCancelChange = { held ->
              cancelHeld = held
              client.updateTouch { it.copy(cancel = held) }
            },
          )

          SteeringTrackCard(
            modifier = Modifier
              .fillMaxWidth()
              .height(steeringHeight),
            steerNorm = displaySteer,
            touchActive = abs(touchSteer) > 0.001f,
            steerMode = telemetry.config.steerMode,
            maxSteerAngleDeg = telemetry.config.maxSteerAngleDeg,
            tilt = tilt,
            useTilt = useTilt,
            onSelect = ::selectSteering,
            connected = telemetry.connected,
            joystickMode = telemetry.joystickMode,
            onSteerUpdate = ::updateTouchSteer,
          )
        }
      }
    }
  }

  if (showConfigDialog) {
    ControllerConfigDialog(
      initial = telemetry.config,
      onDismiss = { showConfigDialog = false },
      onSave = { updated ->
        client.saveConfig(updated)
        showConfigDialog = false
      },
    )
  }
}

@Composable
private fun ControllerTopBar(
  mode: ConnectionMode,
  host: String,
  telemetry: ControllerTelemetry,
  lockLandscape: Boolean,
  onBack: () -> Unit,
  onToggleOrientation: () -> Unit,
  onToggleMode: (Boolean) -> Unit,
  onOpenSettings: () -> Unit,
  onEmergencyCancelDown: () -> Unit,
  onEmergencyCancelUp: () -> Unit,
) {
  val linkColor = when {
    !telemetry.connected -> CwRed
    telemetry.rttMs in 0..60 -> CwGreen
    else -> CwAccentFg
  }
  val rttLabel = when {
    !telemetry.connected -> "오프라인"
    telemetry.rttMs >= 0 -> "${telemetry.transport} · ${telemetry.rttMs}ms"
    else -> telemetry.transport
  }

  Row(
    modifier = Modifier
      .fillMaxWidth()
      .background(CwSurface)
      .border(1.dp, CwBorderSubtle)
      .padding(horizontal = 8.dp, vertical = 6.dp),
    verticalAlignment = Alignment.CenterVertically,
    horizontalArrangement = Arrangement.spacedBy(6.dp),
  ) {
    Box(
      modifier = Modifier
        .size(34.dp)
        .clip(RoundedCornerShape(8.dp))
        .background(CwRaised)
        .border(1.dp, CwBorderDefault, RoundedCornerShape(8.dp))
        .clickable(onClick = onBack),
      contentAlignment = Alignment.Center,
    ) {
      Icon(
        painter = painterResource(R.drawable.ic_back),
        contentDescription = "뒤로",
        tint = CwFg,
        modifier = Modifier.size(18.dp),
      )
    }

    Column(modifier = Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(1.dp)) {
      Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
        Box(modifier = Modifier.size(7.dp).clip(CircleShape).background(linkColor))
        Text(
          text = host,
          color = CwFg,
          fontSize = 12.5.sp,
          fontFamily = FontFamily.Monospace,
          fontWeight = FontWeight.Bold,
          maxLines = 1,
          overflow = TextOverflow.Ellipsis,
        )
        Surface(
          shape = RoundedCornerShape(999.dp),
          color = if (mode == ConnectionMode.TAILSCALE) CwBlueSoft else CwRaised,
          border = BorderStroke(1.dp, linkColor.copy(alpha = 0.45f)),
        ) {
          Text(
            text = rttLabel,
            color = linkColor,
            fontSize = 10.sp,
            fontFamily = FontFamily.Monospace,
            fontWeight = FontWeight.SemiBold,
            modifier = Modifier.padding(horizontal = 6.dp, vertical = 1.dp),
          )
        }
      }
      Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
        val padLabel = if (telemetry.padConnected) {
          "외장 패드: ${telemetry.padName}"
        } else {
          "터치 컨트롤 (외장 패드 미연결)"
        }
        Text(
          text = padLabel,
          color = if (telemetry.padConnected) CwBlue else CwSubtle,
          fontSize = 10.5.sp,
          maxLines = 1,
          overflow = TextOverflow.Ellipsis,
        )
      }
    }

    // JoystickDebugMode switch pill
    Row(
      modifier = Modifier
        .clip(RoundedCornerShape(9.dp))
        .background(if (telemetry.joystickMode) CwAccentSoft else CwRaised)
        .border(
          1.dp,
          if (telemetry.joystickMode) CwAccent.copy(alpha = 0.55f) else CwBorderDefault,
          RoundedCornerShape(9.dp),
        )
        .padding(start = 8.dp, end = 4.dp),
      verticalAlignment = Alignment.CenterVertically,
      horizontalArrangement = Arrangement.spacedBy(4.dp),
    ) {
      Text(
        text = "시험",
        color = if (telemetry.joystickMode) CwAccentFg else CwMuted,
        fontSize = 11.sp,
        fontWeight = FontWeight.SemiBold,
      )
      Switch(
        checked = telemetry.joystickMode,
        onCheckedChange = onToggleMode,
        modifier = Modifier.height(28.dp),
        colors = SwitchDefaults.colors(
          checkedThumbColor = CwOnAccent,
          checkedTrackColor = CwAccent,
          uncheckedThumbColor = CwSubtle,
          uncheckedTrackColor = CwInset,
          uncheckedBorderColor = CwBorderDefault,
        ),
      )
    }

    // Orientation button
    Box(
      modifier = Modifier
        .height(34.dp)
        .clip(RoundedCornerShape(8.dp))
        .background(CwRaised)
        .border(1.dp, CwBorderDefault, RoundedCornerShape(8.dp))
        .clickable(onClick = onToggleOrientation)
        .padding(horizontal = 8.dp),
      contentAlignment = Alignment.Center,
    ) {
      Text(
        text = if (lockLandscape) "가로" else "회전",
        color = CwMuted,
        fontSize = 11.sp,
        fontWeight = FontWeight.SemiBold,
      )
    }

    // Settings button
    Box(
      modifier = Modifier
        .height(34.dp)
        .clip(RoundedCornerShape(8.dp))
        .background(CwRaised)
        .border(1.dp, CwBorderDefault, RoundedCornerShape(8.dp))
        .clickable(onClick = onOpenSettings)
        .padding(horizontal = 9.dp),
      contentAlignment = Alignment.Center,
    ) {
      Text("설정", color = CwFg, fontSize = 11.5.sp, fontWeight = FontWeight.SemiBold)
    }

    // Emergency CANCEL button
    Box(
      modifier = Modifier
        .height(34.dp)
        .clip(RoundedCornerShape(8.dp))
        .background(CwRed)
        .pointerInput(Unit) {
          awaitEachGesture {
            awaitFirstDown(requireUnconsumed = false)
            onEmergencyCancelDown()
            try {
              do {
                val ev = awaitPointerEvent()
              } while (ev.changes.any { it.pressed })
            } finally {
              onEmergencyCancelUp()
            }
          }
        }
        .padding(horizontal = 10.dp),
      contentAlignment = Alignment.Center,
    ) {
      Text("해제", color = CwCanvas, fontSize = 12.sp, fontWeight = FontWeight.Bold)
    }
  }
}

@Composable
private fun TelemetryStrip(telemetry: ControllerTelemetry) {
  val modeText = when {
    telemetry.isOnroad && telemetry.cruiseEnabled -> "온로드 제어중"
    telemetry.isOnroad && telemetry.joystickMode -> "온로드 대기"
    telemetry.isOnroad -> "온로드 (시험꺼짐)"
    else -> "오프로드 미리보기"
  }
  val modeColor = when {
    telemetry.isOnroad && telemetry.cruiseEnabled -> CwGreen
    telemetry.isOnroad && telemetry.joystickMode -> CwAccentFg
    else -> CwSubtle
  }
  val steerPct = (telemetry.activeCmd.steer * 100f).roundToInt()
  val targetDeg = (telemetry.activeCmd.steer * telemetry.config.maxSteerAngleDeg).roundToInt()

  Row(
    modifier = Modifier
      .fillMaxWidth()
      .background(CwInset)
      .border(1.dp, CwBorderSubtle)
      .padding(horizontal = 12.dp, vertical = 5.dp),
    horizontalArrangement = Arrangement.spacedBy(12.dp),
    verticalAlignment = Alignment.CenterVertically,
  ) {
    Text(
      text = modeText,
      color = modeColor,
      fontSize = 11.5.sp,
      fontWeight = FontWeight.Bold,
    )
    Text(
      text = String.format(Locale.US, "차속 %.1f / %d km/h", telemetry.vEgoKph, telemetry.config.maxSpeedKph),
      color = CwFg,
      fontSize = 11.sp,
      fontFamily = FontFamily.Monospace,
    )
    Text(
      text = String.format(Locale.US, "실제 조향 %+.1f°", telemetry.steerAngleDeg),
      color = CwMuted,
      fontSize = 11.sp,
      fontFamily = FontFamily.Monospace,
    )
    Spacer(Modifier.weight(1f))
    Text(
      text = if (telemetry.config.steerMode == "angle") {
        String.format(Locale.US, "명령 %+d%% (%+d°)", steerPct, targetDeg)
      } else {
        String.format(Locale.US, "토크 %+d%%", steerPct)
      },
      color = CwBlue,
      fontSize = 11.sp,
      fontFamily = FontFamily.Monospace,
      fontWeight = FontWeight.SemiBold,
    )
  }
}

@Composable
private fun SafetyActionRow(
  engageHeld: Boolean,
  cancelHeld: Boolean,
  onEngageChange: (Boolean) -> Unit,
  onCancelChange: (Boolean) -> Unit,
) {
  Row(
    modifier = Modifier
      .fillMaxWidth()
      .height(52.dp),
    horizontalArrangement = Arrangement.spacedBy(8.dp),
  ) {
    // Momentary Cruise ENGAGE button
    Box(
      modifier = Modifier
        .weight(1.1f)
        .fillMaxHeight()
        .clip(RoundedCornerShape(12.dp))
        .background(if (engageHeld) CwBlueSoft else CwSurface)
        .border(
          1.5.dp,
          if (engageHeld) CwBlue else CwBlue.copy(alpha = 0.45f),
          RoundedCornerShape(12.dp),
        )
        .pointerInput(Unit) {
          awaitEachGesture {
            awaitFirstDown(requireUnconsumed = false)
            onEngageChange(true)
            try {
              do {
                val ev = awaitPointerEvent()
              } while (ev.changes.any { it.pressed })
            } finally {
              onEngageChange(false)
            }
          }
        },
      contentAlignment = Alignment.Center,
    ) {
      Column(horizontalAlignment = Alignment.CenterHorizontally) {
        Text("크루즈 시작", color = CwBlue, fontSize = 12.5.sp, fontWeight = FontWeight.Bold)
        Text("ENGAGE", color = CwSubtle, fontSize = 9.sp, fontFamily = FontFamily.Monospace)
      }
    }

    // Momentary CANCEL button
    Box(
      modifier = Modifier
        .weight(1.0f)
        .fillMaxHeight()
        .clip(RoundedCornerShape(12.dp))
        .background(if (cancelHeld) CwRed else CwRedSoft)
        .border(1.5.dp, CwRed, RoundedCornerShape(12.dp))
        .pointerInput(Unit) {
          awaitEachGesture {
            awaitFirstDown(requireUnconsumed = false)
            onCancelChange(true)
            try {
              do {
                val ev = awaitPointerEvent()
              } while (ev.changes.any { it.pressed })
            } finally {
              onCancelChange(false)
            }
          }
        },
      contentAlignment = Alignment.Center,
    ) {
      Column(horizontalAlignment = Alignment.CenterHorizontally) {
        Text(
          text = "해제",
          color = if (cancelHeld) CwCanvas else CwRed,
          fontSize = 12.5.sp,
          fontWeight = FontWeight.Bold,
        )
        Text(
          text = "CANCEL",
          color = if (cancelHeld) CwCanvas.copy(alpha = 0.75f) else CwRed.copy(alpha = 0.8f),
          fontSize = 9.sp,
          fontFamily = FontFamily.Monospace,
        )
      }
    }
  }
}

@Composable
private fun SteeringTrackCard(
  modifier: Modifier,
  steerNorm: Float,
  touchActive: Boolean,
  steerMode: String,
  maxSteerAngleDeg: Int,
  tilt: TiltInput,
  useTilt: Boolean,
  onSelect: (Boolean) -> Unit,
  connected: Boolean,
  joystickMode: Boolean,
  onSteerUpdate: (Float, Boolean) -> Unit,
) {
  val phase by tilt.phase.collectAsState()
  val active = if (useTilt) phase == TiltSteering.Phase.ACTIVE else touchActive
  val hint = when {
    !useTilt -> "좌우로 밀어 조향 · 손을 떼면 중립"
    !connected -> "기기 연결 대기 중"
    !joystickMode -> "상단 시험 모드를 켜세요"
    phase == TiltSteering.Phase.CENTERING -> "중립 보정 중 · 잠시 그대로 유지하세요"
    phase == TiltSteering.Phase.INTERRUPTED -> "입력 중단 · 손을 떼고 세워서 다시 누르세요"
    active -> "좌우로 기울이세요 · 손을 떼면 중립"
    else -> "폰을 세우고 아래 트랙을 길게 눌러 중립 보정"
  }
  val pct = (steerNorm * 100f).roundToInt()
  val deg = (steerNorm * maxSteerAngleDeg).roundToInt()
  val accentColor = if (useTilt) CwGreen else CwBlue

  Column(
    modifier = modifier
      .clip(RoundedCornerShape(16.dp))
      .background(CwSurface)
      .border(
        1.5.dp,
        if (active) accentColor else CwBorderDefault,
        RoundedCornerShape(16.dp),
      )
      .padding(horizontal = 10.dp, vertical = 6.dp),
    verticalArrangement = Arrangement.SpaceBetween,
  ) {
    Row(
      modifier = Modifier.fillMaxWidth(),
      horizontalArrangement = Arrangement.SpaceBetween,
      verticalAlignment = Alignment.CenterVertically,
    ) {
      Row(
        modifier = Modifier.clip(RoundedCornerShape(10.dp)).background(CwInset).padding(2.dp),
      ) {
        for (sensor in listOf(false, true)) {
          val enabled = !sensor || tilt.available
          val selected = sensor == useTilt
          Text(
            text = if (!sensor) "터치" else if (enabled) "기울기" else "센서 없음",
            color = if (selected) CwCanvas else if (enabled) CwFg else CwSubtle,
            fontWeight = FontWeight.Bold,
            fontSize = 12.sp,
            maxLines = 1,
            modifier = Modifier
              .clip(RoundedCornerShape(8.dp))
              .background(if (selected) accentColor else Color.Transparent)
              .clickable(enabled = enabled) { onSelect(sensor) }
              .padding(horizontal = 10.dp, vertical = 6.dp),
          )
        }
      }
      Text(
        text = if (steerMode == "angle") {
          String.format(Locale.US, "%+d° (%+d%%)", deg, pct)
        } else {
          String.format(Locale.US, "%+d%%", pct)
        },
        color = accentColor,
        fontSize = 14.sp,
        maxLines = 1,
        fontFamily = FontFamily.Monospace,
        fontWeight = FontWeight.Bold,
      )
    }

    Text(
      text = hint,
      fontSize = 11.sp,
      color = if (useTilt && phase == TiltSteering.Phase.INTERRUPTED) CwRed else if (active) accentColor else CwMuted,
      maxLines = 1,
      overflow = TextOverflow.Ellipsis,
      textAlign = TextAlign.Center,
      modifier = Modifier.fillMaxWidth(),
    )
    Box(
      modifier = Modifier
        .fillMaxWidth()
        .weight(1f)
        .pointerInput(useTilt, tilt) {
          awaitEachGesture {
            val down = awaitFirstDown(requireUnconsumed = false)
            if (useTilt) {
              try {
                tilt.press()
                while (true) {
                  val change = awaitPointerEvent().changes.firstOrNull { it.id == down.id } ?: break
                  if (!change.pressed) break
                  change.consume()
                }
              } finally {
                tilt.release()
              }
              return@awaitEachGesture
            }
            val widthPx = size.width.toFloat().coerceAtLeast(1f)
            val half = widthPx * 0.44f
            val center = widthPx * 0.5f

            fun mapX(x: Float): Float {
              // Left drag -> positive steer (+1.0), Right drag -> negative steer (-1.0)
              val raw = ((center - x) / half).coerceIn(-1f, 1f)
              return if (abs(raw) < 0.03f) 0f else raw
            }

            onSteerUpdate(mapX(down.position.x), true)
            try {
              do {
                val event = awaitPointerEvent()
                val activeChange = event.changes.firstOrNull { it.id == down.id }
                if (activeChange != null && activeChange.pressed) {
                  activeChange.consume()
                  onSteerUpdate(mapX(activeChange.position.x), true)
                } else {
                  break
                }
              } while (true)
            } finally {
              // Guaranteed spring-return to center on release or touch cancellation
              onSteerUpdate(0f, false)
            }
          }
        },
      contentAlignment = Alignment.Center,
    ) {
      Canvas(modifier = Modifier.fillMaxSize()) {
        val w = size.width
        val h = size.height
        val trackH = (h * 0.55f).coerceIn(40f, 92f).coerceAtMost(h)
        val trackTop = (h - trackH) * 0.5f
        val padX = w * 0.06f
        val trackW = w - padX * 2f
        val cx = w * 0.5f
        val cy = h * 0.5f

        // Inset track background
        drawRoundRect(
          color = CwInset,
          topLeft = Offset(padX, trackTop),
          size = Size(trackW, trackH),
          cornerRadius = CornerRadius(trackH * 0.5f, trackH * 0.5f),
        )

        // Subtle tick marks
        for (i in -4..4) {
          val tx = cx + (i / 4f) * (trackW * 0.5f)
          val tickH = if (i == 0) trackH * 0.9f else trackH * 0.35f
          drawLine(
            color = if (i == 0) Color(0x66FFFFFF) else Color(0x28FFFFFF),
            start = Offset(tx, cy - tickH * 0.5f),
            end = Offset(tx, cy + tickH * 0.5f),
            strokeWidth = if (i == 0) 2.5f else 1.5f,
            cap = StrokeCap.Round,
          )
        }

        // Active fill bar from center (steerNorm > 0 is LEFT)
        val halfSpan = trackW * 0.5f
        val puckX = (cx - steerNorm * halfSpan).coerceIn(padX, padX + trackW)
        if (abs(steerNorm) > 0.01f) {
          val leftX = minOf(cx, puckX)
          val barW = abs(puckX - cx)
          drawRoundRect(
            color = accentColor.copy(alpha = 0.35f),
            topLeft = Offset(leftX, trackTop + 4f),
            size = Size(barW, trackH - 8f),
            cornerRadius = CornerRadius(12f, 12f),
          )
        }

        // Thumb puck
        val puckR = trackH * 0.48f
        drawCircle(
          color = if (active) accentColor else CwRaised,
          radius = puckR,
          center = Offset(puckX, cy),
        )
        drawCircle(
          color = if (active) CwFg else accentColor,
          radius = puckR,
          center = Offset(puckX, cy),
          style = androidx.compose.ui.graphics.drawscope.Stroke(width = 3.5f),
        )
        drawLine(
          color = if (active) CwCanvas else CwFg,
          start = Offset(puckX, cy - puckR * 0.38f),
          end = Offset(puckX, cy + puckR * 0.38f),
          strokeWidth = 4f,
          cap = StrokeCap.Round,
        )
      }
    }

    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
      Text(if (steerMode == "angle") "◀ 좌 (+${maxSteerAngleDeg}°)" else "◀ 좌 (+100%)", color = CwMuted, fontSize = 11.sp, fontFamily = FontFamily.Monospace)
      Text(
        text = if (useTilt) "기울기 ±45°" else "중립",
        color = CwSubtle,
        fontSize = 11.sp,
      )
      Text(if (steerMode == "angle") "우 (-${maxSteerAngleDeg}°) ▶" else "우 (-100%) ▶", color = CwMuted, fontSize = 11.sp, fontFamily = FontFamily.Monospace)
    }
  }
}

@Composable
private fun VerticalPedalCard(
  modifier: Modifier,
  label: String,
  subLabel: String,
  value: Float,
  maxMps2Tenths: Int,
  isBrake: Boolean,
  blockedText: String?,
  onPedalChange: (Float, Boolean) -> Unit,
) {
  var active by remember { mutableStateOf(false) }
  val color = if (isBrake) CwRed else CwGreen
  val softColor = if (isBrake) CwRedSoft else CwGreenSoft
  val pct = (value * 100f).roundToInt()
  val mps2 = value * (maxMps2Tenths * 0.1f)
  val sign = if (isBrake) "-" else "+"

  Column(
    modifier = modifier
      .clip(RoundedCornerShape(16.dp))
      .background(if (value > 0.02f) softColor else CwSurface)
      .border(
        1.5.dp,
        if (active || value > 0.02f) color else CwBorderDefault,
        RoundedCornerShape(16.dp),
      )
      .pointerInput(Unit) {
        awaitEachGesture {
          val down = awaitFirstDown(requireUnconsumed = false)
          val h = size.height.toFloat().coerceAtLeast(1f)

          fun mapY(y: Float): Float {
            // Bottom 12% = 0%, Top 10% = 100%
            val raw = (1f - (y / h))
            val scaled = (raw - 0.12f) / 0.78f
            return scaled.coerceIn(0f, 1f)
          }

          active = true
          onPedalChange(mapY(down.position.y), true)
          try {
            do {
              val event = awaitPointerEvent()
              val ch = event.changes.firstOrNull { it.id == down.id }
              if (ch != null && ch.pressed) {
                ch.consume()
                onPedalChange(mapY(ch.position.y), true)
              } else {
                break
              }
            } while (true)
          } finally {
            active = false
            onPedalChange(0f, false)
          }
        }
      }
      .padding(horizontal = 6.dp, vertical = 9.dp),
    horizontalAlignment = Alignment.CenterHorizontally,
    verticalArrangement = Arrangement.SpaceBetween,
  ) {
    Column(horizontalAlignment = Alignment.CenterHorizontally) {
      Text(label, color = color, fontSize = 14.sp, fontWeight = FontWeight.Bold, maxLines = 1)
      Text(subLabel, color = CwSubtle, fontSize = 10.sp, maxLines = 1, overflow = TextOverflow.Ellipsis)
    }

    Box(
      modifier = Modifier
        .fillMaxWidth()
        .weight(1f)
        .padding(vertical = 10.dp),
      contentAlignment = Alignment.Center,
    ) {
      Canvas(modifier = Modifier.fillMaxSize()) {
        val w = size.width
        val h = size.height
        val barW = (w * 0.56f).coerceIn(36f, 96f)
        val left = (w - barW) * 0.5f

        drawRoundRect(
          color = CwInset,
          topLeft = Offset(left, 0f),
          size = Size(barW, h),
          cornerRadius = CornerRadius(14f, 14f),
        )

        // 25/50/75% guide lines
        for (i in 1..3) {
          val gy = h * (1f - i * 0.25f)
          drawLine(
            color = Color(0x28FFFFFF),
            start = Offset(left + 6f, gy),
            end = Offset(left + barW - 6f, gy),
            strokeWidth = 1.5f,
          )
        }

        val fillH = (h * value.coerceIn(0f, 1f))
        if (fillH > 2f) {
          drawRoundRect(
            color = color.copy(alpha = if (blockedText != null) 0.28f else 0.85f),
            topLeft = Offset(left + 4f, h - fillH + 4f),
            size = Size(barW - 8f, (fillH - 8f).coerceAtLeast(4f)),
            cornerRadius = CornerRadius(10f, 10f),
          )
        }
      }

      if (blockedText != null) {
        Surface(
          shape = RoundedCornerShape(8.dp),
          color = CwCanvas.copy(alpha = 0.85f),
          border = BorderStroke(1.dp, CwAccent.copy(alpha = 0.5f)),
        ) {
          Text(
            text = blockedText,
            color = CwAccentFg,
            fontSize = 11.sp,
            fontWeight = FontWeight.Bold,
            textAlign = TextAlign.Center,
            modifier = Modifier.padding(horizontal = 8.dp, vertical = 4.dp),
          )
        }
      }
    }

    Column(horizontalAlignment = Alignment.CenterHorizontally) {
      Text(
        text = "$pct%",
        color = CwFg,
        fontSize = 20.sp,
        fontFamily = FontFamily.Monospace,
        fontWeight = FontWeight.Bold,
      )
      Text(
        text = String.format(Locale.US, "%s%.2f m/s²", sign, mps2),
        color = CwMuted,
        fontSize = 10.5.sp,
        fontFamily = FontFamily.Monospace,
      )
    }
  }
}

@Composable
private fun ControllerConfigDialog(
  initial: JoystickTuningConfig,
  onDismiss: () -> Unit,
  onSave: (JoystickTuningConfig) -> Unit,
) {
  var cfg by remember { mutableStateOf(initial) }

  Dialog(onDismissRequest = onDismiss) {
    Column(
      modifier = Modifier
        .fillMaxWidth()
        .clip(RoundedCornerShape(16.dp))
        .background(CwSurface)
        .border(1.dp, CwBorderDefault, RoundedCornerShape(16.dp))
        .padding(16.dp)
        .verticalScroll(rememberScrollState()),
      verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
      Text("로컬 컨트롤러 안전 · 제한 설정", color = CwFg, fontSize = 15.5.sp, fontWeight = FontWeight.Bold)

      // Steering mode toggle
      Row(
        modifier = Modifier.fillMaxWidth(),
        horizontalArrangement = Arrangement.spacedBy(8.dp),
      ) {
        ModeChoiceButton(
          modifier = Modifier.weight(1f),
          label = "각도 추종 (Angle)",
          selected = cfg.steerMode == "angle",
          onClick = { cfg = cfg.copy(steerMode = "angle") },
        )
        ModeChoiceButton(
          modifier = Modifier.weight(1f),
          label = "토크 직접 (Torque)",
          selected = cfg.steerMode == "torque",
          onClick = { cfg = cfg.copy(steerMode = "torque") },
        )
      }

      StepperRow(
        label = "시험 최고 제한 속도",
        valueText = "${cfg.maxSpeedKph} km/h",
        onMinus = { cfg = cfg.copy(maxSpeedKph = (cfg.maxSpeedKph - 5).coerceIn(5, 60)) },
        onPlus = { cfg = cfg.copy(maxSpeedKph = (cfg.maxSpeedKph + 5).coerceIn(5, 60)) },
      )
      if (cfg.steerMode == "angle") {
        StepperRow(
          label = "최대 목표 조향각",
          valueText = "${cfg.maxSteerAngleDeg}°",
          onMinus = { cfg = cfg.copy(maxSteerAngleDeg = (cfg.maxSteerAngleDeg - 15).coerceIn(30, 360)) },
          onPlus = { cfg = cfg.copy(maxSteerAngleDeg = (cfg.maxSteerAngleDeg + 15).coerceIn(30, 360)) },
        )
      } else {
        StepperRow(
          label = "최대 조향 토크",
          valueText = "${cfg.maxTorquePct}%",
          onMinus = { cfg = cfg.copy(maxTorquePct = (cfg.maxTorquePct - 5).coerceIn(20, 100)) },
          onPlus = { cfg = cfg.copy(maxTorquePct = (cfg.maxTorquePct + 5).coerceIn(20, 100)) },
        )
      }
      StepperRow(
        label = "최대 가속도 (악셀 100%)",
        valueText = String.format(Locale.US, "%.1f m/s²", cfg.maxAccelMps2Tenths * 0.1f),
        onMinus = { cfg = cfg.copy(maxAccelMps2Tenths = (cfg.maxAccelMps2Tenths - 1).coerceIn(3, 20)) },
        onPlus = { cfg = cfg.copy(maxAccelMps2Tenths = (cfg.maxAccelMps2Tenths + 1).coerceIn(3, 20)) },
      )
      StepperRow(
        label = "최대 감속도 (브레이크 100%)",
        valueText = String.format(Locale.US, "%.1f m/s²", cfg.maxDecelMps2Tenths * 0.1f),
        onMinus = { cfg = cfg.copy(maxDecelMps2Tenths = (cfg.maxDecelMps2Tenths - 2).coerceIn(5, 35)) },
        onPlus = { cfg = cfg.copy(maxDecelMps2Tenths = (cfg.maxDecelMps2Tenths + 2).coerceIn(5, 35)) },
      )

      ToggleSettingRow(
        label = "조향 좌우 반전",
        checked = cfg.steerInvert,
        onCheckedChange = { cfg = cfg.copy(steerInvert = it) },
      )

      Row(
        modifier = Modifier.fillMaxWidth(),
        horizontalArrangement = Arrangement.spacedBy(8.dp),
      ) {
        OutlinedButton(
          onClick = onDismiss,
          modifier = Modifier.weight(1f),
          shape = RoundedCornerShape(10.dp),
          border = BorderStroke(1.dp, CwBorderDefault),
          colors = ButtonDefaults.outlinedButtonColors(contentColor = CwMuted),
        ) {
          Text("취소")
        }
        Button(
          onClick = { onSave(cfg.copy(deadmanRequired = false)) },
          modifier = Modifier.weight(1f),
          shape = RoundedCornerShape(10.dp),
          colors = ButtonDefaults.buttonColors(containerColor = CwAccent, contentColor = CwOnAccent),
          contentPadding = PaddingValues(vertical = 10.dp),
        ) {
          Text("콤마에 저장", fontWeight = FontWeight.Bold)
        }
      }
    }
  }
}

@Composable
private fun ModeChoiceButton(
  modifier: Modifier,
  label: String,
  selected: Boolean,
  onClick: () -> Unit,
) {
  Box(
    modifier = modifier
      .clip(RoundedCornerShape(10.dp))
      .background(if (selected) CwAccentSoft else CwRaised)
      .border(1.dp, if (selected) CwAccent else CwBorderDefault, RoundedCornerShape(10.dp))
      .clickable(onClick = onClick)
      .padding(vertical = 10.dp),
    contentAlignment = Alignment.Center,
  ) {
    Text(
      text = label,
      color = if (selected) CwAccentFg else CwMuted,
      fontSize = 12.sp,
      fontWeight = FontWeight.SemiBold,
    )
  }
}

@Composable
private fun StepperRow(
  label: String,
  valueText: String,
  onMinus: () -> Unit,
  onPlus: () -> Unit,
) {
  Row(
    modifier = Modifier
      .fillMaxWidth()
      .clip(RoundedCornerShape(10.dp))
      .background(CwInset)
      .border(1.dp, CwBorderSubtle, RoundedCornerShape(10.dp))
      .padding(horizontal = 12.dp, vertical = 8.dp),
    verticalAlignment = Alignment.CenterVertically,
    horizontalArrangement = Arrangement.SpaceBetween,
  ) {
    Text(label, color = CwFg, fontSize = 12.sp, modifier = Modifier.weight(1f))
    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
      Box(
        modifier = Modifier
          .size(30.dp)
          .clip(RoundedCornerShape(8.dp))
          .background(CwRaised)
          .border(1.dp, CwBorderDefault, RoundedCornerShape(8.dp))
          .clickable(onClick = onMinus),
        contentAlignment = Alignment.Center,
      ) {
        Text("−", color = CwFg, fontSize = 16.sp, fontWeight = FontWeight.Bold)
      }
      Text(
        text = valueText,
        color = CwBlue,
        fontSize = 12.5.sp,
        fontFamily = FontFamily.Monospace,
        fontWeight = FontWeight.Bold,
      )
      Box(
        modifier = Modifier
          .size(30.dp)
          .clip(RoundedCornerShape(8.dp))
          .background(CwRaised)
          .border(1.dp, CwBorderDefault, RoundedCornerShape(8.dp))
          .clickable(onClick = onPlus),
        contentAlignment = Alignment.Center,
      ) {
        Text("+", color = CwFg, fontSize = 16.sp, fontWeight = FontWeight.Bold)
      }
    }
  }
}

@Composable
private fun ToggleSettingRow(
  label: String,
  checked: Boolean,
  onCheckedChange: (Boolean) -> Unit,
) {
  Row(
    modifier = Modifier
      .fillMaxWidth()
      .clip(RoundedCornerShape(10.dp))
      .background(CwInset)
      .border(1.dp, CwBorderSubtle, RoundedCornerShape(10.dp))
      .padding(horizontal = 12.dp, vertical = 4.dp),
    verticalAlignment = Alignment.CenterVertically,
    horizontalArrangement = Arrangement.SpaceBetween,
  ) {
    Text(label, color = CwFg, fontSize = 12.sp)
    Switch(
      checked = checked,
      onCheckedChange = onCheckedChange,
      colors = SwitchDefaults.colors(
        checkedThumbColor = CwOnAccent,
        checkedTrackColor = CwAccent,
        uncheckedThumbColor = CwSubtle,
        uncheckedTrackColor = CwRaised,
        uncheckedBorderColor = CwBorderDefault,
      ),
    )
  }
}
