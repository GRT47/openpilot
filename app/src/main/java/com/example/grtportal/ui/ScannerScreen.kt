package com.example.grtportal.ui

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.systemBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.example.grtportal.R
import com.example.grtportal.data.DiscoveredDevice
import com.example.grtportal.data.NetworkScanner
import com.example.grtportal.data.ScanProgress
import com.example.grtportal.theme.CwAccent
import com.example.grtportal.theme.CwAccentFg
import com.example.grtportal.theme.CwAccentSoft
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
import com.example.grtportal.theme.CwSubtle
import com.example.grtportal.theme.CwSurface

@Composable
fun ScannerScreen(
  scanState: ScanProgress,
  savedIps: List<String>,
  manualProbing: Boolean,
  manualError: String?,
  onRescan: () -> Unit,
  onOpenDevice: (ip: String, port: Int) -> Unit,
  onProbeManualIp: (String) -> Unit,
  onRemoveSavedIp: (String) -> Unit,
) {
  var manualIp by rememberSaveable { mutableStateOf(savedIps.firstOrNull() ?: "") }

  Column(
    modifier = Modifier
      .fillMaxSize()
      .background(CwCanvas)
      .systemBarsPadding(),
  ) {
    // Sticky Modern Carrot Web-style header
    Row(
      modifier = Modifier
        .fillMaxWidth()
        .background(CwSurface)
        .padding(horizontal = 16.dp, vertical = 12.dp),
      verticalAlignment = Alignment.CenterVertically,
      horizontalArrangement = Arrangement.SpaceBetween,
    ) {
      Row(verticalAlignment = Alignment.CenterVertically) {
        Box(
          modifier = Modifier
            .size(10.dp)
            .clip(CircleShape)
            .background(if (scanState.devices.any { it.hasAnyPort }) CwGreen else CwAccent),
        )
        Spacer(Modifier.width(10.dp))
        Column {
          Text(
            text = "GRT Portal",
            color = CwFg,
            fontSize = 18.sp,
            fontWeight = FontWeight.Bold,
          )
          Text(
            text = "7000 · Carrot Web / 7001 · grt_config",
            color = CwSubtle,
            fontSize = 11.5.sp,
          )
        }
      }

      OutlinedButton(
        onClick = onRescan,
        shape = RoundedCornerShape(10.dp),
        border = BorderStroke(1.dp, if (scanState.scanning) CwAccent else CwBorderDefault),
        colors = ButtonDefaults.outlinedButtonColors(
          containerColor = if (scanState.scanning) CwAccentSoft else CwRaised,
          contentColor = if (scanState.scanning) CwAccentFg else CwFg,
        ),
        contentPadding = PaddingValues(horizontal = 12.dp, vertical = 0.dp),
        modifier = Modifier.height(36.dp),
      ) {
        if (scanState.scanning) {
          CircularProgressIndicator(
            modifier = Modifier.size(14.dp),
            strokeWidth = 2.dp,
            color = CwAccentFg,
          )
          Spacer(Modifier.width(6.dp))
          Text("중지", fontSize = 12.5.sp, fontWeight = FontWeight.SemiBold)
        } else {
          Icon(
            painter = painterResource(R.drawable.ic_refresh),
            contentDescription = null,
            tint = CwFg,
            modifier = Modifier.size(15.dp),
          )
          Spacer(Modifier.width(6.dp))
          Text("다시 스캔", fontSize = 12.5.sp, fontWeight = FontWeight.SemiBold)
        }
      }
    }

    // Divider + thin progress bar
    if (scanState.scanning) {
      LinearProgressIndicator(
        progress = { scanState.fraction },
        modifier = Modifier
          .fillMaxWidth()
          .height(2.5.dp),
        color = CwAccent,
        trackColor = CwBorderSubtle,
      )
    } else {
      Box(
        modifier = Modifier
          .fillMaxWidth()
          .height(1.dp)
          .background(CwBorderSubtle),
      )
    }

    LazyColumn(
      modifier = Modifier
        .fillMaxSize()
        .weight(1f),
      contentPadding = PaddingValues(horizontal = 16.dp, vertical = 14.dp),
      verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
      // Status bar card
      item {
        val subnetText = if (scanState.subnets.isEmpty()) {
          "활성 Wi-Fi / 핫스팟 없음"
        } else {
          scanState.subnets.joinToString(", ") { "$it.x" }
        }
        val stateText = when {
          scanState.scanning -> "네트워크 검색 중 (${scanState.scannedCount}/${scanState.totalCount})"
          scanState.devices.any { it.hasAnyPort } -> "${scanState.devices.count { it.hasAnyPort }}개 기기 발견 · 접속할 포트를 선택하세요"
          scanState.error != null -> scanState.error
          else -> "감지된 기기가 없습니다 · 아래에서 다시 스캔하거나 IP를 입력하세요"
        }
        Column(
          modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(12.dp))
            .background(CwSurface)
            .border(1.dp, CwBorderSubtle, RoundedCornerShape(12.dp))
            .padding(horizontal = 14.dp, vertical = 12.dp),
          verticalArrangement = Arrangement.spacedBy(4.dp),
        ) {
          Text(
            text = "검색 대역: $subnetText",
            color = CwSubtle,
            fontSize = 11.5.sp,
            fontFamily = FontFamily.Monospace,
          )
          Text(
            text = stateText,
            color = if (scanState.error != null && !scanState.scanning) CwRed else CwMuted,
            fontSize = 13.sp,
            lineHeight = 18.sp,
          )
        }
      }

      // Always pin the most recently connected IP at the top (even before scan finishes)
      val lastConnectedIp = savedIps.firstOrNull()
      if (lastConnectedIp != null) {
        val lastDevice = scanState.devices.firstOrNull { it.ip == lastConnectedIp }
        val isCheckingLast = scanState.scanning && lastDevice == null && lastConnectedIp !in scanState.probedIps
        item(key = "last-$lastConnectedIp") {
          DeviceCard(
            device = lastDevice ?: DiscoveredDevice(
              ip = lastConnectedIp,
              hasPort7000 = false,
              hasPort7001 = false,
              rttMs = 0L,
              isManual = true,
            ),
            isLastConnected = true,
            isChecking = isCheckingLast,
            onOpenPort = { port -> onOpenDevice(lastConnectedIp, port) },
            onRemove = if (lastDevice == null && !isCheckingLast) ({ onRemoveSavedIp(lastConnectedIp) }) else null,
          )
        }
      }

      // Other discovered device cards
      val otherDevices = scanState.devices.filterNot { it.ip == lastConnectedIp }
      items(otherDevices, key = { it.ip }) { device ->
        DeviceCard(
          device = device,
          onOpenPort = { port -> onOpenDevice(device.ip, port) },
          onRemove = if (device.isManual && !device.hasAnyPort) ({ onRemoveSavedIp(device.ip) }) else null,
        )
      }

      // Empty state helper
      if (scanState.devices.isEmpty() && !scanState.scanning) {
        item {
          Column(
            modifier = Modifier
              .fillMaxWidth()
              .clip(RoundedCornerShape(14.dp))
              .background(CwSurface)
              .border(1.dp, CwBorderSubtle, RoundedCornerShape(14.dp))
              .padding(horizontal = 16.dp, vertical = 22.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(8.dp),
          ) {
            Text(
              text = "기기를 찾지 못했습니다",
              color = CwFg,
              fontSize = 15.sp,
              fontWeight = FontWeight.SemiBold,
            )
            Text(
              text = "휴대폰과 콤마 기기가 같은 Wi-Fi 또는 핫스팟에 연결되어 있고, 기기가 켜져 있는지 확인해 주세요.",
              color = CwSubtle,
              fontSize = 12.5.sp,
              lineHeight = 18.sp,
            )
          }
        }
      }

      // Earlier saved IPs (excluding the top-pinned most recently connected IP)
      val unseenSaved = savedIps.filter { ip -> ip != lastConnectedIp && scanState.devices.none { it.ip == ip } }
      if (unseenSaved.isNotEmpty() && !scanState.scanning) {
        item {
          Text(
            text = "최근 접속 IP",
            color = CwSubtle,
            fontSize = 12.sp,
            fontWeight = FontWeight.SemiBold,
            modifier = Modifier.padding(top = 6.dp, start = 2.dp),
          )
        }
        items(unseenSaved, key = { "saved-$it" }) { ip ->
          Row(
            modifier = Modifier
              .fillMaxWidth()
              .clip(RoundedCornerShape(12.dp))
              .background(CwSurface)
              .border(1.dp, CwBorderSubtle, RoundedCornerShape(12.dp))
              .padding(horizontal = 14.dp, vertical = 10.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween,
          ) {
            Column(modifier = Modifier.weight(1f)) {
              Text(
                text = ip,
                color = CwFg,
                fontSize = 14.sp,
                fontFamily = FontFamily.Monospace,
                fontWeight = FontWeight.SemiBold,
              )
              Text(
                text = "현재 응답 없음 · 포트 직접 시도 가능",
                color = CwSubtle,
                fontSize = 11.5.sp,
              )
            }
            Row(horizontalArrangement = Arrangement.spacedBy(6.dp), verticalAlignment = Alignment.CenterVertically) {
              MiniPortButton(label = "7000") { onOpenDevice(ip, NetworkScanner.PORT_CARROT_WEB) }
              MiniPortButton(label = "7001") { onOpenDevice(ip, NetworkScanner.PORT_GRT_CONFIG) }
              Icon(
                painter = painterResource(R.drawable.ic_close),
                contentDescription = "삭제",
                tint = CwSubtle,
                modifier = Modifier
                  .size(28.dp)
                  .clip(CircleShape)
                  .clickable { onRemoveSavedIp(ip) }
                  .padding(5.dp),
              )
            }
          }
        }
      }

      // Manual IP input card
      item {
        Spacer(Modifier.height(4.dp))
        Column(
          modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(14.dp))
            .background(CwSurface)
            .border(1.dp, CwBorderSubtle, RoundedCornerShape(14.dp))
            .padding(14.dp),
          verticalArrangement = Arrangement.spacedBy(10.dp),
        ) {
          Text(
            text = "직접 IP 입력",
            color = CwFg,
            fontSize = 13.5.sp,
            fontWeight = FontWeight.SemiBold,
          )
          Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(8.dp),
          ) {
            Box(
              modifier = Modifier
                .weight(1f)
                .height(42.dp)
                .clip(RoundedCornerShape(10.dp))
                .background(CwInset)
                .border(1.dp, CwBorderDefault, RoundedCornerShape(10.dp))
                .padding(horizontal = 12.dp),
              contentAlignment = Alignment.CenterStart,
            ) {
              if (manualIp.isEmpty()) {
                Text(
                  text = "예: 192.168.1.124",
                  color = CwSubtle,
                  fontSize = 13.5.sp,
                  fontFamily = FontFamily.Monospace,
                )
              }
              BasicTextField(
                value = manualIp,
                onValueChange = { manualIp = it },
                singleLine = true,
                textStyle = TextStyle(
                  color = CwFg,
                  fontSize = 14.sp,
                  fontFamily = FontFamily.Monospace,
                ),
                cursorBrush = SolidColor(CwAccent),
                keyboardOptions = KeyboardOptions(
                  keyboardType = KeyboardType.Uri,
                  imeAction = ImeAction.Search,
                ),
                keyboardActions = KeyboardActions(onSearch = { onProbeManualIp(manualIp) }),
                modifier = Modifier.fillMaxWidth(),
              )
            }

            Button(
              onClick = { onProbeManualIp(manualIp) },
              enabled = !manualProbing && manualIp.isNotBlank(),
              shape = RoundedCornerShape(10.dp),
              colors = ButtonDefaults.buttonColors(
                containerColor = CwAccent,
                contentColor = CwOnAccent,
                disabledContainerColor = CwRaised,
                disabledContentColor = CwSubtle,
              ),
              contentPadding = PaddingValues(horizontal = 14.dp, vertical = 0.dp),
              modifier = Modifier.height(42.dp),
            ) {
              if (manualProbing) {
                CircularProgressIndicator(
                  modifier = Modifier.size(16.dp),
                  strokeWidth = 2.dp,
                  color = CwOnAccent,
                )
              } else {
                Text("확인", fontSize = 13.5.sp, fontWeight = FontWeight.Bold)
              }
            }
          }
          if (manualError != null) {
            Text(
              text = manualError,
              color = CwAccentFg,
              fontSize = 12.sp,
              lineHeight = 16.sp,
            )
          }
        }
      }
    }
  }
}

@Composable
private fun DeviceCard(
  device: DiscoveredDevice,
  isLastConnected: Boolean = false,
  isChecking: Boolean = false,
  onOpenPort: (Int) -> Unit,
  onRemove: (() -> Unit)?,
) {
  Column(
    modifier = Modifier
      .fillMaxWidth()
      .clip(RoundedCornerShape(14.dp))
      .background(CwSurface)
      .border(
        1.dp,
        if (device.hasAnyPort || isLastConnected) CwBorderDefault else CwBorderSubtle,
        RoundedCornerShape(14.dp),
      )
      .padding(14.dp),
    verticalArrangement = Arrangement.spacedBy(12.dp),
  ) {
    Row(
      modifier = Modifier.fillMaxWidth(),
      verticalAlignment = Alignment.CenterVertically,
      horizontalArrangement = Arrangement.SpaceBetween,
    ) {
      Column(verticalArrangement = Arrangement.spacedBy(5.dp)) {
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
          Text(
            text = device.ip,
            color = CwFg,
            fontSize = 17.sp,
            fontFamily = FontFamily.Monospace,
            fontWeight = FontWeight.Bold,
          )
          if (isLastConnected) {
            Surface(
              shape = RoundedCornerShape(999.dp),
              color = CwAccentSoft,
              border = BorderStroke(1.dp, CwAccent.copy(alpha = 0.5f)),
            ) {
              Text(
                text = "최근 접속",
                color = CwAccentFg,
                fontSize = 10.5.sp,
                fontWeight = FontWeight.SemiBold,
                modifier = Modifier.padding(horizontal = 7.dp, vertical = 1.5.dp),
              )
            }
          }
        }
        Row(horizontalArrangement = Arrangement.spacedBy(6.dp), verticalAlignment = Alignment.CenterVertically) {
          if (isChecking) {
            CircularProgressIndicator(
              modifier = Modifier.size(12.dp),
              strokeWidth = 1.8.dp,
              color = CwAccentFg,
            )
            Text(
              text = "응답 확인 중…",
              color = CwSubtle,
              fontSize = 11.5.sp,
            )
          } else {
            PortBadge(port = 7000, detected = device.hasPort7000)
            PortBadge(port = 7001, detected = device.hasPort7001)
            if (device.rttMs > 0L) {
              Text(
                text = "${device.rttMs}ms",
                color = CwSubtle,
                fontSize = 11.sp,
                fontFamily = FontFamily.Monospace,
              )
            } else if (isLastConnected && !device.hasAnyPort) {
              Text(
                text = "현재 응답 없음",
                color = CwSubtle,
                fontSize = 11.sp,
              )
            }
          }
        }
      }
      if (onRemove != null) {
        Icon(
          painter = painterResource(R.drawable.ic_close),
          contentDescription = "삭제",
          tint = CwSubtle,
          modifier = Modifier
            .size(30.dp)
            .clip(CircleShape)
            .clickable(onClick = onRemove)
            .padding(6.dp),
        )
      }
    }

    // Side-by-side explicit choice: 7000 vs 7001
    Row(
      modifier = Modifier.fillMaxWidth(),
      horizontalArrangement = Arrangement.spacedBy(10.dp),
    ) {
      PortLaunchButton(
        modifier = Modifier.weight(1f),
        port = 7000,
        title = "Carrot Web",
        detected = device.hasPort7000,
        checking = isChecking,
        primary = device.hasPort7000 && !device.hasPort7001,
        onClick = { onOpenPort(NetworkScanner.PORT_CARROT_WEB) },
      )
      PortLaunchButton(
        modifier = Modifier.weight(1f),
        port = 7001,
        title = "grt_config",
        detected = device.hasPort7001,
        checking = isChecking,
        primary = device.hasPort7001,
        onClick = { onOpenPort(NetworkScanner.PORT_GRT_CONFIG) },
      )
    }
  }
}

@Composable
private fun PortBadge(port: Int, detected: Boolean) {
  Surface(
    shape = RoundedCornerShape(999.dp),
    color = if (detected) CwGreenSoft else CwRaised,
    border = BorderStroke(1.dp, if (detected) CwGreen.copy(alpha = 0.45f) else CwBorderSubtle),
  ) {
    Row(
      modifier = Modifier.padding(horizontal = 8.dp, vertical = 2.dp),
      verticalAlignment = Alignment.CenterVertically,
      horizontalArrangement = Arrangement.spacedBy(4.dp),
    ) {
      Box(
        modifier = Modifier
          .size(6.dp)
          .clip(CircleShape)
          .background(if (detected) CwGreen else CwSubtle.copy(alpha = 0.4f)),
      )
      Text(
        text = if (detected) "$port 감지" else "$port 없음",
        color = if (detected) CwGreen else CwSubtle,
        fontSize = 11.sp,
        fontFamily = FontFamily.Monospace,
        fontWeight = FontWeight.Medium,
      )
    }
  }
}

@Composable
private fun PortLaunchButton(
  modifier: Modifier,
  port: Int,
  title: String,
  detected: Boolean,
  checking: Boolean = false,
  primary: Boolean,
  onClick: () -> Unit,
) {
  val bg = when {
    primary && detected -> CwAccent
    detected -> CwRaised
    else -> CwInset
  }
  val border = when {
    primary && detected -> CwAccent
    detected -> CwBorderDefault
    else -> CwBorderSubtle
  }
  val titleColor = when {
    primary && detected -> CwOnAccent
    detected || checking -> CwFg
    else -> CwSubtle
  }
  val subColor = when {
    primary && detected -> CwOnAccent.copy(alpha = 0.78f)
    detected || checking -> CwMuted
    else -> CwSubtle.copy(alpha = 0.7f)
  }

  Column(
    modifier = modifier
      .clip(RoundedCornerShape(11.dp))
      .background(bg)
      .border(1.dp, border, RoundedCornerShape(11.dp))
      .clickable(onClick = onClick)
      .padding(horizontal = 12.dp, vertical = 12.dp),
    verticalArrangement = Arrangement.spacedBy(2.dp),
  ) {
    Text(
      text = ":$port",
      color = titleColor,
      fontSize = 15.5.sp,
      fontFamily = FontFamily.Monospace,
      fontWeight = FontWeight.Bold,
    )
    Text(
      text = when {
        detected -> title
        checking -> "$title (바로 열기)"
        else -> "$title (시도)"
      },
      color = subColor,
      fontSize = 12.sp,
      fontWeight = FontWeight.Medium,
    )
  }
}

@Composable
private fun MiniPortButton(label: String, onClick: () -> Unit) {
  Box(
    modifier = Modifier
      .clip(RoundedCornerShape(8.dp))
      .background(CwRaised)
      .border(1.dp, CwBorderDefault, RoundedCornerShape(8.dp))
      .clickable(onClick = onClick)
      .padding(horizontal = 10.dp, vertical = 6.dp),
  ) {
    Text(
      text = label,
      color = CwFg,
      fontSize = 12.sp,
      fontFamily = FontFamily.Monospace,
      fontWeight = FontWeight.SemiBold,
    )
  }
}
