package com.example.grtportal.data

import android.content.Context

class PortalPreferences(context: Context) {
  private val prefs = context.getSharedPreferences("grt_portal_prefs", Context.MODE_PRIVATE)

  fun getSavedIps(): List<String> {
    val raw = prefs.getString(KEY_SAVED_IPS, "") ?: ""
    if (raw.isBlank()) return emptyList()
    return raw.split(",").map { it.trim() }.filter { NetworkScanner.isValidIpv4(it) }.distinct()
  }

  fun rememberIp(ip: String) {
    if (!NetworkScanner.isValidIpv4(ip)) return
    val updated = (listOf(ip.trim()) + getSavedIps().filterNot { it == ip.trim() }).take(MAX_SAVED_IPS)
    prefs.edit().putString(KEY_SAVED_IPS, updated.joinToString(",")).apply()
  }

  fun removeIp(ip: String) {
    val updated = getSavedIps().filterNot { it == ip.trim() }
    prefs.edit().putString(KEY_SAVED_IPS, updated.joinToString(",")).apply()
  }

  fun getLastPort(): Int {
    val p = prefs.getInt(KEY_LAST_PORT, NetworkScanner.PORT_GRT_CONFIG)
    return if (p == NetworkScanner.PORT_CARROT_WEB || p == NetworkScanner.PORT_GRT_CONFIG) p else NetworkScanner.PORT_GRT_CONFIG
  }

  fun setLastPort(port: Int) {
    prefs.edit().putInt(KEY_LAST_PORT, port).apply()
  }

  fun isTailscaleEnabled(): Boolean = prefs.getBoolean(KEY_TS_ENABLED, false)

  fun setTailscaleEnabled(enabled: Boolean) {
    prefs.edit().putBoolean(KEY_TS_ENABLED, enabled).apply()
  }

  fun getTailscaleHost(): String = NetworkScanner.normalizeTailscaleHost(prefs.getString(KEY_TS_HOST, "") ?: "")

  fun setTailscaleHost(rawHost: String) {
    val clean = NetworkScanner.normalizeTailscaleHost(rawHost)
    prefs.edit().putString(KEY_TS_HOST, clean).apply()
  }

  fun getTailscaleApiKey(): String = (prefs.getString(KEY_TS_API_KEY, "") ?: "").trim()

  fun setTailscaleApiKey(apiKey: String) {
    prefs.edit().putString(KEY_TS_API_KEY, apiKey.trim()).apply()
  }

  fun isAutoSwitchEnabled(): Boolean = prefs.getBoolean(KEY_AUTO_SWITCH, true)

  fun setAutoSwitchEnabled(enabled: Boolean) {
    prefs.edit().putBoolean(KEY_AUTO_SWITCH, enabled).apply()
  }

  fun getLastMode(): ConnectionMode =
    if (prefs.getString(KEY_LAST_MODE, MODE_LAN) == MODE_TAILSCALE) ConnectionMode.TAILSCALE else ConnectionMode.LAN

  fun setLastMode(mode: ConnectionMode) {
    prefs.edit().putString(KEY_LAST_MODE, if (mode == ConnectionMode.TAILSCALE) MODE_TAILSCALE else MODE_LAN).apply()
  }

  private companion object {
    const val KEY_SAVED_IPS = "saved_ips"
    const val KEY_LAST_PORT = "last_port"
    const val KEY_TS_ENABLED = "ts_enabled"
    const val KEY_TS_HOST = "ts_host"
    const val KEY_TS_API_KEY = "ts_api_key"
    const val KEY_AUTO_SWITCH = "auto_switch_enabled"
    const val KEY_LAST_MODE = "last_connection_mode"
    const val MODE_LAN = "lan"
    const val MODE_TAILSCALE = "tailscale"
    const val MAX_SAVED_IPS = 6
  }
}
