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
}
