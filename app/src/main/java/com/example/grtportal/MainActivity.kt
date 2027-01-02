package com.example.grtportal

import android.content.Context
import android.graphics.Color
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.os.Bundle
import android.view.KeyEvent
import android.view.MotionEvent
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.material3.Surface
import androidx.compose.runtime.DisposableEffect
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
import com.example.grtportal.data.AutoSwitchState
import com.example.grtportal.data.ConnectionMode
import com.example.grtportal.data.ControllerClient
import com.example.grtportal.data.DiscoveredDevice
import com.example.grtportal.data.NetworkScanner
import com.example.grtportal.data.PairingClient
import com.example.grtportal.data.PairingResult
import com.example.grtportal.data.PhoneGamepadMapper
import com.example.grtportal.data.PortalPreferences
import com.example.grtportal.data.ScanProgress
import com.example.grtportal.data.SwitchAction
import com.example.grtportal.data.TailscaleStatus
import com.example.grtportal.theme.CwCanvas
import com.example.grtportal.theme.GRTPortalTheme
import com.example.grtportal.ui.ControllerScreen
import com.example.grtportal.ui.ScannerScreen
import com.example.grtportal.ui.WebViewerScreen
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanOptions
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.firstOrNull
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull

class MainActivity : ComponentActivity() {
  @Volatile private var controllerActive = false
  @Volatile private var activeControllerClient: ControllerClient? = null
  private lateinit var gamepadMapper: PhoneGamepadMapper

  override fun dispatchGenericMotionEvent(ev: MotionEvent): Boolean {
    if (controllerActive && ::gamepadMapper.isInitialized && gamepadMapper.onGenericMotionEvent(ev)) {
      return true
    }
    return super.dispatchGenericMotionEvent(ev)
  }

  override fun dispatchKeyEvent(event: KeyEvent): Boolean {
    if (controllerActive && ::gamepadMapper.isInitialized && gamepadMapper.onKeyEvent(event)) {
      activeControllerClient?.notifyPadEdge()
      return true
    }
    return super.dispatchKeyEvent(event)
  }

  override fun onCreate(savedInstanceState: Bundle?) {
    super.onCreate(savedInstanceState)
    gamepadMapper = PhoneGamepadMapper(applicationContext)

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

        var tailscaleEnabled by remember { mutableStateOf(prefs.isTailscaleEnabled()) }
        var tailscaleHostInput by remember { mutableStateOf(prefs.getTailscaleHost()) }
        var tailscaleApiKey by remember { mutableStateOf(prefs.getTailscaleApiKey()) }
        var autoSwitchEnabled by remember { mutableStateOf(prefs.isAutoSwitchEnabled()) }
        var tailscaleStatus by remember { mutableStateOf<TailscaleStatus?>(null) }
        var tailscaleProbing by remember { mutableStateOf(false) }
        var tailscaleError by remember { mutableStateOf<String?>(null) }
        var tsProbeJob by remember { mutableStateOf<Job?>(null) }
        var pairingBusy by remember { mutableStateOf(false) }
        var pairingMessage by remember { mutableStateOf<String?>(null) }
        var pairingIsError by remember { mutableStateOf(false) }

        var inViewer by rememberSaveable { mutableStateOf(false) }
        var inController by rememberSaveable { mutableStateOf(false) }
        var controllerReturnToViewer by rememberSaveable { mutableStateOf(false) }
        var controllerModeName by rememberSaveable { mutableStateOf(ConnectionMode.LAN.name) }
        var controllerHost by rememberSaveable { mutableStateOf("") }
        var activeModeName by rememberSaveable { mutableStateOf(prefs.getLastMode().name) }
        val activeMode = if (activeModeName == ConnectionMode.TAILSCALE.name) ConnectionMode.TAILSCALE else ConnectionMode.LAN
        var activeLanIp by rememberSaveable { mutableStateOf<String?>(savedIps.firstOrNull()) }
        var activePort by rememberSaveable { mutableIntStateOf(prefs.getLastPort()) }
        var activeUrl by rememberSaveable { mutableStateOf("") }
        var currentWebUrl by remember { mutableStateOf("") }
        var switchNotice by remember { mutableStateOf<String?>(null) }

        var wifiConnected by remember { mutableStateOf(isWifiCurrentlyConnected(context)) }
        val wifiEvents = remember { MutableSharedFlow<Boolean>(extraBufferCapacity = 8) }

        DisposableEffect(context) {
          val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
          val activeWifiHandles = mutableSetOf<Long>()
          val request = NetworkRequest.Builder()
            .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
            .build()
          val callback = object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) {
              synchronized(activeWifiHandles) {
                activeWifiHandles.add(network.networkHandle)
              }
              wifiConnected = true
              wifiEvents.tryEmit(true)
            }

            override fun onLost(network: Network) {
              val stillWifi = synchronized(activeWifiHandles) {
                activeWifiHandles.remove(network.networkHandle)
                activeWifiHandles.isNotEmpty()
              } || isWifiCurrentlyConnected(context)
              wifiConnected = stillWifi
              wifiEvents.tryEmit(stillWifi)
            }
          }
          runCatching { cm.registerNetworkCallback(request, callback) }
          onDispose {
            runCatching { cm.unregisterNetworkCallback(callback) }
          }
        }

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

        fun probeTailscale(rawHost: String = tailscaleHostInput) {
          val normalized = NetworkScanner.normalizeTailscaleHost(rawHost)
          if (normalized.isEmpty()) {
            tailscaleError = "올바른 Tailscale IP 또는 도메인을 입력해 주세요 (예: 100.69.123.38)"
            tailscaleStatus = null
            return
          }
          prefs.setTailscaleHost(normalized)
          tailscaleHostInput = normalized
          tailscaleError = null
          tsProbeJob?.cancel()
          tailscaleProbing = true
          tsProbeJob = scope.launch {
            val status = NetworkScanner.probeTailscale(normalized, tailscaleApiKey)
            tailscaleStatus = status
            tailscaleProbing = false
            if (!status.hasAnyPort) {
              tailscaleError = "$normalized 에서 7000 / 7001 응답이 없습니다. 휴대폰 Tailscale 연결을 확인해 주세요."
            } else if (status.authRequired && !status.authValid && tailscaleApiKey.isNotBlank()) {
              tailscaleError = "7001 API 키가 일치하지 않습니다 (401)."
            }
          }
        }

        fun openLan(ip: String, port: Int, preserveFromUrl: String? = null) {
          prefs.rememberIp(ip)
          prefs.setLastPort(port)
          prefs.setLastMode(ConnectionMode.LAN)
          savedIps = prefs.getSavedIps()
          activeLanIp = ip
          activePort = port
          activeModeName = ConnectionMode.LAN.name
          activeUrl = if (preserveFromUrl != null) {
            NetworkScanner.preservePathOnSwitch(preserveFromUrl, ConnectionMode.LAN, ip, port)
          } else {
            NetworkScanner.urlForEndpoint(ConnectionMode.LAN, ip, port)
          }
          currentWebUrl = activeUrl
          inViewer = true
        }

        fun openTailscale(port: Int, preserveFromUrl: String? = null) {
          val normalized = NetworkScanner.normalizeTailscaleHost(tailscaleHostInput)
          if (normalized.isEmpty()) {
            tailscaleError = "올바른 Tailscale IP 또는 도메인을 입력해 주세요."
            return
          }
          prefs.setTailscaleHost(normalized)
          prefs.setLastPort(port)
          prefs.setLastMode(ConnectionMode.TAILSCALE)
          tailscaleHostInput = normalized
          tailscaleError = null
          activePort = port
          activeModeName = ConnectionMode.TAILSCALE.name
          activeUrl = if (preserveFromUrl != null) {
            NetworkScanner.preservePathOnSwitch(preserveFromUrl, ConnectionMode.TAILSCALE, normalized, port)
          } else {
            NetworkScanner.urlForEndpoint(ConnectionMode.TAILSCALE, normalized, port)
          }
          currentWebUrl = activeUrl
          inViewer = true
        }

        fun switchMode(nextMode: ConnectionMode, fromUrl: String?, notice: String? = null) {
          if (nextMode == ConnectionMode.LAN) {
            val ip = activeLanIp ?: savedIps.firstOrNull() ?: return
            openLan(ip, activePort, preserveFromUrl = fromUrl)
            switchNotice = notice ?: "내부망($ip)으로 전환했습니다"
          } else {
            val tsHost = NetworkScanner.normalizeTailscaleHost(tailscaleHostInput)
            if (tsHost.isEmpty()) return
            openTailscale(activePort, preserveFromUrl = fromUrl)
            switchNotice = notice ?: "Tailscale($tsHost)로 전환했습니다"
          }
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
          if (activeLanIp == ip) activeLanIp = savedIps.firstOrNull()
          scanState = scanState.copy(
            devices = scanState.devices.filterNot { it.ip == ip && !it.hasAnyPort },
            probedIps = scanState.probedIps - ip,
          )
        }

        fun performPairingExchange(parsed: com.example.grtportal.data.PairingPayload) {
          pairingBusy = true
          pairingIsError = false
          pairingMessage = "1회용 코드 검증 및 인증 연결 중…"
          scope.launch {
            when (val ex = PairingClient.exchangePairingCode(parsed, wifiConnected = wifiConnected)) {
              is PairingResult.Success -> {
                val chosenTs = ex.tsDns.ifBlank { ex.tsIp }
                if (ex.lanIp.isNotBlank()) {
                  prefs.rememberIp(ex.lanIp)
                  savedIps = prefs.getSavedIps()
                  activeLanIp = ex.lanIp
                }
                if (chosenTs.isNotBlank()) {
                  prefs.setTailscaleHost(chosenTs)
                  tailscaleHostInput = chosenTs
                  prefs.setTailscaleEnabled(true)
                  tailscaleEnabled = true
                }
                prefs.setTailscaleApiKey(ex.apiKey)
                tailscaleApiKey = ex.apiKey
                prefs.setAutoSwitchEnabled(true)
                autoSwitchEnabled = true
                tailscaleError = null
                pairingBusy = false
                pairingIsError = false
                pairingMessage = "인증 완료! 자동 연결합니다."
                if (chosenTs.isNotBlank()) {
                  probeTailscale(chosenTs)
                }
                if (ex.usedMode == ConnectionMode.LAN && ex.lanIp.isNotBlank()) {
                  openLan(ex.lanIp, NetworkScanner.PORT_GRT_CONFIG)
                  switchNotice = "인증 완료 · 내부망(${ex.lanIp}) 연결됨"
                } else if (chosenTs.isNotBlank()) {
                  openTailscale(NetworkScanner.PORT_GRT_CONFIG)
                  switchNotice = "인증 완료 · Tailscale($chosenTs) 연결됨"
                }
              }
              is PairingResult.Error -> {
                pairingBusy = false
                pairingIsError = true
                pairingMessage = ex.message
              }
            }
          }
        }

        val qrLauncher = rememberLauncherForActivityResult(ScanContract()) { result ->
          val contents = result.contents ?: return@rememberLauncherForActivityResult
          val parsed = PairingClient.parsePairingPayload(contents)
          if (parsed == null) {
            pairingIsError = true
            pairingMessage = "GRT Portal 페어링 QR 코드가 아닙니다. 콤마 설정 → GRT Portal의 QR을 스캔해 주세요."
            return@rememberLauncherForActivityResult
          }
          performPairingExchange(parsed)
        }

        fun submitManualPairingCode(rawCode: String) {
          val lanCandidates = (scanState.devices.filter { it.hasPort7001 }.map { it.ip } + savedIps).distinct()
          val parsed = PairingClient.buildManualCodePayload(
            rawCode = rawCode,
            lanCandidates = lanCandidates,
            tailscaleHost = tailscaleHostInput,
          )
          if (parsed == null) {
            pairingIsError = true
            pairingMessage = if (PairingClient.normalizeManualCode(rawCode).isEmpty()) {
              "8자리 영문/숫자 코드를 입력해 주세요 (예: AB12-CD34)"
            } else {
              "연결할 기기 IP 또는 Tailscale 주소를 먼저 확인해 주세요."
            }
            return
          }
          performPairingExchange(parsed)
        }

        fun launchQrScan() {
          pairingMessage = null
          pairingIsError = false
          val options = ScanOptions().apply {
            setDesiredBarcodeFormats(ScanOptions.QR_CODE)
            setPrompt("콤마 본체 화면의 GRT Portal QR을 스캔하세요")
            setBeepEnabled(false)
            setOrientationLocked(false)
          }
          qrLauncher.launch(options)
        }

        LaunchedEffect(Unit) {
          startScan()
          if (tailscaleEnabled && NetworkScanner.isValidTailscaleHost(tailscaleHostInput)) {
            probeTailscale(tailscaleHostInput)
          }
        }

        LaunchedEffect(switchNotice) {
          if (switchNotice != null) {
            delay(4500L)
            switchNotice = null
          }
        }

        // Automatic LAN <-> Tailscale failover monitor while viewing a web page
        val normalizedTsHost = NetworkScanner.normalizeTailscaleHost(tailscaleHostInput)
        val lanCandidate = activeLanIp ?: savedIps.firstOrNull()
        LaunchedEffect(
          inViewer,
          activeModeName,
          lanCandidate,
          tailscaleEnabled,
          normalizedTsHost,
          tailscaleApiKey,
          autoSwitchEnabled,
          activePort,
        ) {
          if (!inViewer || !autoSwitchEnabled || !tailscaleEnabled || normalizedTsHost.isEmpty()) {
            return@LaunchedEffect
          }
          var switchState = AutoSwitchState()
          while (true) {
            val wifiEvent = withTimeoutOrNull(4500L) { wifiEvents.firstOrNull() }
            val immediate = wifiEvent != null
            val currentWifi = wifiEvent ?: wifiConnected

            val lanConfigured = !lanCandidate.isNullOrBlank() && NetworkScanner.isValidIpv4(lanCandidate)
            val tryLan = lanConfigured && (currentWifi || NetworkScanner.isHostOnLocalInterfaceSubnet(lanCandidate))

            val lanReachable = if (tryLan) {
              NetworkScanner.quickReachable(
                mode = ConnectionMode.LAN,
                host = lanCandidate,
                port = activePort,
                timeoutMs = 1000,
              )
            } else {
              false
            }

            val needTsCheck = activeMode == ConnectionMode.LAN && !lanReachable
            val tsReachable = if (needTsCheck) {
              NetworkScanner.quickReachable(
                mode = ConnectionMode.TAILSCALE,
                host = normalizedTsHost,
                port = activePort,
                apiKey = tailscaleApiKey,
                timeoutMs = 2000,
              )
            } else {
              false
            }

            val (action, nextState) = NetworkScanner.evaluateAutoSwitch(
              currentMode = activeMode,
              autoSwitchEnabled = autoSwitchEnabled,
              lanConfigured = lanConfigured,
              tailscaleConfigured = true,
              wifiConnected = currentWifi,
              lanReachable = lanReachable,
              tailscaleReachable = tsReachable,
              state = switchState,
              threshold = 2,
              immediateOnWifiEvent = immediate,
            )
            switchState = nextState

            when (action) {
              SwitchAction.SWITCH_TO_LAN -> {
                switchMode(
                  nextMode = ConnectionMode.LAN,
                  fromUrl = currentWebUrl.ifBlank { activeUrl },
                  notice = "내부망 감지 → $lanCandidate 자동 전환",
                )
                return@LaunchedEffect
              }
              SwitchAction.SWITCH_TO_TAILSCALE -> {
                switchMode(
                  nextMode = ConnectionMode.TAILSCALE,
                  fromUrl = currentWebUrl.ifBlank { activeUrl },
                  notice = "내부망 끊김 → Tailscale($normalizedTsHost) 자동 전환",
                )
                return@LaunchedEffect
              }
              SwitchAction.NONE -> Unit
            }
          }
        }

        fun openController(targetMode: ConnectionMode, targetHost: String, fromViewer: Boolean) {
          val clean = if (targetMode == ConnectionMode.TAILSCALE) {
            NetworkScanner.normalizeTailscaleHost(targetHost)
          } else {
            targetHost.trim()
          }
          if (clean.isEmpty()) return
          if (targetMode == ConnectionMode.LAN) {
            prefs.rememberIp(clean)
            savedIps = prefs.getSavedIps()
            activeLanIp = clean
          }
          controllerModeName = targetMode.name
          controllerHost = clean
          controllerReturnToViewer = fromViewer
          inController = true
        }

        Surface(modifier = Modifier.fillMaxSize(), color = CwCanvas) {
          controllerActive = inController
          if (inController) {
            val ctrlMode = if (controllerModeName == ConnectionMode.TAILSCALE.name) ConnectionMode.TAILSCALE else ConnectionMode.LAN
            val client = remember(ctrlMode, controllerHost, tailscaleApiKey) {
              ControllerClient(
                mode = ctrlMode,
                host = controllerHost,
                apiKey = tailscaleApiKey,
                gamepadMapper = gamepadMapper,
              )
            }
            DisposableEffect(client) {
              activeControllerClient = client
              onDispose {
                if (activeControllerClient === client) activeControllerClient = null
                client.dispose()
              }
            }
            ControllerScreen(
              mode = ctrlMode,
              host = controllerHost,
              client = client,
              onBack = {
                inController = false
                inViewer = controllerReturnToViewer
              },
            )
          } else if (inViewer) {
            val lanInfo: DiscoveredDevice? = lanCandidate?.let { ip -> scanState.devices.firstOrNull { it.ip == ip } }
            val has7000 = if (activeMode == ConnectionMode.TAILSCALE) tailscaleStatus?.hasPort7000 ?: true else lanInfo?.hasPort7000 ?: true
            val has7001 = if (activeMode == ConnectionMode.TAILSCALE) tailscaleStatus?.hasPort7001 ?: true else lanInfo?.hasPort7001 ?: true
            val displayHost = if (activeMode == ConnectionMode.TAILSCALE) normalizedTsHost else (lanCandidate ?: "")
            val canSwitchOther = if (activeMode == ConnectionMode.LAN) {
              tailscaleEnabled && normalizedTsHost.isNotEmpty()
            } else {
              !lanCandidate.isNullOrBlank()
            }
            val effectiveUrl = activeUrl.ifBlank {
              NetworkScanner.urlForEndpoint(activeMode, displayHost, activePort)
            }

            WebViewerScreen(
              mode = activeMode,
              displayHost = displayHost,
              targetUrl = effectiveUrl,
              lanIp = lanCandidate,
              tailscaleHost = normalizedTsHost,
              tailscaleApiKey = tailscaleApiKey,
              canSwitchToOtherMode = canSwitchOther,
              port = activePort,
              hasPort7000 = has7000,
              hasPort7001 = has7001,
              autoSwitchEnabled = autoSwitchEnabled && tailscaleEnabled,
              switchNotice = switchNotice,
              onUrlChanged = { url -> currentWebUrl = url },
              onSelectPort = { nextPort ->
                if (activeMode == ConnectionMode.TAILSCALE) {
                  openTailscale(nextPort)
                } else {
                  val ip = lanCandidate ?: return@WebViewerScreen
                  openLan(ip, nextPort)
                }
              },
              onSwitchMode = { target, fromUrl -> switchMode(target, fromUrl) },
              onDismissNotice = { switchNotice = null },
              onOpenController = {
                openController(activeMode, displayHost, fromViewer = true)
              },
              onBackToScanner = {
                inViewer = false
                switchNotice = null
              },
            )
          } else {
            ScannerScreen(
              scanState = scanState,
              savedIps = savedIps,
              manualProbing = manualProbing,
              manualError = manualError,
              tailscaleEnabled = tailscaleEnabled,
              tailscaleHost = tailscaleHostInput,
              tailscaleApiKey = tailscaleApiKey,
              autoSwitchEnabled = autoSwitchEnabled,
              tailscaleStatus = tailscaleStatus,
              tailscaleProbing = tailscaleProbing,
              tailscaleError = tailscaleError,
              pairingBusy = pairingBusy,
              pairingMessage = pairingMessage,
              pairingIsError = pairingIsError,
              onRescan = {
                if (scanState.scanning) {
                  scanJob?.cancel()
                  scanState = scanState.copy(scanning = false)
                } else {
                  startScan()
                  if (tailscaleEnabled && NetworkScanner.isValidTailscaleHost(tailscaleHostInput)) {
                    probeTailscale(tailscaleHostInput)
                  }
                }
              },
              onOpenDevice = { targetIp, targetPort -> openLan(targetIp, targetPort) },
              onOpenController = { targetMode, targetHost -> openController(targetMode, targetHost, fromViewer = false) },
              onProbeManualIp = { probeManualIp(it) },
              onRemoveSavedIp = { removeSavedIp(it) },
              onTailscaleEnabledChange = { enabled ->
                tailscaleEnabled = enabled
                prefs.setTailscaleEnabled(enabled)
                if (enabled && NetworkScanner.isValidTailscaleHost(tailscaleHostInput)) {
                  probeTailscale(tailscaleHostInput)
                }
              },
              onTailscaleHostChange = { raw ->
                tailscaleHostInput = raw
                tailscaleError = null
                val clean = NetworkScanner.normalizeTailscaleHost(raw)
                if (clean.isNotEmpty() || raw.isBlank()) {
                  prefs.setTailscaleHost(clean)
                }
              },
              onTailscaleApiKeyChange = { key ->
                tailscaleApiKey = key
                prefs.setTailscaleApiKey(key)
              },
              onAutoSwitchEnabledChange = { enabled ->
                autoSwitchEnabled = enabled
                prefs.setAutoSwitchEnabled(enabled)
              },
              onProbeTailscale = { probeTailscale(tailscaleHostInput) },
              onOpenTailscale = { targetPort -> openTailscale(targetPort) },
              onScanQr = { launchQrScan() },
              onSubmitPairingCode = { code -> submitManualPairingCode(code) },
            )
          }
        }
      }
    }
  }

  @Suppress("DEPRECATION")
  private fun isWifiCurrentlyConnected(context: Context): Boolean {
    return runCatching {
      val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
      // Inspect allNetworks so an active Tailscale VPN (tun0) does not mask underlying Wi-Fi.
      cm.allNetworks.any { network ->
        val caps = cm.getNetworkCapabilities(network) ?: return@any false
        caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) && !caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN)
      }
    }.getOrDefault(false)
  }
}
