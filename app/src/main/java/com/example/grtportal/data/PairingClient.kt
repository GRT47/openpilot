package com.example.grtportal.data

import android.util.Log
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import java.net.HttpURLConnection
import java.net.URL

data class PairingPayload(
  val version: Int,
  val code: String,
  val lanIp: String,
  val tsIp: String,
  val tsDns: String,
)

sealed interface PairingResult {
  data class Success(
    val apiKey: String,
    val lanIp: String,
    val tsIp: String,
    val tsDns: String,
    val usedMode: ConnectionMode,
  ) : PairingResult

  data class Error(val message: String) : PairingResult
}

object PairingClient {
  private const val LOG_TAG = "GRTPairing"
  private val COMPACT_V2_QR_RE = Regex("^2:([0-9A-F]{8}):([A-Z0-9.-]+):([0-9A-Z]{8})$")
  private val COMPACT_QR_RE = Regex("^1([0-9A-F]{8})([0-9A-F]{8})([0-9A-Z]{8})$")
  private val MANUAL_CODE_RE = Regex("^[0-9A-Z]{8}$")
  private val JSON_STR_TEMPLATE = { key: String ->
    Regex(""""${Regex.escape(key)}"\s*:\s*"((?:\\.|[^"\\])*)"""")
  }
  private val JSON_INT_TEMPLATE = { key: String ->
    Regex(""""${Regex.escape(key)}"\s*:\s*(\d+)""")
  }

  private fun unescapeJsonString(raw: String): String {
    val sb = StringBuilder(raw.length)
    var i = 0
    while (i < raw.length) {
      val ch = raw[i]
      if (ch == '\\' && i + 1 < raw.length) {
        when (val next = raw[i + 1]) {
          '"', '\\', '/' -> sb.append(next)
          'b' -> sb.append('\b')
          'f' -> sb.append('\u000C')
          'n' -> sb.append('\n')
          'r' -> sb.append('\r')
          't' -> sb.append('\t')
          'u' -> if (i + 5 < raw.length) {
            val hex = raw.substring(i + 2, i + 6)
            hex.toIntOrNull(16)?.let { sb.append(it.toChar()) }
            i += 4
          }
          else -> sb.append(next)
        }
        i += 2
      } else {
        sb.append(ch)
        i += 1
      }
    }
    return sb.toString()
  }

  internal fun escapeJsonString(value: String): String = buildString(value.length + 2) {
    append('"')
    for (ch in value) {
      when (ch) {
        '\\' -> append("\\\\")
        '"' -> append("\\\"")
        '\n' -> append("\\n")
        '\r' -> append("\\r")
        '\t' -> append("\\t")
        else -> append(ch)
      }
    }
    append('"')
  }

  internal fun extractJsonString(json: String, key: String): String? {
    val match = JSON_STR_TEMPLATE(key).find(json) ?: return null
    return unescapeJsonString(match.groupValues[1])
  }

  internal fun extractJsonInt(json: String, key: String): Int? =
    JSON_INT_TEMPLATE(key).find(json)?.groupValues?.get(1)?.toIntOrNull()

  internal fun hex8ToIpv4(hex: String): String {
    if (hex.length != 8 || hex == "00000000") return ""
    val parts = (0 until 8 step 2).map { idx ->
      hex.substring(idx, idx + 2).toIntOrNull(16) ?: return ""
    }
    return parts.joinToString(".")
  }

  fun normalizeManualCode(raw: String): String {
    val clean = raw.trim().replace("-", "").replace(" ", "").uppercase()
    return if (MANUAL_CODE_RE.matches(clean)) clean else ""
  }

  fun buildManualCodePayload(
    rawCode: String,
    lanCandidates: List<String>,
    tailscaleHost: String,
  ): PairingPayload? {
    val code = normalizeManualCode(rawCode)
    if (code.isEmpty()) return null
    val lanIp = lanCandidates.firstOrNull { NetworkScanner.isValidIpv4(it) }.orEmpty()
    val normTs = NetworkScanner.normalizeTailscaleHost(tailscaleHost)
    val tsIp = normTs.takeIf { NetworkScanner.isValidIpv4(it) }.orEmpty()
    val tsDns = normTs.takeIf { NetworkScanner.isFunnelDomain(it) }.orEmpty()
    if (lanIp.isEmpty() && tsIp.isEmpty() && tsDns.isEmpty()) return null
    return PairingPayload(
      version = 1,
      code = code,
      lanIp = lanIp,
      tsIp = tsIp,
      tsDns = tsDns,
    )
  }

  fun parsePairingPayload(raw: String): PairingPayload? {
    val text = raw.trim()
    val upper = text.uppercase()
    // Compact v2 pure Alphanumeric QR with Funnel DNS (works without Tailscale app on phone)
    val v2Match = COMPACT_V2_QR_RE.matchEntire(upper)
    if (v2Match != null) {
      val lanIp = hex8ToIpv4(v2Match.groupValues[1])
      val shortDns = v2Match.groupValues[2].lowercase().removeSuffix(".ts.net")
      val tsDns = NetworkScanner.normalizeTailscaleHost("$shortDns.ts.net")
        .takeIf { NetworkScanner.isFunnelDomain(it) }.orEmpty()
      val code = v2Match.groupValues[3]
      if (lanIp.isEmpty() && tsDns.isEmpty()) return null
      return PairingPayload(
        version = 2,
        code = code,
        lanIp = lanIp,
        tsIp = "",
        tsDns = tsDns,
      )
    }
    // Compact v1 pure Alphanumeric QR (25 chars, QR Version 1 EC=L)
    val compactMatch = COMPACT_QR_RE.matchEntire(upper)
    if (compactMatch != null) {
      val lanIp = hex8ToIpv4(compactMatch.groupValues[1])
      val tsIp = hex8ToIpv4(compactMatch.groupValues[2])
      val code = compactMatch.groupValues[3]
      if (lanIp.isEmpty() && tsIp.isEmpty()) return null
      return PairingPayload(
        version = 1,
        code = code,
        lanIp = lanIp,
        tsIp = tsIp,
        tsDns = "",
      )
    }
    // Legacy JSON v1 payload compatibility
    if (!text.startsWith("{") || !text.endsWith("}")) return null
    val version = extractJsonInt(text, "v") ?: return null
    if (version != 1) return null
    val code = extractJsonString(text, "p")?.trim()?.replace("-", "")?.replace(" ", "").orEmpty()
    if (code.length < 8 || code.length > 128) return null
    val lanRaw = extractJsonString(text, "lan")?.trim().orEmpty()
    val lanIp = if (NetworkScanner.isValidIpv4(lanRaw)) lanRaw else ""
    val tsIpRaw = extractJsonString(text, "ts")?.trim().orEmpty()
    val tsIp = NetworkScanner.normalizeTailscaleHost(tsIpRaw).takeIf { NetworkScanner.isValidIpv4(it) }.orEmpty()
    val tsDnsRaw = extractJsonString(text, "dns")?.trim().orEmpty()
    val tsDns = NetworkScanner.normalizeTailscaleHost(tsDnsRaw).takeIf { NetworkScanner.isFunnelDomain(it) }.orEmpty()
    if (lanIp.isEmpty() && tsIp.isEmpty() && tsDns.isEmpty()) return null
    return PairingPayload(
      version = version,
      code = code,
      lanIp = lanIp,
      tsIp = tsIp,
      tsDns = tsDns,
    )
  }

  fun buildExchangeCandidates(
    payload: PairingPayload,
    tryLan: Boolean,
  ): List<Pair<ConnectionMode, String>> {
    val out = mutableListOf<Pair<ConnectionMode, String>>()
    if (tryLan && payload.lanIp.isNotEmpty()) {
      out.add(ConnectionMode.LAN to "http://${payload.lanIp}:${NetworkScanner.PORT_GRT_CONFIG}/api/pairing/exchange")
    }
    if (payload.tsIp.isNotEmpty()) {
      out.add(ConnectionMode.TAILSCALE to "http://${payload.tsIp}:${NetworkScanner.PORT_GRT_CONFIG}/api/pairing/exchange")
    }
    if (payload.tsDns.isNotEmpty()) {
      out.add(ConnectionMode.TAILSCALE to "https://${payload.tsDns}/api/pairing/exchange")
    }
    if (!tryLan && payload.lanIp.isNotEmpty()) {
      out.add(ConnectionMode.LAN to "http://${payload.lanIp}:${NetworkScanner.PORT_GRT_CONFIG}/api/pairing/exchange")
    }
    return out
  }

  suspend fun establishFunnelWebSession(funnelHost: String, bearerVal: String): String? = withContext(Dispatchers.IO) {
    val cleanHost = NetworkScanner.normalizeTailscaleHost(funnelHost)
    if (!NetworkScanner.isFunnelDomain(cleanHost) || bearerVal.isBlank()) return@withContext null
    val authUrl = "https://$cleanHost:${NetworkScanner.FUNNEL_CARROT_WEB_PORT}/__grt_auth"
    var conn: HttpURLConnection? = null
    try {
      conn = (URL(authUrl).openConnection() as HttpURLConnection).apply {
        requestMethod = "POST"
        doOutput = true
        instanceFollowRedirects = false
        connectTimeout = 3500
        readTimeout = 4000
        setRequestProperty("Authorization", "Bearer ${bearerVal.trim()}")
        setRequestProperty("Connection", "close")
        setFixedLengthStreamingMode(0)
      }
      conn.outputStream.use { }
      val code = conn.responseCode
      if (code !in 200..299) {
        runCatching { Log.w(LOG_TAG, "Funnel web session auth failed: HTTP $code at $authUrl") }
        return@withContext null
      }
      val setCookies = conn.headerFields["Set-Cookie"]
        ?: conn.headerFields.entries.firstOrNull { it.key?.equals("Set-Cookie", ignoreCase = true) == true }?.value
      val sessionCookie = setCookies?.firstOrNull { it.trimStart().startsWith("grt_cw_session=") }
      if (sessionCookie != null) {
        runCatching { Log.i(LOG_TAG, "Funnel web session cookie acquired for $cleanHost") }
      }
      sessionCookie
    } catch (exc: Exception) {
      runCatching { Log.w(LOG_TAG, "Funnel web session error at $authUrl: ${exc.javaClass.simpleName}: ${exc.message}") }
      null
    } finally {
      conn?.disconnect()
    }
  }

  suspend fun exchangePairingCode(
    payload: PairingPayload,
    wifiConnected: Boolean,
  ): PairingResult = withContext(Dispatchers.IO) {
    val tryLan = payload.lanIp.isNotEmpty() && (wifiConnected || NetworkScanner.isHostOnLocalInterfaceSubnet(payload.lanIp))
    val candidates = buildExchangeCandidates(payload, tryLan = tryLan)
    if (candidates.isEmpty()) {
      return@withContext PairingResult.Error("QR 코드에 연결 가능한 주소가 없습니다.")
    }

    val bodyBytes = """{"code":${escapeJsonString(payload.code)}}""".toByteArray(Charsets.UTF_8)
    var lastErr = "콤마 기기에 연결하지 못했습니다. 인터넷·Wi-Fi 연결을 확인해 주세요."

    for ((mode, url) in candidates) {
      var conn: HttpURLConnection? = null
      try {
        runCatching { Log.i(LOG_TAG, "Exchanging pairing code via $mode $url") }
        conn = (URL(url).openConnection() as HttpURLConnection).apply {
          requestMethod = "POST"
          doOutput = true
          instanceFollowRedirects = false
          connectTimeout = if (mode == ConnectionMode.LAN) 2000 else 3500
          readTimeout = if (mode == ConnectionMode.LAN) 2500 else 4000
          setRequestProperty("Content-Type", "application/json; charset=utf-8")
          setRequestProperty("Accept", "application/json")
          setRequestProperty("Connection", "close")
          setFixedLengthStreamingMode(bodyBytes.size)
        }
        conn.outputStream.use { it.write(bodyBytes) }
        val status = conn.responseCode
        val stream = if (status in 200..299) conn.inputStream else conn.errorStream
        val respText = stream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() }.orEmpty()

        when {
          status in 200..299 -> {
            val apiKey = extractJsonString(respText, "api_key")?.trim().orEmpty()
            if (apiKey.length < 16) {
              return@withContext PairingResult.Error("기기 응답에서 API 키를 확인하지 못했습니다.")
            }
            val lanRaw = extractJsonString(respText, "lan_ip")?.trim().orEmpty()
            val tsIpRaw = extractJsonString(respText, "ts_ip")?.trim().orEmpty()
            val tsDnsRaw = extractJsonString(respText, "ts_dns")?.trim().orEmpty()
            return@withContext PairingResult.Success(
              apiKey = apiKey,
              lanIp = if (NetworkScanner.isValidIpv4(lanRaw)) lanRaw else payload.lanIp,
              tsIp = NetworkScanner.normalizeTailscaleHost(tsIpRaw).takeIf { NetworkScanner.isValidIpv4(it) } ?: payload.tsIp,
              tsDns = NetworkScanner.normalizeTailscaleHost(tsDnsRaw).takeIf { NetworkScanner.isFunnelDomain(it) } ?: payload.tsDns,
              usedMode = mode,
            )
          }
          status == 401 -> {
            return@withContext PairingResult.Error("만료되었거나 이미 사용된 QR 코드입니다. 콤마 화면에서 QR을 다시 열어 주세요.")
          }
          status == 429 -> {
            return@withContext PairingResult.Error("인증 시도가 너무 많습니다. 잠시 후 다시 시도해 주세요.")
          }
          else -> {
            lastErr = "기기 응답 오류 (HTTP $status)"
          }
        }
      } catch (exc: Exception) {
        runCatching { Log.w(LOG_TAG, "Pairing attempt failed at $url: ${exc.javaClass.simpleName}: ${exc.message}") }
        // Try next candidate
      } finally {
        conn?.disconnect()
      }
    }

    PairingResult.Error(lastErr)
  }
}
