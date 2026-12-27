package com.example.grtportal

import android.graphics.Color
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.material3.Surface
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import com.example.grtportal.data.DiscoveredDevice
import com.example.grtportal.data.NetworkScanner
import com.example.grtportal.data.PortalPreferences
import com.example.grtportal.data.ScanProgress
import com.example.grtportal.theme.CwCanvas
import com.example.grtportal.theme.GRTPortalTheme
import com.example.grtportal.ui.ScannerScreen
import com.example.grtportal.ui.WebViewerScreen
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch

class MainActivity : ComponentActivity() {
  override fun onCreate(savedInstanceState: Bundle?) {
    super.onCreate(savedInstanceState)

    enableEdgeToEdge(
      statusBarStyle = SystemBarStyle.dark(Color.TRANSPARENT),
      navigationBarStyle = SystemBarStyle.dark(Color.TRANSPARENT),
    )

    setContent {
      GRTPortalTheme {
        val context = LocalContext.current
        val prefs = remember { PortalPreferences(context.applicationContext) }
        val scope = rememberCoroutineScope()

        var scanState by remember { mutableStateOf(ScanProgress()) }
        var scanJob by remember { mutableStateOf<Job?>(null) }
        var manualProbing by remember { mutableStateOf(false) }
        var manualError by remember { mutableStateOf<String?>(null) }
        var savedIps by remember { mutableStateOf(prefs.getSavedIps()) }

        var activeIp by rememberSaveable { mutableStateOf<String?>(null) }
        var activePort by rememberSaveable { mutableIntStateOf(prefs.getLastPort()) }

        fun startScan() {
          scanJob?.cancel()
          manualError = null
          scanJob = scope.launch {
            NetworkScanner.scan(
              savedIps = prefs.getSavedIps(),
              onProgress = { progress -> scanState = progress },
            )
          }
        }

        fun openDevice(ip: String, port: Int) {
          prefs.rememberIp(ip)
          prefs.setLastPort(port)
          savedIps = prefs.getSavedIps()
          activeIp = ip
          activePort = port
        }

        fun probeManualIp(rawIp: String) {
          val ip = rawIp.trim().removePrefix("http://").removePrefix("https://").substringBefore("/").substringBefore(":")
          if (!NetworkScanner.isValidIpv4(ip)) {
            manualError = "올바른 IPv4 주소를 입력해 주세요 (예: 192.168.1.124)"
            return
          }
          manualError = null
          manualProbing = true
          scope.launch {
            val dev = NetworkScanner.probeSingleIp(ip, isManual = true)
            manualProbing = false
            prefs.rememberIp(ip)
            savedIps = prefs.getSavedIps()
            val merged = (listOf(dev) + scanState.devices.filterNot { it.ip == ip })
            scanState = scanState.copy(
              devices = merged,
              probedIps = scanState.probedIps + ip,
            )
            if (!dev.hasAnyPort) {
              manualError = "$ip 에서 7000 / 7001 응답이 없습니다. 포트 선택 버튼을 눌러 직접 시도할 수도 있습니다."
            }
          }
        }

        fun removeSavedIp(ip: String) {
          prefs.removeIp(ip)
          savedIps = prefs.getSavedIps()
          scanState = scanState.copy(
            devices = scanState.devices.filterNot { it.ip == ip && !it.hasAnyPort },
            probedIps = scanState.probedIps - ip,
          )
        }

        LaunchedEffect(Unit) {
          startScan()
        }

        Surface(modifier = Modifier.fillMaxSize(), color = CwCanvas) {
          val ip = activeIp
          if (ip != null) {
            val deviceInfo: DiscoveredDevice? = scanState.devices.firstOrNull { it.ip == ip }
            WebViewerScreen(
              ip = ip,
              port = activePort,
              hasPort7000 = deviceInfo?.hasPort7000 ?: true,
              hasPort7001 = deviceInfo?.hasPort7001 ?: true,
              onSelectPort = { nextPort ->
                prefs.setLastPort(nextPort)
                activePort = nextPort
              },
              onBackToScanner = { activeIp = null },
            )
          } else {
            ScannerScreen(
              scanState = scanState,
              savedIps = savedIps,
              manualProbing = manualProbing,
              manualError = manualError,
              onRescan = {
                if (scanState.scanning) {
                  scanJob?.cancel()
                  scanState = scanState.copy(scanning = false)
                } else {
                  startScan()
                }
              },
              onOpenDevice = { targetIp, targetPort -> openDevice(targetIp, targetPort) },
              onProbeManualIp = { probeManualIp(it) },
              onRemoveSavedIp = { removeSavedIp(it) },
            )
          }
        }
      }
    }
  }
}
