package com.example.grtportal.data

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.withContext
import java.net.HttpURLConnection
import java.net.Inet4Address
import java.net.InetSocketAddress
import java.net.NetworkInterface
import java.net.Socket
import java.net.URI
import java.net.URL
import java.util.Collections
import java.util.concurrent.atomic.AtomicInteger

enum class ConnectionMode {
  LAN,
  TAILSCALE,
}

enum class SwitchAction {
  NONE,
  SWITCH_TO_LAN,
  SWITCH_TO_TAILSCALE,
}

data class AutoSwitchState(
  val lanSuccessStreak: Int = 0,
  val lanFailStreak: Int = 0,
)

data class TailscaleStatus(
  val host: String,
  val isFunnelDomain: Boolean,
  val hasPort7000: Boolean,
  val hasPort7001: Boolean,
  val rttMs: Long,
  val authRequired: Boolean = false,
  val authValid: Boolean = false,
) {
  val hasAnyPort: Boolean get() = hasPort7000 || hasPort7001
}

data class DiscoveredDevice(
  val ip: String,
  val hasPort7000: Boolean,
  val hasPort7001: Boolean,
  val rttMs: Long,
  val isManual: Boolean = false,
) {
  val hasAnyPort: Boolean get() = hasPort7000 || hasPort7001
}

data class ScanProgress(
  val scanning: Boolean = false,
  val scannedCount: Int = 0,
  val totalCount: Int = 0,
  val subnets: List<String> = emptyList(),
  val devices: List<DiscoveredDevice> = emptyList(),
  val probedIps: Set<String> = emptySet(),
  val error: String? = null,
) {
  val fraction: Float get() = if (totalCount <= 0) 0f else (scannedCount.toFloat() / totalCount.toFloat()).coerceIn(0f, 1f)
}

object NetworkScanner {
  const val PORT_CARROT_WEB = 7000
  const val PORT_GRT_CONFIG = 7001
  const val FUNNEL_CARROT_WEB_PORT = 8443

  private const val TCP_TIMEOUT_MS = 450
  private const val TCP_CONFIRM_TIMEOUT_MS = 1000
  private const val HTTP_CONNECT_TIMEOUT_MS = 1000
  private const val HTTP_READ_TIMEOUT_MS = 1500
  private const val TS_CONNECT_TIMEOUT_MS = 2200
  private const val TS_READ_TIMEOUT_MS = 2800
  private const val MAX_CONCURRENCY = 32
  private val HOSTNAME_RE = Regex("^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")

  fun urlFor(ip: String, port: Int): String = urlForEndpoint(ConnectionMode.LAN, ip, port, null)

  fun defaultPathForPort(port: Int): String =
    when (port) {
      PORT_GRT_CONFIG -> "/grt_config"
      else -> "/"
    }

  fun normalizeTailscaleHost(raw: String): String {
    val trimmed = raw.trim()
      .removePrefix("http://")
      .removePrefix("https://")
      .substringBefore("/")
      .substringBefore("?")
      .substringBefore("#")
      .substringBefore(":")
      .trim()
      .lowercase()
    if (trimmed.isEmpty()) return ""
    if (isValidIpv4(trimmed)) return trimmed
    if (trimmed.contains("..") || !trimmed.contains(".") || !HOSTNAME_RE.matches(trimmed)) return ""
    return trimmed
  }

  fun isValidTailscaleHost(raw: String): Boolean = normalizeTailscaleHost(raw).isNotEmpty()

  fun isTailscaleIp(host: String): Boolean {
    if (!isValidIpv4(host)) return false
    val parts = host.trim().split(".")
    val first = parts[0].toIntOrNull() ?: return false
    val second = parts[1].toIntOrNull() ?: return false
    return first == 100 && second in 64..127
  }

  fun isFunnelDomain(host: String): Boolean {
    val clean = normalizeTailscaleHost(host)
    return clean.isNotEmpty() && !isValidIpv4(clean) && clean.endsWith(".ts.net")
  }

  fun urlForEndpoint(
    mode: ConnectionMode,
    host: String,
    port: Int,
    pathAndQuery: String? = null,
  ): String {
    val cleanHost = if (mode == ConnectionMode.TAILSCALE) {
      normalizeTailscaleHost(host).ifEmpty { host.trim() }
    } else {
      host.trim()
    }
    val rawPath = pathAndQuery?.trim().orEmpty()
    val path = if (rawPath.isEmpty()) {
      defaultPathForPort(port)
    } else if (rawPath.startsWith("/")) {
      rawPath
    } else {
      "/$rawPath"
    }
    return if (mode == ConnectionMode.TAILSCALE && isFunnelDomain(cleanHost)) {
      if (port == PORT_GRT_CONFIG) "https://$cleanHost$path" else "https://$cleanHost:$FUNNEL_CARROT_WEB_PORT$path"
    } else {
      "http://$cleanHost:$port$path"
    }
  }

  fun preservePathOnSwitch(
    currentUrl: String?,
    targetMode: ConnectionMode,
    targetHost: String,
    targetPort: Int,
  ): String {
    val extracted = if (!currentUrl.isNullOrBlank()) {
      runCatching {
        val uri = URI(currentUrl)
        val p = uri.rawPath.orEmpty()
        val q = uri.rawQuery
        val f = uri.rawFragment
        val sb = StringBuilder()
        if (p.isNotEmpty()) sb.append(p) else sb.append(defaultPathForPort(targetPort))
        if (!q.isNullOrEmpty()) sb.append('?').append(q)
        if (!f.isNullOrEmpty()) sb.append('#').append(f)
        sb.toString()
      }.getOrNull()
    } else {
      null
    }
    return urlForEndpoint(targetMode, targetHost, targetPort, extracted)
  }

  fun evaluateAutoSwitch(
    currentMode: ConnectionMode,
    autoSwitchEnabled: Boolean,
    lanConfigured: Boolean,
    tailscaleConfigured: Boolean,
    wifiConnected: Boolean,
    lanReachable: Boolean,
    tailscaleReachable: Boolean,
    state: AutoSwitchState,
    threshold: Int = 2,
    immediateOnWifiEvent: Boolean = false,
  ): Pair<SwitchAction, AutoSwitchState> {
    if (!autoSwitchEnabled) return SwitchAction.NONE to AutoSwitchState()
    val safeThreshold = threshold.coerceAtLeast(1)
    return when (currentMode) {
      ConnectionMode.TAILSCALE -> {
        if (lanConfigured && lanReachable) {
          val nextOk = state.lanSuccessStreak + 1
          if (nextOk >= safeThreshold || (immediateOnWifiEvent && wifiConnected)) {
            SwitchAction.SWITCH_TO_LAN to AutoSwitchState()
          } else {
            SwitchAction.NONE to AutoSwitchState(lanSuccessStreak = nextOk, lanFailStreak = 0)
          }
        } else {
          SwitchAction.NONE to AutoSwitchState()
        }
      }
      ConnectionMode.LAN -> {
        if (!lanReachable) {
          val nextFail = state.lanFailStreak + 1
          val shouldSwitch = (nextFail >= safeThreshold || (immediateOnWifiEvent && !wifiConnected)) &&
            tailscaleConfigured && tailscaleReachable
          if (shouldSwitch) {
            SwitchAction.SWITCH_TO_TAILSCALE to AutoSwitchState()
          } else {
            SwitchAction.NONE to AutoSwitchState(lanSuccessStreak = 0, lanFailStreak = nextFail)
          }
        } else {
          SwitchAction.NONE to AutoSwitchState()
        }
      }
    }
  }

  fun isValidIpv4(ip: String): Boolean {
    val parts = ip.trim().split(".")
    if (parts.size != 4) return false
    return parts.all { part ->
      if (part.isEmpty() || part.length > 3 || !part.all { it.isDigit() }) return@all false
      val n = part.toIntOrNull() ?: return@all false
      n in 0..255
    }
  }

  fun ipInCidr(ip: String, networkIp: String, prefixLength: Int): Boolean {
    if (!isValidIpv4(ip) || !isValidIpv4(networkIp) || prefixLength !in 0..32) return false
    fun toInt(addr: String): Long {
      val parts = addr.trim().split(".").map { it.toLong() }
      return (parts[0] shl 24) or (parts[1] shl 16) or (parts[2] shl 8) or parts[3]
    }
    val mask = if (prefixLength == 0) 0L else (0xFFFFFFFFL shl (32 - prefixLength)) and 0xFFFFFFFFL
    return (toInt(ip) and mask) == (toInt(networkIp) and mask)
  }

  fun isHostOnLocalInterfaceSubnet(targetIp: String): Boolean {
    if (!isValidIpv4(targetIp)) return false
    val interfaces = runCatching {
      Collections.list(NetworkInterface.getNetworkInterfaces())
    }.getOrDefault(emptyList())
    for (iface in interfaces) {
      val up = runCatching { iface.isUp && !iface.isLoopback }.getOrDefault(false)
      if (!up || isLikelyCellular(iface.name ?: "")) continue
      val ifAddrs = runCatching { iface.interfaceAddresses }.getOrDefault(emptyList())
      for (ia in ifAddrs) {
        val addr = ia.address
        if (addr !is Inet4Address || addr.isLoopbackAddress) continue
        val localIp = addr.hostAddress ?: continue
        val prefix = ia.networkPrefixLength.toInt()
        if (addr.isSiteLocalAddress && ipInCidr(targetIp, localIp, prefix)) {
          return true
        }
      }
    }
    return false
  }

  fun parseSubnetPrefix(ip: String): String? {
    if (!isValidIpv4(ip)) return null
    val idx = ip.trim().lastIndexOf('.')
    return if (idx > 0) ip.trim().substring(0, idx) else null
  }

  private fun isLikelyCellular(name: String): Boolean {
    val lower = name.lowercase()
    return lower.startsWith("rmnet") ||
      lower.startsWith("ccmni") ||
      lower.startsWith("pdp") ||
      lower.startsWith("clat") ||
      lower.startsWith("dummy") ||
      lower.startsWith("tun")
  }

  fun discoverLocalSubnets(): Pair<List<String>, Set<String>> {
    val preferredPrefixes = linkedSetOf<String>()
    val fallbackPrefixes = linkedSetOf<String>()
    val ownIps = linkedSetOf<String>()

    val interfaces = runCatching {
      Collections.list(NetworkInterface.getNetworkInterfaces())
    }.getOrDefault(emptyList())

    for (iface in interfaces) {
      val up = runCatching { iface.isUp && !iface.isLoopback }.getOrDefault(false)
      if (!up) continue
      val addrs = runCatching { Collections.list(iface.inetAddresses) }.getOrDefault(emptyList())
      for (addr in addrs) {
        if (addr !is Inet4Address || addr.isLoopbackAddress) continue
        val ip = addr.hostAddress ?: continue
        val prefix = parseSubnetPrefix(ip) ?: continue
        ownIps.add(ip)
        if (!isLikelyCellular(iface.name ?: "") && addr.isSiteLocalAddress) {
          preferredPrefixes.add(prefix)
        } else if (addr.isSiteLocalAddress) {
          fallbackPrefixes.add(prefix)
        }
      }
    }

    val chosen = if (preferredPrefixes.isNotEmpty()) preferredPrefixes.toList() else fallbackPrefixes.toList()
    return chosen to ownIps
  }

  private fun tcpOpen(ip: String, port: Int, timeoutMs: Int = TCP_TIMEOUT_MS): Long? {
    val startNs = System.nanoTime()
    return try {
      Socket().use { socket ->
        socket.connect(InetSocketAddress(ip, port), timeoutMs)
      }
      ((System.nanoTime() - startNs) / 1_000_000L).coerceAtLeast(1L)
    } catch (_: Exception) {
      null
    }
  }

  private fun httpStatus(
    url: String,
    bearerKey: String = "",
    connectTimeoutMs: Int = HTTP_CONNECT_TIMEOUT_MS,
    readTimeoutMs: Int = HTTP_READ_TIMEOUT_MS,
    requireBodyCheck: Boolean = false,
  ): Pair<Int?, Long> {
    var conn: HttpURLConnection? = null
    val startNs = System.nanoTime()
    return try {
      conn = (URL(url).openConnection() as HttpURLConnection).apply {
        requestMethod = "GET"
        instanceFollowRedirects = false
        connectTimeout = connectTimeoutMs
        readTimeout = readTimeoutMs
        setRequestProperty("Accept", "application/json, text/html, */*")
        setRequestProperty("Connection", "close")
        if (bearerKey.isNotBlank()) {
          setRequestProperty("Authorization", "Bearer ${bearerKey.trim()}")
        }
      }
      val code = conn.responseCode
      val rtt = ((System.nanoTime() - startNs) / 1_000_000L).coerceAtLeast(1L)
      if (requireBodyCheck && code in 200..299) {
        val body = conn.inputStream.bufferedReader().use { reader ->
          val buf = CharArray(512)
          val n = reader.read(buf)
          if (n > 0) String(buf, 0, n) else ""
        }
        val valid = body.contains("\"ok\"") || body.contains("grt_config", ignoreCase = true) || body.contains("<!doctype", ignoreCase = true)
        (if (valid) code else null) to rtt
      } else {
        code to rtt
      }
    } catch (_: Exception) {
      null to 0L
    } finally {
      conn?.disconnect()
    }
  }

  private fun verifyHttp(url: String, requireBodyCheck: Boolean = false): Boolean {
    val (code, _) = httpStatus(url, requireBodyCheck = requireBodyCheck)
    return code != null && (code in 200..399 || code == 401)
  }

  suspend fun probeTailscale(rawHost: String, apiKey: String = ""): TailscaleStatus = withContext(Dispatchers.IO) {
    val host = normalizeTailscaleHost(rawHost)
    if (host.isEmpty()) {
      return@withContext TailscaleStatus(
        host = "",
        isFunnelDomain = false,
        hasPort7000 = false,
        hasPort7001 = false,
        rttMs = 0L,
      )
    }
    val funnel = isFunnelDomain(host)
    val url7000 = urlForEndpoint(ConnectionMode.TAILSCALE, host, PORT_CARROT_WEB, "/")
    val url7001Api = urlForEndpoint(ConnectionMode.TAILSCALE, host, PORT_GRT_CONFIG, "/api/creep_fix")
    val url7001Html = urlForEndpoint(ConnectionMode.TAILSCALE, host, PORT_GRT_CONFIG, "/grt_config")

    val d7000 = async {
      httpStatus(
        url7000,
        bearerKey = if (funnel) apiKey else "",
        connectTimeoutMs = TS_CONNECT_TIMEOUT_MS,
        readTimeoutMs = TS_READ_TIMEOUT_MS,
      )
    }
    val d7001 = async {
      httpStatus(
        url7001Api,
        bearerKey = apiKey,
        connectTimeoutMs = TS_CONNECT_TIMEOUT_MS,
        readTimeoutMs = TS_READ_TIMEOUT_MS,
        requireBodyCheck = true,
      )
    }
    val (code7000, rtt7000) = d7000.await()
    var (code7001, rtt7001) = d7001.await()
    val ok7000 = code7000 != null && (code7000 in 200..399 || (funnel && code7000 == 401))
    var ok7001 = code7001 != null && (code7001 in 200..399 || code7001 == 401)
    var authRequired = code7001 == 401 || (funnel && code7000 == 401)
    var authValid = (code7001 != null && code7001 in 200..299) && (!funnel || (code7000 != null && code7000 in 200..299))

    if (!ok7001) {
      val (htmlCode, htmlRtt) = httpStatus(
        url7001Html,
        connectTimeoutMs = TS_CONNECT_TIMEOUT_MS,
        readTimeoutMs = TS_READ_TIMEOUT_MS,
      )
      if (htmlCode != null && (htmlCode in 200..399 || htmlCode == 401)) {
        ok7001 = true
        rtt7001 = htmlRtt
        authRequired = htmlCode == 401
      }
    }

    val bestRtt = listOfNotNull(if (ok7000) rtt7000 else null, if (ok7001) rtt7001 else null).minOrNull() ?: 0L
    TailscaleStatus(
      host = host,
      isFunnelDomain = funnel,
      hasPort7000 = ok7000,
      hasPort7001 = ok7001,
      rttMs = bestRtt,
      authRequired = authRequired,
      authValid = authValid,
    )
  }

  suspend fun quickReachable(
    mode: ConnectionMode,
    host: String,
    port: Int,
    apiKey: String = "",
    timeoutMs: Int = 1100,
  ): Boolean = withContext(Dispatchers.IO) {
    val cleanHost = if (mode == ConnectionMode.TAILSCALE) normalizeTailscaleHost(host) else host.trim()
    if (cleanHost.isEmpty()) return@withContext false

    suspend fun checkPort(p: Int): Boolean {
      val path = if (p == PORT_GRT_CONFIG) "/api/creep_fix" else "/"
      val url = urlForEndpoint(mode, cleanHost, p, path)
      val key = if (mode == ConnectionMode.TAILSCALE && p == PORT_GRT_CONFIG) apiKey else ""
      val (code, _) = httpStatus(
        url = url,
        bearerKey = key,
        connectTimeoutMs = timeoutMs,
        readTimeoutMs = timeoutMs + 300,
        requireBodyCheck = false,
      )
      return code != null && (code in 200..399 || code == 401)
    }

    if (checkPort(port)) return@withContext true
    val other = if (port == PORT_CARROT_WEB) PORT_GRT_CONFIG else PORT_CARROT_WEB
    checkPort(other)
  }

  suspend fun probeSingleIp(ip: String, isManual: Boolean = false): DiscoveredDevice = withContext(Dispatchers.IO) {
    val cleanIp = ip.trim()

    suspend fun probePort(port: Int, verifyFn: () -> Boolean): Pair<Boolean, Long?> {
      val rtt = tcpOpen(cleanIp, port, TCP_CONFIRM_TIMEOUT_MS) ?: return false to null
      return verifyFn() to rtt
    }

    val verify7000 = { verifyHttp("http://$cleanIp:$PORT_CARROT_WEB/") }
    val verify7001 = {
      verifyHttp("http://$cleanIp:$PORT_GRT_CONFIG/api/creep_fix", requireBodyCheck = true) ||
        verifyHttp("http://$cleanIp:$PORT_GRT_CONFIG/grt_config", requireBodyCheck = false)
    }

    val p7000 = async { probePort(PORT_CARROT_WEB, verify7000) }
    val p7001 = async { probePort(PORT_GRT_CONFIG, verify7001) }
    var (ok7000, rtt7000) = p7000.await()
    var (ok7001, rtt7001) = p7001.await()

    // Retry companion port once if host already responded on the other port (avoids Wi-Fi packet drop misses)
    if (ok7000 && !ok7001) {
      val retry = probePort(PORT_GRT_CONFIG, verify7001)
      ok7001 = retry.first
      rtt7001 = retry.second
    } else if (ok7001 && !ok7000) {
      val retry = probePort(PORT_CARROT_WEB, verify7000)
      ok7000 = retry.first
      rtt7000 = retry.second
    }

    val bestRtt = listOfNotNull(if (ok7000) rtt7000 else null, if (ok7001) rtt7001 else null).minOrNull() ?: 0L
    DiscoveredDevice(
      ip = cleanIp,
      hasPort7000 = ok7000,
      hasPort7001 = ok7001,
      rttMs = bestRtt,
      isManual = isManual,
    )
  }

  internal fun sortDevices(
    devices: Collection<DiscoveredDevice>,
    savedIps: List<String>,
  ): List<DiscoveredDevice> {
    val recency = savedIps.withIndex().associate { (idx, ip) -> ip to idx }
    return devices.sortedWith(
      compareBy<DiscoveredDevice> { recency[it.ip] ?: Int.MAX_VALUE }
        .thenByDescending { it.hasPort7000 && it.hasPort7001 }
        .thenByDescending { it.hasPort7001 }
        .thenByDescending { it.hasPort7000 }
        .thenBy { it.rttMs },
    )
  }

  suspend fun scan(
    savedIps: List<String>,
    onProgress: (ScanProgress) -> Unit,
  ) = withContext(Dispatchers.IO) {
    val (subnets, ownIps) = discoverLocalSubnets()
    val foundMap = linkedMapOf<String, DiscoveredDevice>()
    val probedSet = linkedSetOf<String>()
    val lock = Any()

    val validSaved = savedIps.filter { isValidIpv4(it) && it !in ownIps }.distinct()

    fun emit(scanning: Boolean, scanned: Int, total: Int, error: String? = null) {
      val (snapshot, probedSnapshot) = synchronized(lock) {
        sortDevices(foundMap.values, validSaved) to probedSet.toSet()
      }
      onProgress(
        ScanProgress(
          scanning = scanning,
          scannedCount = scanned,
          totalCount = total,
          subnets = subnets,
          devices = snapshot,
          probedIps = probedSnapshot,
          error = error,
        ),
      )
    }

    val targets = linkedSetOf<String>()
    for (prefix in subnets) {
      for (host in 1..254) {
        val candidate = "$prefix.$host"
        if (candidate !in ownIps) targets.add(candidate)
      }
    }
    val orderedTargets = (validSaved + targets).distinct()
    val total = orderedTargets.size

    if (orderedTargets.isEmpty()) {
      emit(scanning = false, scanned = 0, total = 0, error = "Wi-Fi 또는 핫스팟 연결을 찾지 못했습니다. Tailscale 또는 아래 IP 직접 입력을 사용해 보세요.")
      return@withContext
    }

    val done = AtomicInteger(0)
    emit(scanning = true, scanned = 0, total = total)

    // Phase 0: probe the most recently connected IP first so it resolves ahead of everything else
    val lastConnectedIp = validSaved.firstOrNull()
    if (lastConnectedIp != null) {
      val dev = probeSingleIp(lastConnectedIp)
      synchronized(lock) {
        probedSet.add(lastConnectedIp)
        if (dev.hasAnyPort) foundMap[lastConnectedIp] = dev
      }
      emit(scanning = true, scanned = done.incrementAndGet(), total = total)
    }

    // Phase 1: check remaining saved/recent IPs concurrently
    val otherSaved = validSaved.drop(1)
    if (otherSaved.isNotEmpty()) {
      coroutineScope {
        otherSaved.map { ip ->
          async {
            val dev = probeSingleIp(ip)
            synchronized(lock) {
              probedSet.add(ip)
              if (dev.hasAnyPort) foundMap[ip] = dev
            }
            emit(scanning = true, scanned = done.incrementAndGet(), total = total)
          }
        }.awaitAll()
      }
    }

    // Phase 2: sweep remaining /24 hosts in parallel
    val remaining = orderedTargets.filterNot { it in validSaved }
    val sem = Semaphore(MAX_CONCURRENCY)
    coroutineScope {
      remaining.map { ip ->
        async {
          sem.withPermit {
            val rtt7000 = tcpOpen(ip, PORT_CARROT_WEB)
            val rtt7001 = if (rtt7000 == null) tcpOpen(ip, PORT_GRT_CONFIG) else null
            if (rtt7000 != null || rtt7001 != null) {
              // Confirm both ports cleanly with longer timeout and retry
              val dev = probeSingleIp(ip)
              synchronized(lock) {
                probedSet.add(ip)
                if (dev.hasAnyPort) foundMap[ip] = dev
              }
            }
            val count = done.incrementAndGet()
            if (count % 8 == 0 || count == total || rtt7000 != null || rtt7001 != null) {
              emit(scanning = true, scanned = count, total = total)
            }
          }
        }
      }.awaitAll()
    }

    emit(scanning = false, scanned = done.get(), total = total)
  }
}
