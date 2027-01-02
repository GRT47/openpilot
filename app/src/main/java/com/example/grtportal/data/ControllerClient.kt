package com.example.grtportal.data

import android.os.SystemClock
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import org.json.JSONObject
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.HttpURLConnection
import java.net.InetAddress
import java.net.SocketTimeoutException
import java.net.URL
import java.util.Locale
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.roundToInt

data class TouchInputState(
  val steer: Float = 0f,
  val steerActive: Boolean = false,
  val gas: Float = 0f,
  val gasActive: Boolean = false,
  val brake: Float = 0f,
  val engage: Boolean = false,
  val cancel: Boolean = false,
)

data class MergedControllerCommand(
  val steer: Float,
  val gas: Float,
  val brake: Float,
  val deadman: Boolean,
  val engage: Boolean,
  val cancel: Boolean,
  val rawAxes: Boolean,
  val mode: String,
  val deviceName: String,
)

object ControllerCommandMerger {
  fun merge(touch: TouchInputState, pad: GamepadInputSnapshot, tiltSteer: Float? = null): MergedControllerCommand {
    val brake = max(touch.brake.coerceIn(0f, 1f), pad.brake.coerceIn(0f, 1f))
    val cancel = touch.cancel || pad.cancel
    val engage = touch.engage || pad.engage
    val deadman = true

    // Like a held touch track, tilt uses normalized axes, never the raw gamepad profile.
    val useTilt = tiltSteer != null && !touch.steerActive
    val useGamepad = !cancel && !useTilt && !touch.steerActive && !touch.gasActive && pad.connected && pad.active
    val steer = when {
      touch.steerActive -> touch.steer.coerceIn(-1f, 1f)
      tiltSteer != null -> if (cancel || !tiltSteer.isFinite()) 0f else tiltSteer.coerceIn(-1f, 1f)
      useGamepad -> pad.steer.coerceIn(-1f, 1f)
      else -> 0f
    }
    val rawGas = when {
      touch.gasActive -> touch.gas.coerceIn(0f, 1f)
      useGamepad -> pad.gas.coerceIn(0f, 1f)
      else -> 0f
    }
    val finalGas = if (cancel || brake > 0.04f) 0f else rawGas
    val mode = if (useGamepad) "gamepad" else "touch"
    val devName = if (useGamepad && pad.deviceName.isNotBlank()) {
      "GRT Portal · ${pad.deviceName}".take(58)
    } else if (useTilt) {
      "GRT Portal (기울기)"
    } else {
      "GRT Portal (터치)"
    }

    return MergedControllerCommand(
      steer = steer,
      gas = finalGas,
      brake = brake,
      deadman = deadman,
      engage = engage && !cancel,
      cancel = cancel,
      rawAxes = useGamepad,
      mode = mode,
      deviceName = devName,
    )
  }

  fun encodeJoyJson(sid: String, seq: Long, tsMs: Long, cmd: MergedControllerCommand): String {
    val sb = StringBuilder(192)
    sb.append("{\"t\":\"joy\",\"sid\":\"").append(escapeJson(sid))
    sb.append("\",\"seq\":").append(seq)
    sb.append(",\"ts_ms\":").append(tsMs)
    sb.append(",\"steer\":").append(String.format(Locale.US, "%.4f", cmd.steer))
    sb.append(",\"gas\":").append(String.format(Locale.US, "%.4f", cmd.gas))
    sb.append(",\"brake\":").append(String.format(Locale.US, "%.4f", cmd.brake))
    sb.append(",\"deadman\":").append(cmd.deadman)
    sb.append(",\"engage\":").append(cmd.engage)
    sb.append(",\"cancel\":").append(cmd.cancel)
    sb.append(",\"raw\":").append(cmd.rawAxes)
    sb.append(",\"mode\":\"").append(cmd.mode)
    sb.append("\",\"dev\":\"").append(escapeJson(cmd.deviceName))
    sb.append("\"}")
    return sb.toString()
  }

  fun encodeByeJson(sid: String): String {
    return "{\"t\":\"bye\",\"sid\":\"${escapeJson(sid)}\"}"
  }

  private fun escapeJson(raw: String): String {
    val out = StringBuilder(raw.length)
    for (ch in raw) {
      when (ch) {
        '\\' -> out.append("\\\\")
        '"' -> out.append("\\\"")
        '\n', '\r', '\t' -> out.append(' ')
        else -> out.append(ch)
      }
    }
    return out.toString()
  }
}

data class JoystickTuningConfig(
  val steerMode: String = "angle",
  val deadmanRequired: Boolean = true,
  val steerInvert: Boolean = false,
  val maxSteerAngleDeg: Int = 120,
  val maxSteerRateDegS: Int = 180,
  val maxTorquePct: Int = 75,
  val maxAccelMps2Tenths: Int = 12,
  val maxDecelMps2Tenths: Int = 20,
  val maxSpeedKph: Int = 25,
  val deadzonePct: Int = 6,
  val expoPct: Int = 35,
) {
  companion object {
    fun fromJson(obj: JSONObject?): JoystickTuningConfig {
      if (obj == null) return JoystickTuningConfig()
      return JoystickTuningConfig(
        steerMode = obj.optString("steer_mode", "angle").ifBlank { "angle" },
        deadmanRequired = obj.optBoolean("deadman_required", true),
        steerInvert = obj.optBoolean("steer_invert", false),
        maxSteerAngleDeg = obj.optInt("max_steer_angle_deg", 120),
        maxSteerRateDegS = obj.optInt("max_steer_rate_deg_s", 180),
        maxTorquePct = obj.optInt("max_torque_pct", 75),
        maxAccelMps2Tenths = obj.optInt("max_accel_mps2", 12),
        maxDecelMps2Tenths = obj.optInt("max_decel_mps2", 20),
        maxSpeedKph = obj.optInt("max_speed_kph", 25),
        deadzonePct = obj.optInt("deadzone_pct", 6),
        expoPct = obj.optInt("expo_pct", 35),
      )
    }
  }

  fun toJson(): JSONObject = JSONObject().apply {
    put("layout_mode", "racing")
    put("steer_mode", steerMode)
    put("deadman_required", deadmanRequired)
    put("steer_invert", steerInvert)
    put("max_steer_angle_deg", maxSteerAngleDeg)
    put("max_steer_rate_deg_s", maxSteerRateDegS)
    put("max_torque_pct", maxTorquePct)
    put("max_accel_mps2", maxAccelMps2Tenths)
    put("max_decel_mps2", maxDecelMps2Tenths)
    put("max_speed_kph", maxSpeedKph)
    put("deadzone_pct", deadzonePct)
    put("expo_pct", expoPct)
  }
}

data class ControllerTelemetry(
  val connected: Boolean = false,
  val transport: String = "대기",
  val udpPort: Int = 7720,
  val rttMs: Long = -1L,
  val isOnroad: Boolean = false,
  val joystickMode: Boolean = false,
  val cruiseEnabled: Boolean = false,
  val vEgoKph: Float = 0f,
  val steerAngleDeg: Float = 0f,
  val error: String? = null,
  val notice: String? = null,
  val config: JoystickTuningConfig = JoystickTuningConfig(),
  val activeCmd: MergedControllerCommand = MergedControllerCommand(
    steer = 0f, gas = 0f, brake = 0f,
    deadman = false, engage = false, cancel = false,
    rawAxes = false, mode = "touch", deviceName = "GRT Portal (터치)",
  ),
  val padConnected: Boolean = false,
  val padName: String = "",
)

/**
 * Manages :7001 HTTP control endpoints and 50 Hz UDP 7720 real-time controller streaming
 * (with automatic HTTP fallback if UDP is blocked on remote Funnel/Tailscale).
 */
class ControllerClient(
  private val mode: ConnectionMode,
  private val host: String,
  private val apiKey: String,
  private val gamepadMapper: PhoneGamepadMapper,
) {
  companion object {
    const val DEFAULT_UDP_PORT = 7720
    private const val STREAM_INTERVAL_MS = 20L
    private const val ACK_STALE_MS = 1000L
    private const val HTTP_TIMEOUT_MS = 2500
  }

  private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
  private val wakeTx = Channel<Unit>(Channel.CONFLATED)

  private val _state = MutableStateFlow(ControllerTelemetry())
  val state: StateFlow<ControllerTelemetry> = _state.asStateFlow()
  val tilt = TiltSteering(SystemClock::elapsedRealtimeNanos)
  @Volatile private var lastTiltAckMs = 0L
  @Volatile private var windowFocused = false

  fun setControllerFocus(focused: Boolean) {
    windowFocused = focused
    if (!focused) {
      interruptTilt()
      touchState = TouchInputState()
      gamepadMapper.reset()
      wakeTx.trySend(Unit)
    }
  }

  fun releaseTilt() {
    tilt.release()
    wakeTx.trySend(Unit)
  }

  private fun interruptTilt() {
    lastTiltAckMs = 0L
    tilt.interrupt()
  }

  @Volatile private var touchState = TouchInputState()
  private val _camera = MutableStateFlow<ControllerCamera?>(null)
  internal val camera = _camera.asStateFlow()
  @Volatile private var sessionId: String? = null
    set(value) {
      field = value
      _camera.value = value?.let { sid ->
        ControllerCamera(sid) {
          (URL(baseUrl() + "/api/bt_joystick/camera").openConnection() as HttpURLConnection).also(::applyAuth)
        }
      }
    }
  @Volatile private var udpPort: Int = DEFAULT_UDP_PORT
  @Volatile private var udpSocket: DatagramSocket? = null
  @Volatile private var targetAddress: InetAddress? = null
  @Volatile private var lastAckMonoMs: Long = 0L
  @Volatile private var running = false
  @Volatile private var seqCounter = 0L
  @Volatile private var httpFallbackMode = false

  private var prevEdgeFlags = 0
  private var txJob: Job? = null
  private var rxJob: Job? = null
  private var lastPadTickNs = System.nanoTime()

  private fun baseUrl(): String {
    val clean = host.trim()
    val scheme = if (mode == ConnectionMode.TAILSCALE && NetworkScanner.isFunnelDomain(clean)) "https" else "http"
    val portPart = if (scheme == "https") "" else ":${NetworkScanner.PORT_GRT_CONFIG}"
    return "$scheme://$clean$portPart"
  }

  private fun applyAuth(conn: HttpURLConnection) {
    if (mode == ConnectionMode.TAILSCALE && apiKey.isNotBlank()) {
      conn.setRequestProperty("Authorization", "Bearer ${apiKey.trim()}")
    }
  }

  @Synchronized
  fun start() {
    if (running) return
    running = true
    httpFallbackMode = (mode == ConnectionMode.TAILSCALE && NetworkScanner.isFunnelDomain(host))
    lastPadTickNs = System.nanoTime()
    gamepadMapper.start()

    txJob?.cancel()
    rxJob?.cancel()
    txJob = scope.launch { streamLoop() }
  }

  @Synchronized
  fun stop() {
    releaseTilt()
    lastTiltAckMs = 0L
    if (!running) return
    running = false
    touchState = TouchInputState()
    gamepadMapper.reset()
    val sid = sessionId
    sessionId = null
    val sock = udpSocket
    val addr = targetAddress
    val port = udpPort
    udpSocket = null

    txJob?.cancel()
    rxJob?.cancel()
    txJob = null
    rxJob = null

    if (!sid.isNullOrBlank()) {
      // Fire 3 burst bye packets + HTTP disconnect on a short detached IO job so stop() never blocks UI.
      val byeBytes = ControllerCommandMerger.encodeByeJson(sid).toByteArray(Charsets.UTF_8)
      CoroutineScope(Dispatchers.IO).launch {
        try {
          if (addr != null) {
            val tmpSock = sock ?: DatagramSocket()
            try {
              repeat(3) {
                runCatching { tmpSock.send(DatagramPacket(byeBytes, byeBytes.size, addr, port)) }
                delay(5L)
              }
            } finally {
              if (sock == null) runCatching { tmpSock.close() }
            }
          }
        } finally {
          runCatching { sock?.close() }
        }
        runCatching { postJson("/api/bt_joystick/remote_input", JSONObject().put("t", "bye").put("sid", sid)) }
      }
    } else if (sock != null) {
      CoroutineScope(Dispatchers.IO).launch { sock.close() }
    }
    _state.update { it.copy(connected = false, rttMs = -1L) }
  }

  fun dispose() {
    stop()
    gamepadMapper.stop()
    scope.cancel()
  }

  fun updateTouch(updater: (TouchInputState) -> TouchInputState) {
    val next = if (windowFocused) updater(touchState) else TouchInputState()
    touchState = next
    if (next.cancel) tilt.interrupt()
    val flags = (if (next.cancel) 1 else 0) or
      (if (next.engage) 2 else 0) or
      (if (next.brake > 0.05f) 4 else 0)
    if (flags != prevEdgeFlags) {
      prevEdgeFlags = flags
      wakeTx.trySend(Unit)
    }
  }

  fun notifyPadEdge() {
    wakeTx.trySend(Unit)
  }

  fun clearNotice() {
    _state.update { it.copy(notice = null, error = null) }
  }

  fun sendImmediateZeroAndDisconnect() {
    touchState = TouchInputState()
    gamepadMapper.reset()
    stop()
  }

  fun setJoystickMode(enabled: Boolean) {
    interruptTilt()
    scope.launch {
      val res = postJson("/api/bt_joystick/mode", JSONObject().put("enabled", enabled))
      if (res != null && res.optBoolean("ok", false)) {
        _state.update {
          it.copy(
            joystickMode = res.optBoolean("joystick_mode", enabled),
            isOnroad = res.optBoolean("is_onroad", it.isOnroad),
            notice = res.optString("notice", if (enabled) "조이스틱 시험 모드 켜짐" else "조이스틱 시험 모드 꺼짐"),
            error = null,
          )
        }
      } else {
        val msg = res?.optString("error")?.takeIf { it.isNotBlank() } ?: "전환 요청 실패"
        _state.update { it.copy(error = msg) }
      }
    }
  }

  fun saveConfig(cfg: JoystickTuningConfig) {
    _state.update { it.copy(config = cfg) }
    scope.launch {
      val res = postJson("/api/bt_joystick/config", cfg.toJson())
      if (res != null && res.optBoolean("ok", false)) {
        val saved = JoystickTuningConfig.fromJson(res.optJSONObject("config"))
        _state.update { it.copy(config = saved, notice = "제한 설정 저장됨", error = null) }
      } else {
        val msg = res?.optString("error")?.takeIf { it.isNotBlank() } ?: "설정 저장 실패"
        _state.update { it.copy(error = msg) }
      }
    }
  }

  private suspend fun streamLoop() {
    val tx = currentCoroutineContext()
    var consecutiveHttpFail = 0
    while (tx.isActive && running) {
      if (sessionId.isNullOrBlank()) {
        val ok = openSession()
        if (!ok) {
          delay(1200L)
          continue
        }
      }

      val sid = sessionId ?: continue
      tx.ensureActive()
      val nowNs = System.nanoTime()
      val dtS = ((nowNs - lastPadTickNs).coerceAtLeast(0L) / 1_000_000_000.0).toFloat()
      lastPadTickNs = nowNs
      val padSnap = gamepadMapper.tick(dtS)
      val touch = touchState
      val lastAck = lastTiltAckMs
      val tiltReady = running && windowFocused && lastAck > 0L && SystemClock.elapsedRealtime() - lastAck in 0L..250L &&
        state.value.joystickMode && !padSnap.cancel && !touch.cancel
      val tiltSteer = tilt.read(tiltReady)
      val cmd = if (windowFocused) ControllerCommandMerger.merge(touch, padSnap, tiltSteer)
        else ControllerCommandMerger.merge(TouchInputState(), GamepadInputSnapshot()).copy(deadman = false)
      val seq = ++seqCounter
      val tsMs = System.currentTimeMillis()
      val jsonText = ControllerCommandMerger.encodeJoyJson(sid, seq, tsMs, cmd)

      var sentOk = false
      var sentAt: Long? = null
      var res: JSONObject? = null
      if (!httpFallbackMode) {
        val sock = udpSocket
        val addr = targetAddress
        tx.ensureActive()
        if (sock != null && addr != null) {
          val bytes = jsonText.toByteArray(Charsets.UTF_8)
          runCatching {
            sock.send(DatagramPacket(bytes, bytes.size, addr, udpPort))
            sentOk = true
          }.onFailure { error ->
            synchronized(this) {
              tx.ensureActive()
              if (sessionId == sid) _state.update { it.copy(connected = false, error = "UDP 전송 실패: ${error.message}") }
            }
          }
        }
      } else {
        sentAt = SystemClock.elapsedRealtime()
        res = postJson("/api/bt_joystick/remote_input", JSONObject(jsonText))
      }

      synchronized(this) {
        tx.ensureActive()
        if (!running || sessionId != sid) return@synchronized
        if (res != null && res.optBoolean("ok", false)) {
          consecutiveHttpFail = 0
          sentOk = true
          applyAck(res, System.currentTimeMillis(), "HTTP 폴백", sentAt)
        } else if (res?.optString("code") == "no_session") {
          sessionId = null
        } else if (sentAt != null) {
          consecutiveHttpFail++
          if (consecutiveHttpFail >= 5) {
            _state.update { it.copy(connected = false, error = "HTTP 연결 응답 없음") }
          }
        }

        if (!sentOk) interruptTilt()
        val ackAge = androidMonoMs() - lastAckMonoMs
        val linkAlive = sentOk && (ackAge <= ACK_STALE_MS)
        _state.update {
          it.copy(
            connected = linkAlive,
            activeCmd = cmd,
            padConnected = padSnap.connected,
            padName = padSnap.deviceName,
          )
        }
      }

      withTimeoutOrNull(if (httpFallbackMode) 40L else STREAM_INTERVAL_MS) {
        wakeTx.receive()
      }
    }
  }

  private suspend fun openSession(): Boolean {
    val tx = currentCoroutineContext()
    interruptTilt()
    val body = JSONObject().put("device_name", "GRT Portal")
    val res = postJson("/api/bt_joystick/remote_session", body)
    tx.ensureActive()
    val sid = res?.optString("sid", "")?.trim().orEmpty()
    if (res == null || !res.optBoolean("ok", false) || sid.isEmpty()) {
      val error = res?.optString("error")?.takeIf { it.isNotBlank() }
        ?: if (res?.optBoolean("ok", false) == true) "세션 ID 발급 실패" else "$host:7001 연결 대기 중…"
      synchronized(this) {
        tx.ensureActive()
        _state.update { it.copy(connected = false, error = error) }
      }
      return false
    }
    val port = res.optInt("udp_port", DEFAULT_UDP_PORT).coerceIn(1024, 65535)
    val cfg = JoystickTuningConfig.fromJson(res.optJSONObject("config"))
    // Prepare the socket off the lifecycle lock. A pause can cancel this job during DNS.
    val udp = if (httpFallbackMode) null else runCatching {
      val addr = InetAddress.getByName(host.trim())
      addr to DatagramSocket().apply { soTimeout = 250 }
    }.getOrNull()

    var toClose = udp?.second
    try {
      synchronized(this) {
        // stop() cancels the old job under this lock, even if start() already ran again.
        tx.ensureActive()
        if (!running) return false
        toClose = udpSocket
        rxJob?.cancel()
        udpPort = port
        targetAddress = udp?.first
        udpSocket = udp?.second
        httpFallbackMode = udp == null
        seqCounter = 0L
        lastAckMonoMs = androidMonoMs()
        sessionId = sid
        rxJob = udp?.second?.let { sock -> scope.launch { udpRxLoop(sock) } }
        _state.update {
          it.copy(
            udpPort = port,
            transport = if (httpFallbackMode) "HTTP 폴백" else "UDP $port",
            joystickMode = res.optBoolean("joystick_mode", it.joystickMode),
            isOnroad = res.optBoolean("is_onroad", it.isOnroad),
            config = cfg,
            error = null,
          )
        }
      }
    } finally {
      // Close either the unpublished socket after cancellation, or the replaced one.
      toClose?.close()
    }
    return true
  }

  private fun udpRxLoop(sock: DatagramSocket) {
    val buf = ByteArray(1536)
    val pkt = DatagramPacket(buf, buf.size)
    while (running && !sock.isClosed) {
      try {
        sock.receive(pkt)
        if (pkt.address != targetAddress || pkt.port != udpPort) continue
        val txt = String(pkt.data, pkt.offset, pkt.length, Charsets.UTF_8)
        val obj = JSONObject(txt)
        synchronized(this) {
          if (sock !== udpSocket || !running || sessionId == null) return
          when (obj.optString("t", "")) {
            "ack" -> applyAck(obj, System.currentTimeMillis(), "UDP $udpPort")
            "err" -> if (obj.optString("code") == "no_session") {
              interruptTilt()
              sessionId = null
            }
          }
        }
      } catch (_: SocketTimeoutException) {
        continue
      } catch (_: Exception) {
        if (!running || sock.isClosed) break
      }
    }
  }

  private fun applyAck(obj: JSONObject, nowWallMs: Long, transportLabel: String, httpSentAt: Long? = null) {
    val txTs = obj.optLong("ts_ms", 0L)
    val rtt = if (txTs > 0L) (nowWallMs - txTs).coerceIn(0L, 9999L) else -1L
    lastAckMonoMs = androidMonoMs()
    // Only a recent, echoed command authorizes sensor steering. A slow HTTP response
    // must not refresh the hold just because the stream coroutine was blocked.
    val now = SystemClock.elapsedRealtime()
    val age = if (httpSentAt != null) now - httpSentAt else nowWallMs - txTs
    if (obj.optBoolean("jmode", false) && age in 0L..250L) {
      if (lastTiltAckMs > 0L && now - lastTiltAckMs > 250L) tilt.interrupt()
      lastTiltAckMs = now - age
    } else {
      interruptTilt()
    }
    val maxKph = obj.optInt("max_kph", -1)
    val maxAng = obj.optInt("max_ang", -1)
    val steerMode = obj.optString("steer_mode", "")
    _state.update { cur ->
      val nextCfg = cur.config.copy(
        maxSpeedKph = if (maxKph > 0) maxKph else cur.config.maxSpeedKph,
        maxSteerAngleDeg = if (maxAng > 0) maxAng else cur.config.maxSteerAngleDeg,
        steerMode = if (steerMode == "angle" || steerMode == "torque") steerMode else cur.config.steerMode,
        deadmanRequired = if (obj.has("deadman_req")) obj.optBoolean("deadman_req", cur.config.deadmanRequired) else cur.config.deadmanRequired,
      )
      cur.copy(
        connected = true,
        transport = transportLabel,
        rttMs = if (rtt >= 0L) rtt else cur.rttMs,
        isOnroad = obj.optBoolean("onroad", cur.isOnroad),
        joystickMode = obj.optBoolean("jmode", cur.joystickMode),
        cruiseEnabled = obj.optBoolean("en", cur.cruiseEnabled),
        vEgoKph = obj.optDouble("v_kph", cur.vEgoKph.toDouble()).toFloat(),
        steerAngleDeg = obj.optDouble("ang_deg", cur.steerAngleDeg.toDouble()).toFloat(),
        config = nextCfg,
        error = null,
      )
    }
  }

  private suspend fun postJson(path: String, payload: JSONObject): JSONObject? = withContext(Dispatchers.IO) {
    var conn: HttpURLConnection? = null
    try {
      conn = (URL(baseUrl() + path).openConnection() as HttpURLConnection).apply {
        requestMethod = "POST"
        connectTimeout = HTTP_TIMEOUT_MS
        readTimeout = HTTP_TIMEOUT_MS
        doOutput = true
        setRequestProperty("Content-Type", "application/json; charset=utf-8")
        applyAuth(this)
      }
      val bytes = payload.toString().toByteArray(Charsets.UTF_8)
      conn.outputStream.use { os ->
        os.write(bytes)
        os.flush()
      }
      val code = conn.responseCode
      val stream = if (code in 200..299) conn.inputStream else conn.errorStream
      val body = stream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() }.orEmpty()
      if (body.isBlank()) {
        if (code in 200..299) JSONObject().put("ok", true) else JSONObject().put("ok", false).put("error", "HTTP $code")
      } else {
        JSONObject(body)
      }
    } catch (e: Exception) {
      JSONObject().put("ok", false).put("error", e.message ?: e.javaClass.simpleName)
    } finally {
      conn?.disconnect()
    }
  }

  private fun androidMonoMs(): Long = System.nanoTime() / 1_000_000L
}
