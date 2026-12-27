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

  private companion object {
    const val KEY_SAVED_IPS = "saved_ips"
    const val KEY_LAST_PORT = "last_port"
    const val MAX_SAVED_IPS = 6
  }
}
