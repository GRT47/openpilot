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
import androidx.compose.material3.Switch
import androidx.compose.material3.SwitchDefaults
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
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.example.grtportal.R
import com.example.grtportal.data.DiscoveredDevice
import com.example.grtportal.data.NetworkScanner
import com.example.grtportal.data.ScanProgress
import com.example.grtportal.data.TailscaleStatus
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
import com.example.grtportal.theme.CwSubtle
import com.example.grtportal.theme.CwSurface

@Composable
fun ScannerScreen(
  scanState: ScanProgress,
  savedIps: List<String>,
  manualProbing: Boolean,
  manualError: String?,
  tailscaleEnabled: Boolean,
  tailscaleHost: String,
  tailscaleApiKey: String,
  autoSwitchEnabled: Boolean,
  tailscaleStatus: TailscaleStatus?,
  tailscaleProbing: Boolean,
  tailscaleError: String?,
  pairingBusy: Boolean,
  pairingMessage: String?,
  pairingIsError: Boolean,
  onRescan: () -> Unit,
  onOpenDevice: (ip: String, port: Int) -> Unit,
  onOpenController: (mode: com.example.grtportal.data.ConnectionMode, host: String) -> Unit,
  onProbeManualIp: (String) -> Unit,
  onRemoveSavedIp: (String) -> Unit,
  onTailscaleEnabledChange: (Boolean) -> Unit,
  onTailscaleHostChange: (String) -> Unit,
  onTailscaleApiKeyChange: (String) -> Unit,
  onAutoSwitchEnabledChange: (Boolean) -> Unit,
  onProbeTailscale: () -> Unit,
  onOpenTailscale: (port: Int) -> Unit,
  onScanQr: () -> Unit,
  onSubmitPairingCode: (String) -> Unit,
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
            .background(
              when {
                scanState.devices.any { it.hasAnyPort } -> CwGreen
                tailscaleEnabled && tailscaleStatus?.hasAnyPort == true -> CwBlue
                else -> CwAccent
              },
            ),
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
          else -> "감지된 기기가 없습니다 · 아래에서 다시 스캔하거나 Tailscale을 사용하세요"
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
            onOpenController = { onOpenController(com.example.grtportal.data.ConnectionMode.LAN, lastConnectedIp) },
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
          onOpenController = { onOpenController(com.example.grtportal.data.ConnectionMode.LAN, device.ip) },
          onRemove = if (device.isManual && !device.hasAnyPort) ({ onRemoveSavedIp(device.ip) }) else null,
        )
      }

      // Tailscale remote access & automatic LAN<->Tailscale failover card
      item(key = "tailscale-card") {
        TailscaleCard(
          enabled = tailscaleEnabled,
          host = tailscaleHost,
          apiKey = tailscaleApiKey,
          autoSwitchEnabled = autoSwitchEnabled,
          status = tailscaleStatus,
          probing = tailscaleProbing,
          error = tailscaleError,
          pairingBusy = pairingBusy,
          pairingMessage = pairingMessage,
          pairingIsError = pairingIsError,
          onEnabledChange = onTailscaleEnabledChange,
          onHostChange = onTailscaleHostChange,
          onApiKeyChange = onTailscaleApiKeyChange,
          onAutoSwitchChange = onAutoSwitchEnabledChange,
          onProbe = onProbeTailscale,
          onOpenPort = onOpenTailscale,
          onOpenController = {
            val clean = NetworkScanner.normalizeTailscaleHost(tailscaleHost)
            if (clean.isNotEmpty()) onOpenController(com.example.grtportal.data.ConnectionMode.TAILSCALE, clean)
          },
          onScanQr = onScanQr,
          onSubmitPairingCode = onSubmitPairingCode,
        )
      }

      // Empty state helper
      if (scanState.devices.isEmpty() && !scanState.scanning && !(tailscaleEnabled && tailscaleStatus?.hasAnyPort == true)) {
        item {
          Column(
            modifier = Modifier
              .fillMaxWidth()
              .clip(RoundedCornerShape(14.dp))
              .background(CwSurface)
              .border(1.dp, CwBorderSubtle, RoundedCornerShape(14.dp))
              .padding(horizontal = 16.dp, vertical = 20.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(6.dp),
          ) {
            Text(
              text = "내부망 기기를 찾지 못했습니다",
              color = CwFg,
              fontSize = 14.5.sp,
              fontWeight = FontWeight.SemiBold,
            )
            Text(
              text = "같은 Wi-Fi/핫스팟에 연결하거나, 위 Tailscale 원격 접속으로 7000 · 7001 웹에 접속할 수 있습니다.",
              color = CwSubtle,
              fontSize = 12.sp,
              lineHeight = 17.sp,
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
              MiniPortButton(label = "패드") { onOpenController(com.example.grtportal.data.ConnectionMode.LAN, ip) }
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
            text = "직접 IP 입력 (내부망)",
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
private fun TailscaleCard(
  enabled: Boolean,
  host: String,
  apiKey: String,
  autoSwitchEnabled: Boolean,
  status: TailscaleStatus?,
  probing: Boolean,
  error: String?,
  pairingBusy: Boolean,
  pairingMessage: String?,
  pairingIsError: Boolean,
  onEnabledChange: (Boolean) -> Unit,
  onHostChange: (String) -> Unit,
  onApiKeyChange: (String) -> Unit,
  onAutoSwitchChange: (Boolean) -> Unit,
  onProbe: () -> Unit,
  onOpenPort: (Int) -> Unit,
  onOpenController: () -> Unit,
  onScanQr: () -> Unit,
  onSubmitPairingCode: (String) -> Unit,
) {
  var showApiKey by rememberSaveable { mutableStateOf(false) }
  var manualCode by rememberSaveable { mutableStateOf("") }
  val cleanHost = NetworkScanner.normalizeTailscaleHost(host)
  val isFunnel = NetworkScanner.isFunnelDomain(cleanHost)
  val hasAnyPort = status?.hasAnyPort == true

  Column(
    modifier = Modifier
      .fillMaxWidth()
      .clip(RoundedCornerShape(14.dp))
      .background(CwSurface)
      .border(
        1.dp,
        if (enabled && hasAnyPort) CwBlue.copy(alpha = 0.55f) else CwBorderSubtle,
        RoundedCornerShape(14.dp),
      )
      .padding(14.dp),
    verticalArrangement = Arrangement.spacedBy(10.dp),
  ) {
    Row(
      modifier = Modifier.fillMaxWidth(),
      verticalAlignment = Alignment.CenterVertically,
      horizontalArrangement = Arrangement.SpaceBetween,
    ) {
      Row(
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(8.dp),
        modifier = Modifier.weight(1f),
      ) {
        Box(
          modifier = Modifier
            .size(8.dp)
            .clip(CircleShape)
            .background(
              when {
                !enabled -> CwSubtle.copy(alpha = 0.4f)
                probing -> CwAccent
                hasAnyPort -> CwBlue
                else -> CwSubtle
              },
            ),
        )
        Column {
          Text(
            text = "Tailscale 원격 접속",
            color = CwFg,
            fontSize = 14.5.sp,
            fontWeight = FontWeight.Bold,
          )
          Text(
            text = if (enabled) "7000 · 7001 원격 접속 및 자동 전환" else "외부에서 콤마 웹에 접속하려면 켜세요",
            color = CwSubtle,
            fontSize = 11.5.sp,
          )
        }
      }
      Switch(
        checked = enabled,
        onCheckedChange = onEnabledChange,
        colors = SwitchDefaults.colors(
          checkedThumbColor = CwCanvas,
          checkedTrackColor = CwBlue,
          uncheckedThumbColor = CwSubtle,
          uncheckedTrackColor = CwRaised,
          uncheckedBorderColor = CwBorderDefault,
        ),
      )
    }

    // One-tap QR pairing directly against the comma on-device screen
    Button(
      onClick = onScanQr,
      enabled = !pairingBusy,
      shape = RoundedCornerShape(10.dp),
      colors = ButtonDefaults.buttonColors(
        containerColor = CwBlueSoft,
        contentColor = CwBlue,
        disabledContainerColor = CwRaised,
        disabledContentColor = CwSubtle,
      ),
      border = BorderStroke(1.dp, CwBlue.copy(alpha = 0.45f)),
      contentPadding = PaddingValues(horizontal = 14.dp, vertical = 10.dp),
      modifier = Modifier.fillMaxWidth().height(42.dp),
    ) {
      if (pairingBusy) {
        CircularProgressIndicator(
          modifier = Modifier.size(15.dp),
          strokeWidth = 2.dp,
          color = CwBlue,
        )
        Spacer(Modifier.width(8.dp))
        Text("기기 인증 교환 중…", fontSize = 13.sp, fontWeight = FontWeight.SemiBold)
      } else {
        Text("콤마 화면 QR 스캔으로 자동 연결", fontSize = 13.sp, fontWeight = FontWeight.Bold)
      }
    }

    // Compact backup 8-char code entry when camera focus/glare prevents scanning
    Row(
      modifier = Modifier.fillMaxWidth(),
      verticalAlignment = Alignment.CenterVertically,
      horizontalArrangement = Arrangement.spacedBy(8.dp),
    ) {
      Box(
        modifier = Modifier
          .weight(1f)
          .height(38.dp)
          .clip(RoundedCornerShape(10.dp))
          .background(CwInset)
          .border(1.dp, CwBorderSubtle, RoundedCornerShape(10.dp))
          .padding(horizontal = 12.dp),
        contentAlignment = Alignment.CenterStart,
      ) {
        if (manualCode.isEmpty()) {
          Text(
            text = "QR 인식이 안 될 때: 8자리 코드 (예: AB12-CD34)",
            color = CwSubtle,
            fontSize = 11.5.sp,
          )
        }
        BasicTextField(
          value = manualCode,
          onValueChange = { manualCode = it.uppercase().take(12) },
          singleLine = true,
          textStyle = TextStyle(
            color = CwFg,
            fontSize = 13.sp,
            fontFamily = FontFamily.Monospace,
            fontWeight = FontWeight.SemiBold,
          ),
          cursorBrush = SolidColor(CwBlue),
          keyboardOptions = KeyboardOptions(
            keyboardType = KeyboardType.Ascii,
            imeAction = ImeAction.Done,
          ),
          keyboardActions = KeyboardActions(
            onDone = {
              if (!pairingBusy && manualCode.isNotBlank()) onSubmitPairingCode(manualCode)
            },
          ),
          modifier = Modifier.fillMaxWidth(),
        )
      }
      OutlinedButton(
        onClick = { onSubmitPairingCode(manualCode) },
        enabled = !pairingBusy && manualCode.isNotBlank(),
        shape = RoundedCornerShape(10.dp),
        border = BorderStroke(1.dp, CwBlue.copy(alpha = 0.45f)),
        colors = ButtonDefaults.outlinedButtonColors(
          containerColor = CwRaised,
          contentColor = CwBlue,
          disabledContentColor = CwSubtle,
        ),
        contentPadding = PaddingValues(horizontal = 12.dp, vertical = 0.dp),
        modifier = Modifier.height(38.dp),
      ) {
        Text("코드 연결", fontSize = 12.sp, fontWeight = FontWeight.Bold)
      }
    }

    if (pairingMessage != null) {
      Text(
        text = pairingMessage,
        color = if (pairingIsError) CwAccentFg else CwGreen,
        fontSize = 12.sp,
        lineHeight = 16.sp,
      )
    }

    if (enabled) {
      // Host / IP input
      Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Text(
          text = "Tailscale IP 또는 도메인",
          color = CwMuted,
          fontSize = 11.5.sp,
          fontWeight = FontWeight.Medium,
        )
        Row(
          modifier = Modifier.fillMaxWidth(),
          verticalAlignment = Alignment.CenterVertically,
          horizontalArrangement = Arrangement.spacedBy(8.dp),
        ) {
          Box(
            modifier = Modifier
              .weight(1f)
              .height(40.dp)
              .clip(RoundedCornerShape(10.dp))
              .background(CwInset)
              .border(1.dp, CwBorderDefault, RoundedCornerShape(10.dp))
              .padding(horizontal = 12.dp),
            contentAlignment = Alignment.CenterStart,
          ) {
            if (host.isEmpty()) {
              Text(
                text = "예: 100.69.123.38",
                color = CwSubtle,
                fontSize = 13.sp,
                fontFamily = FontFamily.Monospace,
              )
            }
            BasicTextField(
              value = host,
              onValueChange = onHostChange,
              singleLine = true,
              textStyle = TextStyle(
                color = CwFg,
                fontSize = 13.5.sp,
                fontFamily = FontFamily.Monospace,
              ),
              cursorBrush = SolidColor(CwBlue),
              keyboardOptions = KeyboardOptions(
                keyboardType = KeyboardType.Uri,
                imeAction = ImeAction.Search,
              ),
              keyboardActions = KeyboardActions(onSearch = { onProbe() }),
              modifier = Modifier.fillMaxWidth(),
            )
          }

          Button(
            onClick = onProbe,
            enabled = !probing && host.isNotBlank(),
            shape = RoundedCornerShape(10.dp),
            colors = ButtonDefaults.buttonColors(
              containerColor = CwBlue,
              contentColor = CwCanvas,
              disabledContainerColor = CwRaised,
              disabledContentColor = CwSubtle,
            ),
            contentPadding = PaddingValues(horizontal = 12.dp, vertical = 0.dp),
            modifier = Modifier.height(40.dp),
          ) {
            if (probing) {
              CircularProgressIndicator(
                modifier = Modifier.size(15.dp),
                strokeWidth = 2.dp,
                color = CwCanvas,
              )
            } else {
              Text("확인", fontSize = 13.sp, fontWeight = FontWeight.Bold)
            }
          }
        }
      }

      // Optional Bearer API key for :7001
      Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Row(
          modifier = Modifier.fillMaxWidth(),
          horizontalArrangement = Arrangement.SpaceBetween,
          verticalAlignment = Alignment.CenterVertically,
        ) {
          Text(
            text = "7001 API 키 (선택)",
            color = CwMuted,
            fontSize = 11.5.sp,
            fontWeight = FontWeight.Medium,
          )
          Text(
            text = if (showApiKey) "숨기기" else "보기",
            color = CwBlue,
            fontSize = 11.sp,
            modifier = Modifier.clickable { showApiKey = !showApiKey },
          )
        }
        Box(
          modifier = Modifier
            .fillMaxWidth()
            .height(40.dp)
            .clip(RoundedCornerShape(10.dp))
            .background(CwInset)
            .border(1.dp, CwBorderSubtle, RoundedCornerShape(10.dp))
            .padding(horizontal = 12.dp),
          contentAlignment = Alignment.CenterStart,
        ) {
          if (apiKey.isEmpty()) {
            Text(
              text = "입력 시 grt_config 인증 자동 적용",
              color = CwSubtle,
              fontSize = 12.5.sp,
            )
          }
          BasicTextField(
            value = apiKey,
            onValueChange = onApiKeyChange,
            singleLine = true,
            visualTransformation = if (showApiKey) VisualTransformation.None else PasswordVisualTransformation(),
            textStyle = TextStyle(
              color = CwFg,
              fontSize = 13.sp,
              fontFamily = FontFamily.Monospace,
            ),
            cursorBrush = SolidColor(CwBlue),
            keyboardOptions = KeyboardOptions(
              keyboardType = KeyboardType.Password,
              imeAction = ImeAction.Done,
            ),
            modifier = Modifier.fillMaxWidth(),
          )
        }
      }

      // Auto-switch LAN <-> Tailscale toggle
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
        Column(modifier = Modifier.weight(1f).padding(end = 8.dp)) {
          Text(
            text = "내부망 ↔ Tailscale 자동 전환",
            color = CwFg,
            fontSize = 12.5.sp,
            fontWeight = FontWeight.SemiBold,
          )
          Text(
            text = "내부망 감지 시 복귀 · 끊김 시 Tailscale 전환",
            color = CwSubtle,
            fontSize = 11.sp,
          )
        }
        Switch(
          checked = autoSwitchEnabled,
          onCheckedChange = onAutoSwitchChange,
          colors = SwitchDefaults.colors(
            checkedThumbColor = CwCanvas,
            checkedTrackColor = CwGreen,
            uncheckedThumbColor = CwSubtle,
            uncheckedTrackColor = CwRaised,
            uncheckedBorderColor = CwBorderDefault,
          ),
        )
      }

      if (isFunnel) {
        Text(
          text = "Funnel 도메인(.ts.net)은 Tailscale 앱 없이도 :7000(:8443 HTTPS) · :7001(:443 HTTPS) 모두 API 키 인증으로 접속됩니다.",
          color = CwSubtle,
          fontSize = 11.sp,
          lineHeight = 15.sp,
        )
      }

      // Status badges
      if (status != null && status.host.isNotEmpty()) {
        Row(
          horizontalArrangement = Arrangement.spacedBy(6.dp),
          verticalAlignment = Alignment.CenterVertically,
        ) {
          PortBadge(port = 7000, detected = status.hasPort7000, activeColor = CwBlue, softColor = CwBlueSoft)
          val label7001 = when {
            !status.hasPort7001 -> "7001 없음"
            status.authValid -> "7001 인증됨"
            status.authRequired -> "7001 키 필요"
            else -> "7001 감지"
          }
          CustomStatusBadge(
            label = label7001,
            active = status.hasPort7001,
            activeColor = if (status.authRequired && !status.authValid) CwAccentFg else CwBlue,
            softColor = if (status.authRequired && !status.authValid) CwAccentSoft else CwBlueSoft,
          )
          if (status.rttMs > 0L) {
            Text(
              text = "${status.rttMs}ms",
              color = CwSubtle,
              fontSize = 11.sp,
              fontFamily = FontFamily.Monospace,
            )
          }
        }
      }

      if (error != null) {
        Text(
          text = error,
          color = CwAccentFg,
          fontSize = 12.sp,
          lineHeight = 16.sp,
        )
      }

      if (cleanHost.isNotEmpty()) {
        Row(
          modifier = Modifier.fillMaxWidth(),
          horizontalArrangement = Arrangement.spacedBy(10.dp),
        ) {
          PortLaunchButton(
            modifier = Modifier.weight(1f),
            port = 7000,
            title = "Carrot Web (TS)",
            detected = status?.hasPort7000 == true,
            checking = probing,
            primary = false,
            accentColor = CwBlue,
            onClick = { onOpenPort(NetworkScanner.PORT_CARROT_WEB) },
          )
          PortLaunchButton(
            modifier = Modifier.weight(1f),
            port = 7001,
            title = "grt_config (TS)",
            detected = status?.hasPort7001 == true,
            checking = probing,
            primary = status?.hasPort7001 == true,
            accentColor = CwBlue,
            onClick = { onOpenPort(NetworkScanner.PORT_GRT_CONFIG) },
          )
        }
        ControllerLaunchStrip(
          accentColor = CwBlue,
          subtitle = "원격/Tailscale · UDP 7720 (Funnel은 HTTP 폴백)",
          onClick = onOpenController,
        )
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
  onOpenController: () -> Unit,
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

    ControllerLaunchStrip(
      accentColor = CwGreen,
      subtitle = "UDP 7720 · 터치 조향/페달 및 폰 연결 게임패드",
      onClick = onOpenController,
    )
  }
}

@Composable
private fun ControllerLaunchStrip(
  accentColor: androidx.compose.ui.graphics.Color,
  subtitle: String,
  onClick: () -> Unit,
) {
  Row(
    modifier = Modifier
      .fillMaxWidth()
      .clip(RoundedCornerShape(11.dp))
      .background(CwInset)
      .border(1.dp, accentColor.copy(alpha = 0.4f), RoundedCornerShape(11.dp))
      .clickable(onClick = onClick)
      .padding(horizontal = 12.dp, vertical = 10.dp),
    verticalAlignment = Alignment.CenterVertically,
    horizontalArrangement = Arrangement.SpaceBetween,
  ) {
    Column(verticalArrangement = Arrangement.spacedBy(1.dp), modifier = Modifier.weight(1f)) {
      Text(
        text = "로컬 컨트롤러 열기",
        color = accentColor,
        fontSize = 13.sp,
        fontWeight = FontWeight.Bold,
      )
      Text(
        text = subtitle,
        color = CwSubtle,
        fontSize = 10.5.sp,
        fontFamily = FontFamily.Monospace,
      )
    }
    Surface(
      shape = RoundedCornerShape(8.dp),
      color = CwRaised,
      border = BorderStroke(1.dp, accentColor.copy(alpha = 0.5f)),
    ) {
      Text(
        text = "조이스틱",
        color = accentColor,
        fontSize = 11.5.sp,
        fontWeight = FontWeight.Bold,
        modifier = Modifier.padding(horizontal = 9.dp, vertical = 4.dp),
      )
    }
  }
}

@Composable
private fun PortBadge(
  port: Int,
  detected: Boolean,
  activeColor: androidx.compose.ui.graphics.Color = CwGreen,
  softColor: androidx.compose.ui.graphics.Color = CwGreenSoft,
) {
  CustomStatusBadge(
    label = if (detected) "$port 감지" else "$port 없음",
    active = detected,
    activeColor = activeColor,
    softColor = softColor,
  )
}

@Composable
private fun CustomStatusBadge(
  label: String,
  active: Boolean,
  activeColor: androidx.compose.ui.graphics.Color,
  softColor: androidx.compose.ui.graphics.Color,
) {
  Surface(
    shape = RoundedCornerShape(999.dp),
    color = if (active) softColor else CwRaised,
    border = BorderStroke(1.dp, if (active) activeColor.copy(alpha = 0.45f) else CwBorderSubtle),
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
          .background(if (active) activeColor else CwSubtle.copy(alpha = 0.4f)),
      )
      Text(
        text = label,
        color = if (active) activeColor else CwSubtle,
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
  accentColor: androidx.compose.ui.graphics.Color = CwAccent,
  onClick: () -> Unit,
) {
  val bg = when {
    primary && detected -> accentColor
    detected -> CwRaised
    else -> CwInset
  }
  val border = when {
    primary && detected -> accentColor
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
