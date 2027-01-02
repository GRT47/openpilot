package com.example.grtportal.data

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.os.SystemClock
import java.io.IOException
import java.net.HttpURLConnection
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.launch
import org.json.JSONObject

internal enum class CameraLens(val wire: String, val label: String) {
  ROAD("road", "일반"),
  WIDE("wide", "광각"),
  OFF("", "끔"),
}

/** Only the current joystick session can open a stream. No sid or Bearer token in URLs. */
internal class ControllerCamera(
  private val sid: String,
  private val connect: () -> HttpURLConnection,
) {
  class Unavailable(val status: Int) : IOException()

  suspend fun stream(lens: CameraLens, render: (Bitmap, Long) -> Unit) = coroutineScope {
    require(lens != CameraLens.OFF)
    val conn = connect()
    // Close the socket on cancellation, even if the reader is blocked in a partial JPEG.
    val closer = launch(Dispatchers.IO, start = CoroutineStart.UNDISPATCHED) {
      try {
        awaitCancellation()
      } finally {
        runCatching { conn.disconnect() }
      }
    }
    try {
      val payload = JSONObject().put("sid", sid).put("camera", lens.wire).toString().toByteArray()
      conn.apply {
        requestMethod = "POST"
        instanceFollowRedirects = false
        useCaches = false
        connectTimeout = 2000
        readTimeout = 3500
        doOutput = true
        setFixedLengthStreamingMode(payload.size)
        setRequestProperty("Content-Type", "application/json")
        setRequestProperty("Accept", "multipart/x-mixed-replace")
        setRequestProperty("Cache-Control", "no-store")
      }
      val output = conn.outputStream
      val start = SystemClock.elapsedRealtime()
      output.use { it.write(payload) }
      if (conn.responseCode != 200) throw Unavailable(conn.responseCode)
      if (!conn.contentType.orEmpty().startsWith("multipart/x-mixed-replace", ignoreCase = true)) {
        throw IOException("Not a camera stream")
      }
      conn.inputStream.use { input ->
        val reader = CameraFrameReader(input)
        while (true) {
          currentCoroutineContext().ensureActive()
          val frame = reader.read()
          currentCoroutineContext().ensureActive()
          // Capture time is relative to the server accepting this request. No wall-clock sync needed.
          if (!fresh(start, frame.captureMs, SystemClock.elapsedRealtime())) throw IOException("Delayed frame")
          val bytes = frame.jpeg
          val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
          BitmapFactory.decodeByteArray(bytes, 0, bytes.size, bounds)
          if (bounds.outWidth !in 1..640 || bounds.outHeight !in 1..480 || bounds.outMimeType != "image/jpeg") {
            throw IOException("Unexpected preview dimensions")
          }
          val bitmap = BitmapFactory.decodeByteArray(bytes, 0, bytes.size) ?: throw IOException("Invalid JPEG")
          currentCoroutineContext().ensureActive()
          render(bitmap, start + frame.captureMs)
        }
      }
    } finally {
      closer.cancel()
    }
  }

  companion object {
    const val MAX_AGE_MS = 600L

    fun fresh(start: Long, captureMs: Long, now: Long): Boolean {
      val elapsed = now - start
      return captureMs in 0L..elapsed && elapsed - captureMs <= MAX_AGE_MS
    }
  }
}
