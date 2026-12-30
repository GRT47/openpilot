package com.example.grtportal.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test

class PairingClientTest {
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
