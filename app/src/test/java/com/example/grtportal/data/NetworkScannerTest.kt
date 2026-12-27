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
}
