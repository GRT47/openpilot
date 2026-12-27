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
import java.net.URL
import java.util.Collections
import java.util.concurrent.atomic.AtomicInteger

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

  private const val TCP_TIMEOUT_MS = 450
  private const val TCP_CONFIRM_TIMEOUT_MS = 1000
  private const val HTTP_CONNECT_TIMEOUT_MS = 1000
  private const val HTTP_READ_TIMEOUT_MS = 1500
  private const val MAX_CONCURRENCY = 32

  fun urlFor(ip: String, port: Int): String =
    when (port) {
      PORT_GRT_CONFIG -> "http://$ip:$PORT_GRT_CONFIG/grt_config"
      else -> "http://$ip:$PORT_CARROT_WEB/"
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

  private fun verifyHttp(url: String, requireBodyCheck: Boolean = false): Boolean {
    var conn: HttpURLConnection? = null
    return try {
      conn = (URL(url).openConnection() as HttpURLConnection).apply {
        requestMethod = "GET"
        instanceFollowRedirects = false
        connectTimeout = HTTP_CONNECT_TIMEOUT_MS
        readTimeout = HTTP_READ_TIMEOUT_MS
        setRequestProperty("Accept", "application/json, text/html, */*")
        setRequestProperty("Connection", "close")
      }
      val code = conn.responseCode
      if (code !in 200..399 && code != 401) return false
      if (!requireBodyCheck) return true
      val body = conn.inputStream.bufferedReader().use { reader ->
        val buf = CharArray(512)
        val n = reader.read(buf)
        if (n > 0) String(buf, 0, n) else ""
      }
      body.contains("\"ok\"") || body.contains("grt_config", ignoreCase = true) || body.contains("<!doctype", ignoreCase = true)
    } catch (_: Exception) {
      false
    } finally {
      conn?.disconnect()
    }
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
      emit(scanning = false, scanned = 0, total = 0, error = "Wi-Fi 또는 핫스팟 연결을 찾지 못했습니다. 아래에 IP를 직접 입력해 보세요.")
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

    emit(scanning = false, scanned = total, total = total)
  }
}
