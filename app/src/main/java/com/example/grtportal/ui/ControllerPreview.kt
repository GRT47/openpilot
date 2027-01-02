package com.example.grtportal.ui

import android.graphics.Bitmap
import android.os.SystemClock
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.selection.selectableGroup
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.edit
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.repeatOnLifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.compose.currentStateAsState
import com.example.grtportal.data.CameraLens
import com.example.grtportal.data.ControllerCamera
import com.example.grtportal.data.ControllerClient
import com.example.grtportal.theme.CwAccent
import com.example.grtportal.theme.CwBorderDefault
import com.example.grtportal.theme.CwFg
import com.example.grtportal.theme.CwInset
import com.example.grtportal.theme.CwMuted
import com.example.grtportal.theme.CwOnAccent
import com.example.grtportal.theme.CwRaised
import com.example.grtportal.theme.CwSurface
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.withContext

@Composable
internal fun ControllerPreview(
  client: ControllerClient,
  connected: Boolean,
  onroad: Boolean,
  modifier: Modifier,
) {
  val context = LocalContext.current
  val prefs = remember(context) { context.getSharedPreferences("grt_portal_prefs", 0) }
  var lens by remember {
    val saved = prefs.getString("controller_camera", null)
    mutableStateOf(CameraLens.entries.firstOrNull { it.name == saved } ?: CameraLens.ROAD)
  }
  val session by client.camera.collectAsState()
  val lifecycle by LocalLifecycleOwner.current.lifecycle.currentStateAsState()
  val visible = lifecycle == Lifecycle.State.RESUMED && LocalWindowInfo.current.isWindowFocused

  Column(
    modifier.clip(RoundedCornerShape(16.dp)).background(CwSurface)
      .border(1.dp, CwBorderDefault, RoundedCornerShape(16.dp)).padding(5.dp),
    verticalArrangement = Arrangement.spacedBy(4.dp),
  ) {
    Row(
      Modifier.fillMaxWidth().height(36.dp).selectableGroup(),
      horizontalArrangement = Arrangement.spacedBy(3.dp),
    ) {
      for (item in CameraLens.entries) {
        val selected = item == lens
        Box(
          Modifier.weight(1f).height(36.dp).clip(RoundedCornerShape(9.dp))
            .background(if (selected) CwAccent else CwRaised)
            .semantics { contentDescription = "전방 카메라 ${item.label}" }
            .selectable(selected, role = Role.RadioButton) {
              lens = item
              prefs.edit { putString("controller_camera", item.name) }
            },
          contentAlignment = Alignment.Center,
        ) {
          Text(item.label, color = if (selected) CwOnAccent else CwFg,
            fontWeight = FontWeight.Bold, fontSize = 12.sp, maxLines = 1)
        }
      }
    }
    Box(
      Modifier.fillMaxWidth().weight(1f).clip(RoundedCornerShape(11.dp)).background(CwInset),
      contentAlignment = Alignment.Center,
    ) {
      val current = session
      when {
        lens == CameraLens.OFF -> CameraMessage("전방 영상 꺼짐")
        !visible -> CameraMessage("영상 일시 정지")
        !connected || current == null -> CameraMessage("기기 연결 대기")
        !onroad -> CameraMessage("차량 카메라 대기")
        else -> key(current, lens) { CameraVideo(client, current, lens) }
      }
    }
  }
}

private class Preview(val message: String, val bitmap: Bitmap? = null, val capturedAt: Long = 0L)

@Composable
private fun CameraVideo(client: ControllerClient, session: ControllerCamera, lens: CameraLens) {
  var preview by remember { mutableStateOf(Preview("전방 영상 연결 중")) }
  val lifecycle = LocalLifecycleOwner.current.lifecycle
  LaunchedEffect(client, session, lens, lifecycle) {
    lifecycle.repeatOnLifecycle(Lifecycle.State.RESUMED) {
      withContext(Dispatchers.IO) {
        while (isActive && client.camera.value === session) {
          try {
            session.stream(lens) { bitmap, capturedAt ->
              preview = Preview("", bitmap, capturedAt)
            }
          } catch (error: ControllerCamera.Unavailable) {
            preview = Preview(when (error.status) {
              401 -> "기기 인증을 확인하세요"
              403 -> "콤마에서 Carrot Vision 사용을 켜세요"
              404, 405 -> "콤마 소프트웨어 업데이트 필요"
              409 -> "조이스틱 연결 대기"
              429 -> "카메라 전환 중"
              else -> "카메라 응답 대기"
            })
            if (error.status in listOf(401, 404, 405)) break
            delay(when (error.status) {
              429 -> 300L
              409 -> 800L
              else -> 3000L
            })
          } catch (cancelled: CancellationException) {
            throw cancelled
          } catch (_: Exception) {
            // A disconnected Android HTTP transport can also throw IllegalStateException.
            preview = Preview("영상 끊김 · 재연결 중")
            delay(1200L)
          }
        }
      }
    }
  }

  // Expire a stalled picture independently of the blocking socket read and reconnection timer.
  val frame = preview
  val leftMs = frame.capturedAt + ControllerCamera.MAX_AGE_MS - SystemClock.elapsedRealtime()
  if (frame.bitmap == null || leftMs <= 0) {
    CameraMessage(frame.message.ifEmpty { "영상 지연" })
    return
  }
  LaunchedEffect(frame) {
    delay(leftMs)
    if (preview === frame) preview = Preview("영상 지연")
  }
  Box(Modifier.fillMaxSize()) {
    Image(frame.bitmap.asImageBitmap(), "${lens.label} 전방 영상", Modifier.fillMaxSize(), contentScale = ContentScale.Fit)
    Text("참고 영상", color = Color.White, fontSize = 10.sp, lineHeight = 13.sp,
      modifier = Modifier.align(Alignment.BottomStart).padding(5.dp)
        .background(Color.Black.copy(alpha = 0.65f), RoundedCornerShape(5.dp)).padding(horizontal = 5.dp, vertical = 2.dp))
  }
}

@Composable
private fun CameraMessage(message: String) {
  Text(message, color = CwMuted, textAlign = TextAlign.Center, fontSize = 11.sp,
    lineHeight = 15.sp, modifier = Modifier.padding(horizontal = 6.dp))
}
