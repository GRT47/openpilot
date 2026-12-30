package com.example.grtportal.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class NetworkScannerTest {
  @Test
  fun validatesIpv4Addresses() {
    assertTrue(NetworkScanner.isValidIpv4("192.168.1.124"))
    assertTrue(NetworkScanner.isValidIpv4("172.20.10.1"))
    assertFalse(NetworkScanner.isValidIpv4("192.168.1.999"))
    assertFalse(NetworkScanner.isValidIpv4("192.168.1"))
    assertFalse(NetworkScanner.isValidIpv4("abc.def.ghi.jkl"))
  }

  @Test
  fun parsesSubnetPrefix() {
    assertEquals("192.168.1", NetworkScanner.parseSubnetPrefix("192.168.1.124"))
    assertNull(NetworkScanner.parseSubnetPrefix("not-an-ip"))
  }

  @Test
  fun buildsExpectedUrls() {
    assertEquals("http://192.168.1.124:7000/", NetworkScanner.urlFor("192.168.1.124", 7000))
    assertEquals("http://192.168.1.124:7001/grt_config", NetworkScanner.urlFor("192.168.1.124", 7001))
  }

  @Test
  fun sortsLastConnectedIpFirstThenByRecencyAndPorts() {
    val lastOnly7000 = DiscoveredDevice("192.168.1.124", hasPort7000 = true, hasPort7001 = false, rttMs = 40)
    val prevBoth = DiscoveredDevice("192.168.1.50", hasPort7000 = true, hasPort7001 = true, rttMs = 5)
    val newBoth = DiscoveredDevice("192.168.1.80", hasPort7000 = true, hasPort7001 = true, rttMs = 2)
    val new7001 = DiscoveredDevice("192.168.1.81", hasPort7000 = false, hasPort7001 = true, rttMs = 1)

    val sorted = NetworkScanner.sortDevices(
      devices = listOf(new7001, newBoth, prevBoth, lastOnly7000),
      savedIps = listOf("192.168.1.124", "192.168.1.50"),
    )
    assertEquals(
      listOf("192.168.1.124", "192.168.1.50", "192.168.1.80", "192.168.1.81"),
      sorted.map { it.ip },
    )
  }

  @Test
  fun normalizesTailscaleHosts() {
    assertEquals("100.69.123.38", NetworkScanner.normalizeTailscaleHost("  http://100.69.123.38:7000/  "))
    assertEquals(
      "comma-41a910b8.tailbf3c2.ts.net",
      NetworkScanner.normalizeTailscaleHost("https://COMMA-41A910B8.tailbf3c2.ts.net/grt_config#traj"),
    )
    assertEquals("", NetworkScanner.normalizeTailscaleHost("not-a-host"))
    assertEquals("", NetworkScanner.normalizeTailscaleHost("bad host!.ts.net"))
    assertTrue(NetworkScanner.isTailscaleIp("100.69.123.38"))
    assertFalse(NetworkScanner.isTailscaleIp("192.168.1.124"))
    assertTrue(NetworkScanner.isFunnelDomain("comma-41a910b8.tailbf3c2.ts.net"))
    assertFalse(NetworkScanner.isFunnelDomain("100.69.123.38"))
  }

  @Test
  fun buildsTailscaleAndFunnelUrls() {
    assertEquals(
      "http://100.69.123.38:7000/",
      NetworkScanner.urlForEndpoint(ConnectionMode.TAILSCALE, "100.69.123.38", 7000),
    )
    assertEquals(
      "http://100.69.123.38:7001/grt_config",
      NetworkScanner.urlForEndpoint(ConnectionMode.TAILSCALE, "100.69.123.38", 7001),
    )
    assertEquals(
      "https://comma-41a910b8.tailbf3c2.ts.net/grt_config",
      NetworkScanner.urlForEndpoint(ConnectionMode.TAILSCALE, "comma-41a910b8.tailbf3c2.ts.net", 7001),
    )
    assertEquals(
      "https://comma-41a910b8.tailbf3c2.ts.net:8443/",
      NetworkScanner.urlForEndpoint(ConnectionMode.TAILSCALE, "comma-41a910b8.tailbf3c2.ts.net", 7000),
    )
  }

  @Test
  fun preservesPathQueryAndFragmentOnSwitch() {
    assertEquals(
      "http://192.168.1.124:7001/grt_config?tab=1#traj",
      NetworkScanner.preservePathOnSwitch(
        currentUrl = "http://100.69.123.38:7001/grt_config?tab=1#traj",
        targetMode = ConnectionMode.LAN,
        targetHost = "192.168.1.124",
        targetPort = 7001,
      ),
    )
    assertEquals(
      "https://comma-41a910b8.tailbf3c2.ts.net/grt_config#creep",
      NetworkScanner.preservePathOnSwitch(
        currentUrl = "http://192.168.1.124:7001/grt_config#creep",
        targetMode = ConnectionMode.TAILSCALE,
        targetHost = "comma-41a910b8.tailbf3c2.ts.net",
        targetPort = 7001,
      ),
    )
    assertEquals(
      "http://100.69.123.38:7000/",
      NetworkScanner.preservePathOnSwitch(
        currentUrl = null,
        targetMode = ConnectionMode.TAILSCALE,
        targetHost = "100.69.123.38",
        targetPort = 7000,
      ),
    )
  }

  @Test
  fun matchesSlash23AndSlash24Cidrs() {
    assertTrue(NetworkScanner.ipInCidr("192.168.1.124", "192.168.0.50", 23))
    assertFalse(NetworkScanner.ipInCidr("192.168.2.10", "192.168.0.50", 23))
    assertFalse(NetworkScanner.ipInCidr("192.168.1.124", "192.168.0.50", 24))
    assertTrue(NetworkScanner.ipInCidr("192.168.1.124", "192.168.1.50", 24))
  }

  @Test
  fun evaluatesAutoSwitchHysteresisBidirectionally() {
    // Disabled -> never switch
    val disabled = NetworkScanner.evaluateAutoSwitch(
      currentMode = ConnectionMode.LAN,
      autoSwitchEnabled = false,
      lanConfigured = true,
      tailscaleConfigured = true,
      wifiConnected = false,
      lanReachable = false,
      tailscaleReachable = true,
      state = AutoSwitchState(lanFailStreak = 5),
      immediateOnWifiEvent = true,
    )
    assertEquals(SwitchAction.NONE, disabled.first)

    // LAN drops once -> wait for threshold (2)
    val fail1 = NetworkScanner.evaluateAutoSwitch(
      currentMode = ConnectionMode.LAN,
      autoSwitchEnabled = true,
      lanConfigured = true,
      tailscaleConfigured = true,
      wifiConnected = true,
      lanReachable = false,
      tailscaleReachable = true,
      state = AutoSwitchState(),
      threshold = 2,
    )
    assertEquals(SwitchAction.NONE, fail1.first)
    assertEquals(1, fail1.second.lanFailStreak)

    // LAN drops twice while Tailscale unreachable -> stay on LAN
    val fail2NoTs = NetworkScanner.evaluateAutoSwitch(
      currentMode = ConnectionMode.LAN,
      autoSwitchEnabled = true,
      lanConfigured = true,
      tailscaleConfigured = true,
      wifiConnected = true,
      lanReachable = false,
      tailscaleReachable = false,
      state = fail1.second,
      threshold = 2,
    )
    assertEquals(SwitchAction.NONE, fail2NoTs.first)

    // LAN drops twice while Tailscale reachable -> switch to Tailscale
    val fail2 = NetworkScanner.evaluateAutoSwitch(
      currentMode = ConnectionMode.LAN,
      autoSwitchEnabled = true,
      lanConfigured = true,
      tailscaleConfigured = true,
      wifiConnected = true,
      lanReachable = false,
      tailscaleReachable = true,
      state = fail1.second,
      threshold = 2,
    )
    assertEquals(SwitchAction.SWITCH_TO_TAILSCALE, fail2.first)

    // Immediate switch on Wi-Fi lost
    val wifiLost = NetworkScanner.evaluateAutoSwitch(
      currentMode = ConnectionMode.LAN,
      autoSwitchEnabled = true,
      lanConfigured = true,
      tailscaleConfigured = true,
      wifiConnected = false,
      lanReachable = false,
      tailscaleReachable = true,
      state = AutoSwitchState(),
      immediateOnWifiEvent = true,
    )
    assertEquals(SwitchAction.SWITCH_TO_TAILSCALE, wifiLost.first)

    // Tailscale -> LAN requires 2 consecutive hits (or 1 on Wi-Fi available)
    val lanHit1 = NetworkScanner.evaluateAutoSwitch(
      currentMode = ConnectionMode.TAILSCALE,
      autoSwitchEnabled = true,
      lanConfigured = true,
      tailscaleConfigured = true,
      wifiConnected = true,
      lanReachable = true,
      tailscaleReachable = true,
      state = AutoSwitchState(),
      threshold = 2,
    )
    assertEquals(SwitchAction.NONE, lanHit1.first)

    val lanHit2 = NetworkScanner.evaluateAutoSwitch(
      currentMode = ConnectionMode.TAILSCALE,
      autoSwitchEnabled = true,
      lanConfigured = true,
      tailscaleConfigured = true,
      wifiConnected = true,
      lanReachable = true,
      tailscaleReachable = true,
      state = lanHit1.second,
      threshold = 2,
    )
    assertEquals(SwitchAction.SWITCH_TO_LAN, lanHit2.first)

    val wifiBack = NetworkScanner.evaluateAutoSwitch(
      currentMode = ConnectionMode.TAILSCALE,
      autoSwitchEnabled = true,
      lanConfigured = true,
      tailscaleConfigured = true,
      wifiConnected = true,
      lanReachable = true,
      tailscaleReachable = true,
      state = AutoSwitchState(),
      immediateOnWifiEvent = true,
    )
    assertEquals(SwitchAction.SWITCH_TO_LAN, wifiBack.first)
  }
}
