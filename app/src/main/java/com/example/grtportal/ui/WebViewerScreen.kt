package com.example.grtportal.ui

import android.annotation.SuppressLint
import android.content.ActivityNotFoundException
import android.content.Intent
import android.graphics.Bitmap
import android.net.Uri
import android.util.Log
import android.view.ViewGroup
import android.webkit.ConsoleMessage
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.systemBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Icon
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.toArgb
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import com.example.grtportal.R
import com.example.grtportal.data.NetworkScanner
import com.example.grtportal.theme.CwAccent
import com.example.grtportal.theme.CwAccentFg
import com.example.grtportal.theme.CwBorderDefault
import com.example.grtportal.theme.CwBorderSubtle
import com.example.grtportal.theme.CwCanvas
import com.example.grtportal.theme.CwFg
import com.example.grtportal.theme.CwGreen
import com.example.grtportal.theme.CwInset
import com.example.grtportal.theme.CwMuted
import com.example.grtportal.theme.CwOnAccent
import com.example.grtportal.theme.CwRaised
import com.example.grtportal.theme.CwSubtle
import com.example.grtportal.theme.CwSurface

@SuppressLint("SetJavaScriptEnabled")
@Composable
fun WebViewerScreen(
  ip: String,
  port: Int,
  hasPort7000: Boolean,
  hasPort7001: Boolean,
  onSelectPort: (Int) -> Unit,
  onBackToScanner: () -> Unit,
) {
  val context = LocalContext.current
  val targetUrl = remember(ip, port) { NetworkScanner.urlFor(ip, port) }

  var currentUrl by remember(targetUrl) { mutableStateOf(targetUrl) }
  var progress by remember { mutableIntStateOf(0) }
  var errorText by remember(targetUrl) { mutableStateOf<String?>(null) }
  var webViewRef by remember { mutableStateOf<WebView?>(null) }

  fun openExternal(url: String) {
    try {
      context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
    } catch (_: ActivityNotFoundException) {
    }
  }

  BackHandler {
    val wv = webViewRef
    if (wv != null && wv.canGoBack()) {
      wv.goBack()
    } else {
      onBackToScanner()
    }
  }

  DisposableEffect(Unit) {
    onDispose {
      webViewRef?.apply {
        stopLoading()
        destroy()
      }
      webViewRef = null
    }
  }

  LaunchedEffect(targetUrl, webViewRef) {
    val wv = webViewRef ?: return@LaunchedEffect
    errorText = null
    currentUrl = targetUrl
    if (wv.url != targetUrl) {
      wv.loadUrl(targetUrl)
    }
  }

  Column(
    modifier = Modifier
      .fillMaxSize()
      .background(CwCanvas)
      .systemBarsPadding(),
  ) {
    // Compact dark navigation bar with 7000 / 7001 instant switch
    Row(
      modifier = Modifier
        .fillMaxWidth()
        .height(50.dp)
        .background(CwSurface)
        .padding(horizontal = 8.dp),
      verticalAlignment = Alignment.CenterVertically,
      horizontalArrangement = Arrangement.spacedBy(6.dp),
    ) {
      TopIconButton(
        iconRes = R.drawable.ic_back,
        contentDescription = "기기 목록으로",
        onClick = onBackToScanner,
      )

      Column(
        modifier = Modifier.weight(1f),
        verticalArrangement = Arrangement.Center,
      ) {
        Text(
          text = ip,
          color = CwFg,
          fontSize = 12.5.sp,
          fontFamily = FontFamily.Monospace,
          fontWeight = FontWeight.SemiBold,
          maxLines = 1,
          overflow = TextOverflow.Ellipsis,
        )
        Text(
          text = if (port == NetworkScanner.PORT_GRT_CONFIG) "grt_config" else "Carrot Web",
          color = CwSubtle,
          fontSize = 10.5.sp,
          maxLines = 1,
        )
      }

      // Segmented 7000 / 7001 switcher
      Row(
        modifier = Modifier
          .clip(RoundedCornerShape(9.dp))
          .background(CwInset)
          .border(1.dp, CwBorderSubtle, RoundedCornerShape(9.dp))
          .padding(2.dp),
        horizontalArrangement = Arrangement.spacedBy(2.dp),
      ) {
        PortSwitchChip(
          label = "7000",
          selected = port == NetworkScanner.PORT_CARROT_WEB,
          detected = hasPort7000,
          onClick = { onSelectPort(NetworkScanner.PORT_CARROT_WEB) },
        )
        PortSwitchChip(
          label = "7001",
          selected = port == NetworkScanner.PORT_GRT_CONFIG,
          detected = hasPort7001,
          onClick = { onSelectPort(NetworkScanner.PORT_GRT_CONFIG) },
        )
      }

      TopIconButton(
        iconRes = R.drawable.ic_refresh,
        contentDescription = "새로고침",
        onClick = {
          errorText = null
          webViewRef?.reload()
        },
      )

      TopIconButton(
        iconRes = R.drawable.ic_open_external,
        contentDescription = "외부 브라우저로 열기",
        onClick = { openExternal(currentUrl) },
      )
    }

    if (progress in 1..99) {
      LinearProgressIndicator(
        progress = { progress / 100f },
        modifier = Modifier
          .fillMaxWidth()
          .height(2.5.dp),
        color = CwAccent,
        trackColor = CwBorderSubtle,
      )
    } else {
      Box(
        modifier = Modifier
          .fillMaxWidth()
          .height(1.dp)
          .background(CwBorderSubtle),
      )
    }

    Box(modifier = Modifier.fillMaxSize().weight(1f)) {
      AndroidView(
        modifier = Modifier.fillMaxSize(),
        factory = { ctx ->
          WebView.setWebContentsDebuggingEnabled(true)
          WebView(ctx).apply {
            layoutParams = ViewGroup.LayoutParams(
              ViewGroup.LayoutParams.MATCH_PARENT,
              ViewGroup.LayoutParams.MATCH_PARENT,
            )
            setBackgroundColor(CwCanvas.toArgb())
            settings.apply {
              javaScriptEnabled = true
              domStorageEnabled = true
              useWideViewPort = false
              loadWithOverviewMode = false
              setSupportZoom(true)
              builtInZoomControls = true
              displayZoomControls = false
              mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
              cacheMode = WebSettings.LOAD_DEFAULT
              mediaPlaybackRequiresUserGesture = false
            }
            setDownloadListener { url, _, _, _, _ ->
              openExternal(url)
            }
            webChromeClient = object : WebChromeClient() {
              override fun onProgressChanged(view: WebView?, newProgress: Int) {
                progress = newProgress
              }

              override fun onConsoleMessage(consoleMessage: ConsoleMessage?): Boolean {
                if (consoleMessage != null) {
                  val tag = "GRTWebView"
                  val msg = "[${consoleMessage.messageLevel()}] ${consoleMessage.message()} (${consoleMessage.sourceId()}:${consoleMessage.lineNumber()})"
                  when (consoleMessage.messageLevel()) {
                    ConsoleMessage.MessageLevel.ERROR -> Log.e(tag, msg)
                    ConsoleMessage.MessageLevel.WARNING -> Log.w(tag, msg)
                    else -> Log.d(tag, msg)
                  }
                }
                return super.onConsoleMessage(consoleMessage)
              }
            }
            webViewClient = object : WebViewClient() {
              override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                val uri = request?.url ?: return false
                val scheme = uri.scheme?.lowercase() ?: return false
                if (scheme != "http" && scheme != "https") {
                  openExternal(uri.toString())
                  return true
                }
                val host = uri.host ?: return false
                if (host == ip) {
                  val p = if (uri.port > 0) uri.port else 80
                  if (p == NetworkScanner.PORT_CARROT_WEB || p == NetworkScanner.PORT_GRT_CONFIG) {
                    if (p != port) onSelectPort(p)
                  }
                  return false
                }
                openExternal(uri.toString())
                return true
              }

              override fun onPageStarted(view: WebView?, url: String?, favicon: Bitmap?) {
                if (!url.isNullOrBlank()) currentUrl = url
                errorText = null
              }

              override fun onPageFinished(view: WebView?, url: String?) {
                if (!url.isNullOrBlank()) currentUrl = url
              }

              override fun onReceivedError(
                view: WebView?,
                request: WebResourceRequest?,
                error: WebResourceError?,
              ) {
                if (request?.isForMainFrame == true) {
                  val code = error?.errorCode ?: 0
                  if (code != ERROR_UNKNOWN) {
                    errorText = "${error?.description ?: "연결 실패"} ($code)"
                  }
                }
              }
            }
            webViewRef = this
          }
        },
      )

      if (errorText != null) {
        Box(
          modifier = Modifier
            .fillMaxSize()
            .background(CwCanvas.copy(alpha = 0.96f))
            .padding(24.dp),
          contentAlignment = Alignment.Center,
        ) {
          Column(
            modifier = Modifier
              .fillMaxWidth()
              .clip(RoundedCornerShape(14.dp))
              .background(CwSurface)
              .border(1.dp, CwBorderDefault, RoundedCornerShape(14.dp))
              .padding(20.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(12.dp),
          ) {
            Text(
              text = "페이지에 연결할 수 없습니다",
              color = CwFg,
              fontSize = 16.sp,
              fontWeight = FontWeight.Bold,
            )
            Text(
              text = "$targetUrl\n${errorText ?: ""}",
              color = CwMuted,
              fontSize = 12.5.sp,
              fontFamily = FontFamily.Monospace,
              lineHeight = 18.sp,
            )
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
              Button(
                onClick = {
                  errorText = null
                  webViewRef?.loadUrl(targetUrl)
                },
                colors = ButtonDefaults.buttonColors(containerColor = CwAccent, contentColor = CwOnAccent),
                shape = RoundedCornerShape(10.dp),
              ) {
                Text("다시 시도", fontWeight = FontWeight.Bold)
              }
              OutlinedButton(
                onClick = { openExternal(targetUrl) },
                border = BorderStroke(1.dp, CwBorderDefault),
                colors = ButtonDefaults.outlinedButtonColors(containerColor = CwRaised, contentColor = CwFg),
                shape = RoundedCornerShape(10.dp),
              ) {
                Text("외부 브라우저")
              }
            }
            OutlinedButton(
              onClick = onBackToScanner,
              border = BorderStroke(1.dp, CwBorderSubtle),
              colors = ButtonDefaults.outlinedButtonColors(contentColor = CwAccentFg),
              shape = RoundedCornerShape(10.dp),
            ) {
              Text("기기 목록으로 돌아가기")
            }
          }
        }
      }
    }
  }
}

@Composable
private fun TopIconButton(
  iconRes: Int,
  contentDescription: String,
  onClick: () -> Unit,
) {
  Box(
    modifier = Modifier
      .size(36.dp)
      .clip(RoundedCornerShape(9.dp))
      .clickable(onClick = onClick),
    contentAlignment = Alignment.Center,
  ) {
    Icon(
      painter = painterResource(iconRes),
      contentDescription = contentDescription,
      tint = CwFg,
      modifier = Modifier.size(19.dp),
    )
  }
}

@Composable
private fun PortSwitchChip(
  label: String,
  selected: Boolean,
  detected: Boolean,
  onClick: () -> Unit,
) {
  Row(
    modifier = Modifier
      .clip(RoundedCornerShape(7.dp))
      .background(if (selected) CwRaised else CwInset)
      .border(
        1.dp,
        if (selected) CwAccent else CwInset,
        RoundedCornerShape(7.dp),
      )
      .clickable(onClick = onClick)
      .padding(horizontal = 8.dp, vertical = 5.dp),
    verticalAlignment = Alignment.CenterVertically,
    horizontalArrangement = Arrangement.spacedBy(4.dp),
  ) {
    Box(
      modifier = Modifier
        .size(5.dp)
        .clip(RoundedCornerShape(99.dp))
        .background(if (detected) CwGreen else CwSubtle.copy(alpha = 0.4f)),
    )
    Text(
      text = label,
      color = if (selected) CwFg else CwSubtle,
      fontSize = 11.5.sp,
      fontFamily = FontFamily.Monospace,
      fontWeight = if (selected) FontWeight.Bold else FontWeight.Medium,
    )
  }
}
