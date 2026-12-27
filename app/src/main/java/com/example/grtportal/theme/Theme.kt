package com.example.grtportal.theme

import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable

private val CarrotDarkScheme = darkColorScheme(
  primary = CwAccent,
  onPrimary = CwOnAccent,
  primaryContainer = CwAccentSoft,
  onPrimaryContainer = CwAccentFg,
  secondary = CwRaised,
  onSecondary = CwFg,
  background = CwCanvas,
  onBackground = CwFg,
  surface = CwSurface,
  onSurface = CwFg,
  surfaceVariant = CwRaised,
  onSurfaceVariant = CwMuted,
  outline = CwBorderDefault,
  outlineVariant = CwBorderSubtle,
  error = CwRed,
  onError = CwOnAccent,
)

@Composable
fun GRTPortalTheme(content: @Composable () -> Unit) {
  MaterialTheme(
    colorScheme = CarrotDarkScheme,
    typography = Typography,
    content = content,
  )
}
