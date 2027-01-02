package com.example.grtportal.data

import java.io.DataInputStream
import java.io.IOException
import java.io.InputStream

internal class CameraFrame(val captureMs: Long, val jpeg: ByteArray)

/** Bounded reader for the length-delimited MJPEG feed. JPEG data can contain arbitrary delimiters. */
internal class CameraFrameReader(input: InputStream) {
  private val stream = DataInputStream(input.buffered())
  private var previous = -1L

  private fun line(): String {
    val result = StringBuilder()
    while (true) {
      val ch = stream.readUnsignedByte()
      if (ch == 13 && stream.readUnsignedByte() == 10) return result.toString()
      if (ch !in 32..126 || result.length >= 256) throw IOException("Invalid MJPEG header")
      result.append(ch.toChar())
    }
  }

  fun read(): CameraFrame {
    if (line() != "--grtframe") throw IOException("Invalid frame boundary")
    val headers = mutableMapOf<String, String>()
    while (true) {
      val field = line()
      if (field.isEmpty()) break
      val split = field.indexOf(':')
      if (split < 1 || headers.size >= 8) throw IOException("Invalid header")
      val key = field.substring(0, split).trim().lowercase()
      if (headers.put(key, field.substring(split + 1).trim()) != null) throw IOException("Duplicate header")
    }
    val count = headers["content-length"]?.toIntOrNull() ?: 0
    val capture = headers["x-capture-ms"]?.toLongOrNull() ?: -1L
    if (headers["content-type"] != "image/jpeg" || count !in 4..384 * 1024 || capture <= previous) {
      throw IOException("Invalid frame metadata")
    }
    val jpeg = ByteArray(count)
    stream.readFully(jpeg)
    if (jpeg[0] != 0xff.toByte() || jpeg[1] != 0xd8.toByte() ||
        jpeg[count - 2] != 0xff.toByte() || jpeg[count - 1] != 0xd9.toByte() || line().isNotEmpty()) {
      throw IOException("Truncated JPEG")
    }
    previous = capture
    return CameraFrame(capture, jpeg)
  }
}
