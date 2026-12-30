package com.example.grtportal.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test

class PairingClientTest {
  @Test
  fun parsesValidCompactV2PairingPayload() {
    val v2 = "2:C0A8017C:COMMA-41A910B8.TAILBF3C2:AB12CD34"
    val p = PairingClient.parsePairingPayload(v2)
    assertNotNull(p)
    assertEquals(2, p!!.version)
    assertEquals("AB12CD34", p.code)
    assertEquals("192.168.1.124", p.lanIp)
    assertEquals("", p.tsIp)
    assertEquals("comma-41a910b8.tailbf3c2.ts.net", p.tsDns)

    val dnsOnly = PairingClient.parsePairingPayload("2:00000000:COMMA-41A910B8.TAILBF3C2:ab12cd34")
    assertNotNull(dnsOnly)
    assertEquals("", dnsOnly!!.lanIp)
    assertEquals("comma-41a910b8.tailbf3c2.ts.net", dnsOnly.tsDns)
    assertEquals("AB12CD34", dnsOnly.code)
  }

  @Test
  fun parsesValidCompactPairingPayload() {
    val compact = "1C0A8017C64457B26D9ZEXX8N"
    val p = PairingClient.parsePairingPayload(compact)
    assertNotNull(p)
    assertEquals(1, p!!.version)
    assertEquals("D9ZEXX8N", p.code)
    assertEquals("192.168.1.124", p.lanIp)
    assertEquals("100.69.123.38", p.tsIp)
    assertEquals("", p.tsDns)

    val tsOnly = PairingClient.parsePairingPayload("10000000064457B26ab12cd34")
    assertNotNull(tsOnly)
    assertEquals("", tsOnly!!.lanIp)
    assertEquals("100.69.123.38", tsOnly.tsIp)
    assertEquals("AB12CD34", tsOnly.code)

    assertNull(PairingClient.parsePairingPayload("10000000000000000AB12CD34"))
    assertNull(PairingClient.parsePairingPayload("1C0A8017C64457B26AB12"))
  }

  @Test
  fun buildsManualPairingPayload() {
    assertEquals("AB12CD34", PairingClient.normalizeManualCode(" ab12-cd34 "))
    assertEquals("", PairingClient.normalizeManualCode("AB12"))
    val p = PairingClient.buildManualCodePayload(
      rawCode = "ab12-cd34",
      lanCandidates = listOf("192.168.1.124"),
      tailscaleHost = "100.69.123.38",
    )
    assertNotNull(p)
    assertEquals("AB12CD34", p!!.code)
    assertEquals("192.168.1.124", p.lanIp)
    assertEquals("100.69.123.38", p.tsIp)
    assertNull(PairingClient.buildManualCodePayload("AB12-CD34", emptyList(), ""))
  }

  @Test
  fun parsesValidPairingPayload() {
    val raw = """{"v":1,"p":"AbCdEfGhIjKlMnOpQrStUvWx1234","lan":"192.168.1.124","ts":"100.69.123.38","dns":"comma-41a910b8.tailbf3c2.ts.net"}"""
    val p = PairingClient.parsePairingPayload(raw)
    assertNotNull(p)
    assertEquals(1, p!!.version)
    assertEquals("AbCdEfGhIjKlMnOpQrStUvWx1234", p.code)
    assertEquals("192.168.1.124", p.lanIp)
    assertEquals("100.69.123.38", p.tsIp)
    assertEquals("comma-41a910b8.tailbf3c2.ts.net", p.tsDns)
  }

  @Test
  fun rejectsMalformedOrWrongVersionPayloads() {
    assertNull(PairingClient.parsePairingPayload("http://192.168.1.124:7000/"))
    assertNull(PairingClient.parsePairingPayload("""{"v":2,"p":"AbCdEfGhIjKlMnOpQrStUvWx1234","ts":"100.69.123.38"}"""))
    assertNull(PairingClient.parsePairingPayload("""{"v":1,"p":"short","ts":"100.69.123.38"}"""))
    assertNull(PairingClient.parsePairingPayload("""{"v":1,"p":"AbCdEfGhIjKlMnOpQrStUvWx1234"}"""))
  }

  @Test
  fun buildsOrderedExchangeCandidates() {
    val payload = PairingPayload(
      version = 1,
      code = "AbCdEfGhIjKlMnOpQrStUvWx1234",
      lanIp = "192.168.1.124",
      tsIp = "100.69.123.38",
      tsDns = "comma-41a910b8.tailbf3c2.ts.net",
    )
    val lanFirst = PairingClient.buildExchangeCandidates(payload, tryLan = true)
    assertEquals(
      listOf(
        ConnectionMode.LAN to "http://192.168.1.124:7001/api/pairing/exchange",
        ConnectionMode.TAILSCALE to "http://100.69.123.38:7001/api/pairing/exchange",
        ConnectionMode.TAILSCALE to "https://comma-41a910b8.tailbf3c2.ts.net/api/pairing/exchange",
      ),
      lanFirst,
    )

    val tsFirst = PairingClient.buildExchangeCandidates(payload, tryLan = false)
    assertEquals(
      listOf(
        ConnectionMode.TAILSCALE to "http://100.69.123.38:7001/api/pairing/exchange",
        ConnectionMode.TAILSCALE to "https://comma-41a910b8.tailbf3c2.ts.net/api/pairing/exchange",
        ConnectionMode.LAN to "http://192.168.1.124:7001/api/pairing/exchange",
      ),
      tsFirst,
    )
  }

  @Test
  fun parsesEscapedJsonStrings() {
    val json = """{"ok":true,"api_key":"abc\"def\\ghi","lan_ip":"192.168.1.124"}"""
    assertEquals("abc\"def\\ghi", PairingClient.extractJsonString(json, "api_key"))
    assertEquals("\"hello\\\"world\"", PairingClient.escapeJsonString("hello\"world"))
  }
}
