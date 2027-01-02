package com.example.grtportal.data

import java.io.ByteArrayInputStream
import java.io.IOException
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test

class CameraFrameReaderTest {
  private val start = byteArrayOf(0xff.toByte(), 0xd8.toByte())
  private val end = byteArrayOf(0xff.toByte(), 0xd9.toByte())
  private val jpeg = start + byteArrayOf(0, 42, 13, 10) + end

  private fun headers(size: Int, ms: Long) =
    listOf("Content-Type: image/jpeg", "Content-Length: $size", "X-Capture-Ms: $ms")

  private fun part(
    bytes: ByteArray = jpeg,
    ms: Long = 123L,
    fields: List<String> = headers(bytes.size, ms),
    boundary: String = "--grtframe",
  ): ByteArray {
    val head = (listOf(boundary) + fields).joinToString("\r\n", postfix = "\r\n\r\n")
    return head.toByteArray() + bytes + "\r\n".toByteArray()
  }

  private fun reject(wire: ByteArray, message: String) {
    assertThrows(message, IOException::class.java) { CameraFrameReader(wire.inputStream()).read() }
  }

  @Test fun readsConsecutiveFramesAcrossShortReadsUsingDeclaredLengths() {
    val second = start + "\r\n--grtframe\r\n".toByteArray() + end
    val wire = part(ms = 0) + part(second, ms = 1)
    val stream = object : ByteArrayInputStream(wire) {
      override fun read(b: ByteArray, off: Int, len: Int) = super.read(b, off, minOf(len, 3))
    }
    val reader = CameraFrameReader(stream)
    val firstFrame = reader.read()
    val secondFrame = reader.read()
    assertEquals(0L, firstFrame.captureMs)
    assertArrayEquals(jpeg, firstFrame.jpeg)
    assertEquals(1L, secondFrame.captureMs)
    assertArrayEquals(second, secondFrame.jpeg)
  }

  @Test fun acceptsMixedCaseHeaderNamesAndLongTimestamps() {
    val fields = listOf("content-TYPE: image/jpeg", "CONTENT-length: ${jpeg.size}", "x-capture-ms: 3000000000")
    val frame = CameraFrameReader(part(fields = fields).inputStream()).read()
    assertEquals(3_000_000_000L, frame.captureMs)
    assertArrayEquals(jpeg, frame.jpeg)
  }

  @Test fun rejectsMissingAndDuplicateFieldsRegardlessOfCase() {
    val fields = headers(jpeg.size, 123)
    for (field in fields) {
      reject(part(fields = fields - field), "Missing $field")
      reject(part(fields = fields + field.lowercase()), "Duplicate $field")
    }
  }

  @Test fun rejectsWrongBoundaryAndInvalidFields() {
    reject(part(boundary = "--grtframeX"), "Wrong multipart boundary")
    val fields = headers(jpeg.size, 123)
    for ((index, replacement) in listOf(
      0 to "Content-Type: image/png",
      1 to "Content-Length ${jpeg.size}",
      1 to "Content-Length: -1",
      1 to "Content-Length: 0",
      1 to "Content-Length: 8.0",
      1 to "Content-Length: 4294967304",
      2 to "X-Capture-Ms: -1",
      2 to "X-Capture-Ms: NaN",
      2 to "X-Capture-Ms: 9223372036854775808",
      2 to "X-Capture-Ms:".padEnd(254) + "123",
    )) {
      reject(part(fields = fields.toMutableList().apply { set(index, replacement) }), replacement)
    }
  }

  @Test fun rejectsRepeatedAndDecreasingCaptureTimes() {
    for (next in listOf(123L, 122L)) {
      val reader = CameraFrameReader((part() + part(ms = next)).inputStream())
      assertEquals(123L, reader.read().captureMs)
      assertThrows(IOException::class.java) { reader.read() }
    }
  }

  @Test fun enforcesFrameSizeLimitEvenWhenTheCompletePayloadIsPresent() {
    fun payload(size: Int) = start + ByteArray(size - start.size - end.size) + end
    val limit = 384 * 1024
    val atLimit = payload(limit)
    val frame = CameraFrameReader(part(atLimit).inputStream()).read()
    assertArrayEquals(atLimit, frame.jpeg)
    reject(part(payload(limit + 1)), "One byte over limit")
  }

  @Test fun rejectsCorruptJpegMarkers() {
    for (index in listOf(0, 1, jpeg.lastIndex - 1, jpeg.lastIndex)) {
      reject(part(jpeg.copyOf().apply { this[index] = 0 }), "Corrupt marker at byte $index")
    }
  }

  @Test fun rejectsTruncatedBoundaryHeadersAndPayload() {
    val wire = part()
    for (length in 0 until wire.size - 2) {
      reject(wire.copyOf(length), "Truncated at byte $length")
    }
  }
}

class CameraFreshnessTest {
  @Test fun allowsOnlyFramesWithinThePreviewTimeWindow() {
    assertEquals(true, ControllerCamera.fresh(1000L, 240L, 1400L))
    assertEquals(true, ControllerCamera.fresh(1000L, 200L, 1800L))
    assertEquals(false, ControllerCamera.fresh(1000L, 200L, 1801L))
    assertEquals(false, ControllerCamera.fresh(1000L, 500L, 1400L))
    assertEquals(false, ControllerCamera.fresh(1000L, Long.MAX_VALUE, 2400L))
    assertEquals(false, ControllerCamera.fresh(1000L, -1L, 1100L))
  }
}
