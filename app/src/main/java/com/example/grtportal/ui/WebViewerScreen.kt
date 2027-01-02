package com.example.grtportal.ui

import android.annotation.SuppressLint
import android.content.ActivityNotFoundException
import android.content.Intent
import android.graphics.Bitmap
import android.net.Uri
import android.util.Log
import android.view.ViewGroup
import android.webkit.ConsoleMessage
import android.webkit.CookieManager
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
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Icon
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Surface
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
import com.example.grtportal.data.ConnectionMode
import com.example.grtportal.data.NetworkScanner
import com.example.grtportal.data.PairingClient
import com.example.grtportal.theme.CwAccent
import com.example.grtportal.theme.CwAccentFg
import com.example.grtportal.theme.CwBlue
import com.example.grtportal.theme.CwBlueSoft
import com.example.grtportal.theme.CwBorderDefault
import com.example.grtportal.theme.CwBorderSubtle
import com.example.grtportal.theme.CwCanvas
import com.example.grtportal.theme.CwFg
import com.example.grtportal.theme.CwGreen
import com.example.grtportal.theme.CwGreenSoft
import com.example.grtportal.theme.CwInset
import com.example.grtportal.theme.CwMuted
import com.example.grtportal.theme.CwOnAccent
import com.example.grtportal.theme.CwRaised
import com.example.grtportal.theme.CwSubtle
import com.example.grtportal.theme.CwSurface
import org.json.JSONObject

@SuppressLint("SetJavaScriptEnabled")
@Composable
fun WebViewerScreen(
  mode: ConnectionMode,
  displayHost: String,
  targetUrl: String,
  lanIp: String?,
  tailscaleHost: String,
  tailscaleApiKey: String,
  canSwitchToOtherMode: Boolean,
  port: Int,
  hasPort7000: Boolean,
  hasPort7001: Boolean,
  autoSwitchEnabled: Boolean,
  switchNotice: String?,
  onUrlChanged: (String) -> Unit,
  onSelectPort: (Int) -> Unit,
  onSwitchMode: (ConnectionMode, String?) -> Unit,
  onDismissNotice: () -> Unit,
  onOpenController: () -> Unit,
  onBackToScanner: () -> Unit,
) {
  val context = LocalContext.current

  var currentUrl by remember(targetUrl) { mutableStateOf(targetUrl) }
  var progress by remember { mutableIntStateOf(0) }
  var errorText by remember(targetUrl) { mutableStateOf<String?>(null) }
  var webViewRef by remember { mutableStateOf<WebView?>(null) }
  val reloadedForKey = remember { mutableStateOf("") }

  val cleanTsHost = remember(tailscaleHost) { NetworkScanner.normalizeTailscaleHost(tailscaleHost) }
  val otherMode = if (mode == ConnectionMode.LAN) ConnectionMode.TAILSCALE else ConnectionMode.LAN

  fun shouldInjectApiKey(url: String?): Boolean {
    if (mode != ConnectionMode.TAILSCALE || port != NetworkScanner.PORT_GRT_CONFIG) return false
    if (tailscaleApiKey.isBlank() || cleanTsHost.isEmpty() || url.isNullOrBlank()) return false
    val uri = runCatching { Uri.parse(url) }.getOrNull() ?: return false
    val host = uri.host?.lowercase() ?: return false
    if (host != cleanTsHost) return false
    val uriPort = uri.port
    return uriPort == -1 || uriPort == NetworkScanner.PORT_GRT_CONFIG
  }

  fun injectKeyScript(key: String): String {
    val quoted = JSONObject.quote(key.trim())
    return "(function(){try{var k='grt_api_key',v=$quoted,prev=localStorage.getItem(k)||'';if(prev!==v){localStorage.setItem(k,v);return 'CHANGED';}return 'SAME';}catch(e){return 'ERR';}})();"
  }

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

  LaunchedEffect(targetUrl, webViewRef, mode, port, cleanTsHost, tailscaleApiKey) {
    val wv = webViewRef ?: return@LaunchedEffect
    errorText = null
    currentUrl = targetUrl
    onUrlChanged(targetUrl)
    val needFunnelCookie = mode == ConnectionMode.TAILSCALE &&
      port == NetworkScanner.PORT_CARROT_WEB &&
      NetworkScanner.isFunnelDomain(cleanTsHost) &&
      tailscaleApiKey.isNotBlank()
    if (needFunnelCookie) {
      val cookie = PairingClient.establishFunnelWebSession(cleanTsHost, tailscaleApiKey)
      if (cookie != null) {
        val cm = CookieManager.getInstance()
        cm.setAcceptCookie(true)
        cm.setCookie("https://$cleanTsHost:${NetworkScanner.FUNNEL_CARROT_WEB_PORT}", cookie)
        cm.flush()
      } else {
        errorText = "Carrot Web 원격 인증 세션 생성에 실패했습니다. API 키와 인터넷 연결을 확인해 주세요."
        return@LaunchedEffect
      }
    }
    if (wv.url != targetUrl) {
      wv.loadUrl(targetUrl)
    }
  }

  // Keep dynamic state visible to WebViewClient callbacks created once in factory
  val latestMode = remember { mutableStateOf(mode) }
  val latestLanIp = remember { mutableStateOf(lanIp) }
  val latestTsHost = remember { mutableStateOf(cleanTsHost) }
  val latestApiKey = remember { mutableStateOf(tailscaleApiKey) }
  val latestPort = remember { mutableStateOf(port) }
  val latestOnSelectPort = remember { mutableStateOf(onSelectPort) }
  val latestOnUrlChanged = remember { mutableStateOf(onUrlChanged) }

  latestMode.value = mode
  latestLanIp.value = lanIp
  latestTsHost.value = cleanTsHost
  latestApiKey.value = tailscaleApiKey
  latestPort.value = port
  latestOnSelectPort.value = onSelectPort
  latestOnUrlChanged.value = onUrlChanged

  Column(
    modifier = Modifier
      .fillMaxSize()
      .background(CwCanvas)
      .systemBarsPadding(),
  ) {
    // Compact dark navigation bar with mode pill + 7000 / 7001 instant switch
    Row(
      modifier = Modifier
        .fillMaxWidth()
        .height(52.dp)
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
        Row(
          verticalAlignment = Alignment.CenterVertically,
          horizontalArrangement = Arrangement.spacedBy(5.dp),
        ) {
          ModeBadgePill(
            mode = mode,
            clickable = canSwitchToOtherMode,
            onClick = { onSwitchMode(otherMode, currentUrl) },
          )
          Text(
            text = displayHost,
            color = CwFg,
            fontSize = 11.5.sp,
            fontFamily = FontFamily.Monospace,
            fontWeight = FontWeight.SemiBold,
            maxLines = 1,
            overflow = TextOverflow.Ellipsis,
          )
        }
        Text(
          text = buildString {
            append(if (port == NetworkScanner.PORT_GRT_CONFIG) "grt_config" else "Carrot Web")
            if (autoSwitchEnabled && canSwitchToOtherMode) append(" · 자동 전환")
          },
          color = CwSubtle,
          fontSize = 10.sp,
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

      Box(
        modifier = Modifier
          .height(34.dp)
          .clip(RoundedCornerShape(9.dp))
          .background(CwGreenSoft)
          .border(1.dp, CwGreen.copy(alpha = 0.45f), RoundedCornerShape(9.dp))
          .clickable(onClick = onOpenController)
          .padding(horizontal = 8.dp),
        contentAlignment = Alignment.Center,
      ) {
        Text(
          text = "패드",
          color = CwGreen,
          fontSize = 11.5.sp,
          fontWeight = FontWeight.Bold,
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

    if (switchNotice != null) {
      Row(
        modifier = Modifier
          .fillMaxWidth()
          .background(if (mode == ConnectionMode.LAN) CwGreenSoft else CwBlueSoft)
          .border(1.dp, if (mode == ConnectionMode.LAN) CwGreen.copy(alpha = 0.35f) else CwBlue.copy(alpha = 0.35f))
          .clickable { onDismissNotice() }
          .padding(horizontal = 12.dp, vertical = 6.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.SpaceBetween,
      ) {
        Text(
          text = switchNotice,
          color = if (mode == ConnectionMode.LAN) CwGreen else CwBlue,
          fontSize = 11.5.sp,
          fontWeight = FontWeight.SemiBold,
          maxLines = 1,
          overflow = TextOverflow.Ellipsis,
          modifier = Modifier.weight(1f),
        )
        Text(
          text = "닫기",
          color = CwSubtle,
          fontSize = 10.5.sp,
          modifier = Modifier.padding(start = 8.dp),
        )
      }
    }

    if (progress in 1..99) {
      LinearProgressIndicator(
        progress = { progress / 100f },
        modifier = Modifier
          .fillMaxWidth()
          .height(2.5.dp),
        color = if (mode == ConnectionMode.TAILSCALE) CwBlue else CwAccent,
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
                val host = uri.host?.lowercase() ?: return false
                val allowedLan = latestLanIp.value?.lowercase()
                val allowedTs = latestTsHost.value
                val matchesLan = !allowedLan.isNullOrBlank() && host == allowedLan
                val matchesTs = allowedTs.isNotEmpty() && host == allowedTs
                if (matchesLan || matchesTs) {
                  val p = when {
                    uri.port == NetworkScanner.FUNNEL_CARROT_WEB_PORT && matchesTs && NetworkScanner.isFunnelDomain(allowedTs) -> NetworkScanner.PORT_CARROT_WEB
                    uri.port > 0 -> uri.port
                    scheme == "https" && matchesTs && NetworkScanner.isFunnelDomain(allowedTs) -> NetworkScanner.PORT_GRT_CONFIG
                    else -> 80
                  }
                  if (p == NetworkScanner.PORT_CARROT_WEB || p == NetworkScanner.PORT_GRT_CONFIG) {
                    if (p != latestPort.value) latestOnSelectPort.value(p)
                  }
                  return false
                }
                openExternal(uri.toString())
                return true
              }

              override fun onPageStarted(view: WebView?, url: String?, favicon: Bitmap?) {
                if (!url.isNullOrBlank()) {
                  currentUrl = url
                  latestOnUrlChanged.value(url)
                }
                errorText = null
                if (view != null && latestMode.value == ConnectionMode.TAILSCALE &&
                  latestPort.value == NetworkScanner.PORT_GRT_CONFIG &&
                  latestApiKey.value.isNotBlank() &&
                  !url.isNullOrBlank()
                ) {
                  val uri = runCatching { Uri.parse(url) }.getOrNull()
                  val host = uri?.host?.lowercase() ?: ""
                  if (host == latestTsHost.value && (uri?.port == -1 || uri?.port == NetworkScanner.PORT_GRT_CONFIG)) {
                    view.evaluateJavascript(injectKeyScript(latestApiKey.value), null)
                  }
                }
              }

              override fun onPageFinished(view: WebView?, url: String?) {
                if (!url.isNullOrBlank()) {
                  currentUrl = url
                  latestOnUrlChanged.value(url)
                }
                if (view != null && latestMode.value == ConnectionMode.TAILSCALE &&
                  latestPort.value == NetworkScanner.PORT_GRT_CONFIG &&
                  latestApiKey.value.isNotBlank() &&
                  !url.isNullOrBlank()
                ) {
                  val uri = runCatching { Uri.parse(url) }.getOrNull()
                  val host = uri?.host?.lowercase() ?: ""
                  val portOk = uri?.port == -1 || uri?.port == NetworkScanner.PORT_GRT_CONFIG
                  if (host == latestTsHost.value && portOk) {
                    val keyToken = "${uri.scheme}://$host:${uri.port}|${latestApiKey.value.hashCode()}"
                    view.evaluateJavascript(injectKeyScript(latestApiKey.value)) { res ->
                      if (res?.contains("CHANGED") == true && reloadedForKey.value != keyToken) {
                        reloadedForKey.value = keyToken
                        view.reload()
                      }
                    }
                  }
                }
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
            if (mode == ConnectionMode.TAILSCALE && port == NetworkScanner.PORT_CARROT_WEB) {
              Text(
                text = if (NetworkScanner.isFunnelDomain(cleanTsHost)) {
                  "Funnel 원격 접속(:8443)은 7001 API 키 인증이 필요합니다. QR로 다시 연결하거나 API 키를 확인해 주세요."
                } else {
                  "Tailscale IP(:7000) 접속은 휴대폰의 Tailscale 앱이 켜져 있어야 합니다. 앱 없이 접속하려면 *.ts.net 도메인을 사용하세요."
                },
                color = CwSubtle,
                fontSize = 11.5.sp,
                lineHeight = 16.sp,
              )
            }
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
              if (canSwitchToOtherMode) {
                OutlinedButton(
                  onClick = { onSwitchMode(otherMode, currentUrl) },
                  border = BorderStroke(1.dp, if (otherMode == ConnectionMode.TAILSCALE) CwBlue.copy(alpha = 0.6f) else CwGreen.copy(alpha = 0.6f)),
                  colors = ButtonDefaults.outlinedButtonColors(
                    containerColor = if (otherMode == ConnectionMode.TAILSCALE) CwBlueSoft else CwGreenSoft,
                    contentColor = if (otherMode == ConnectionMode.TAILSCALE) CwBlue else CwGreen,
                  ),
                  shape = RoundedCornerShape(10.dp),
                ) {
                  Text(if (otherMode == ConnectionMode.TAILSCALE) "Tailscale 전환" else "내부망 전환", fontWeight = FontWeight.SemiBold)
                }
              }
            }
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
              OutlinedButton(
                onClick = { openExternal(targetUrl) },
                border = BorderStroke(1.dp, CwBorderDefault),
                colors = ButtonDefaults.outlinedButtonColors(containerColor = CwRaised, contentColor = CwFg),
                shape = RoundedCornerShape(10.dp),
              ) {
                Text("외부 브라우저")
              }
              OutlinedButton(
                onClick = onBackToScanner,
                border = BorderStroke(1.dp, CwBorderSubtle),
                colors = ButtonDefaults.outlinedButtonColors(contentColor = CwAccentFg),
                shape = RoundedCornerShape(10.dp),
              ) {
                Text("기기 목록")
              }
            }
          }
        }
      }
    }
  }
}

@Composable
private fun ModeBadgePill(
  mode: ConnectionMode,
  clickable: Boolean,
  onClick: () -> Unit,
) {
  val isTs = mode == ConnectionMode.TAILSCALE
  Surface(
    shape = RoundedCornerShape(999.dp),
    color = if (isTs) CwBlueSoft else CwGreenSoft,
    border = BorderStroke(1.dp, (if (isTs) CwBlue else CwGreen).copy(alpha = 0.45f)),
    modifier = if (clickable) Modifier.clip(RoundedCornerShape(999.dp)).clickable(onClick = onClick) else Modifier,
  ) {
    Row(
      modifier = Modifier.padding(horizontal = 6.dp, vertical = 1.5.dp),
      verticalAlignment = Alignment.CenterVertically,
      horizontalArrangement = Arrangement.spacedBy(3.dp),
    ) {
      Box(
        modifier = Modifier
          .size(5.dp)
          .clip(CircleShape)
          .background(if (isTs) CwBlue else CwGreen),
      )
      Text(
        text = if (isTs) "TS" else "LAN",
        color = if (isTs) CwBlue else CwGreen,
        fontSize = 9.5.sp,
        fontFamily = FontFamily.Monospace,
        fontWeight = FontWeight.Bold,
      )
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
      .size(34.dp)
      .clip(RoundedCornerShape(9.dp))
      .clickable(onClick = onClick),
    contentAlignment = Alignment.Center,
  ) {
    Icon(
      painter = painterResource(iconRes),
      contentDescription = contentDescription,
      tint = CwFg,
      modifier = Modifier.size(18.dp),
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
