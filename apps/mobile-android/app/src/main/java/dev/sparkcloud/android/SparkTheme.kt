package dev.sparkcloud.android

import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.FilterChip
import androidx.compose.material3.FilterChipDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Shapes
import androidx.compose.material3.Text
import androidx.compose.material3.Typography
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp

// Match the light and dark parchment palettes in the iOS reader.
private val parchment = lightColorScheme(
    primary = Color(0xFF1E4A8C),
    onPrimary = Color.White,
    primaryContainer = Color(0xFFE6E3D7),
    onPrimaryContainer = Color(0xFF1E4A8C),
    secondaryContainer = Color(0xFFE6E3D7),
    onSecondaryContainer = Color(0xFF1F1D18),
    background = Color(0xFFF5F4ED),
    onBackground = Color(0xFF1F1D18),
    surface = Color(0xFFF5F4ED),
    onSurface = Color(0xFF1F1D18),
    surfaceVariant = Color(0xFFEFEEE5),
    onSurfaceVariant = Color(0xFF6A655B),
    surfaceContainer = Color(0xFFEFEEE5),
    surfaceContainerHigh = Color(0xFFEFEEE5),
    outline = Color(0xFF6A655B),
    outlineVariant = Color(0xFFD4D1C5),
    error = Color(0xFFB42318),
    errorContainer = Color(0xFFF9E8E1),
    onErrorContainer = Color(0xFF8C1D13),
)

private val parchmentDark = darkColorScheme(
    primary = Color(0xFF9FB6D8),
    onPrimary = Color(0xFF1C1B18),
    primaryContainer = Color(0xFF2E2C27),
    onPrimaryContainer = Color(0xFF9FB6D8),
    secondaryContainer = Color(0xFF2E2C27),
    onSecondaryContainer = Color(0xFFE8E4D8),
    background = Color(0xFF1C1B18),
    onBackground = Color(0xFFE8E4D8),
    surface = Color(0xFF1C1B18),
    onSurface = Color(0xFFE8E4D8),
    surfaceVariant = Color(0xFF24231F),
    onSurfaceVariant = Color(0xFFA39E90),
    surfaceContainer = Color(0xFF24231F),
    surfaceContainerHigh = Color(0xFF24231F),
    outline = Color(0xFFA39E90),
    outlineVariant = Color(0xFF3A3831),
    error = Color(0xFFFF8A80),
    errorContainer = Color(0xFF3D2522),
    onErrorContainer = Color(0xFFFFB4AA),
)

private fun type(size: Int, lineHeight: Int, weight: FontWeight = FontWeight.Normal) =
    TextStyle(fontSize = size.sp, lineHeight = lineHeight.sp, fontWeight = weight, letterSpacing = 0.sp)

private val sparkTypography = Typography(
    displayLarge = type(34, 42, FontWeight.SemiBold),
    headlineSmall = type(21, 29, FontWeight.SemiBold),
    titleLarge = type(18, 25, FontWeight.SemiBold),
    titleMedium = type(17, 24, FontWeight.SemiBold),
    titleSmall = type(15, 21, FontWeight.SemiBold),
    bodyLarge = type(16, 24),
    bodyMedium = type(14, 21),
    bodySmall = type(13, 19),
    labelLarge = type(14, 20, FontWeight.Medium),
    labelMedium = type(13, 18),
    labelSmall = type(12, 17, FontWeight.Medium),
)

@Composable
internal fun SparkTheme(content: @Composable () -> Unit) {
    MaterialTheme(
        colorScheme = if (isSystemInDarkTheme()) parchmentDark else parchment,
        typography = sparkTypography,
        shapes = Shapes(small = RoundedCornerShape(10.dp), medium = RoundedCornerShape(14.dp)),
        content = content,
    )
}

@Composable
internal fun SparkChip(label: String, selected: Boolean, onClick: () -> Unit, enabled: Boolean = true) {
    val colors = MaterialTheme.colorScheme
    FilterChip(
        selected = selected,
        onClick = onClick,
        label = { Text(label, style = MaterialTheme.typography.labelMedium) },
        enabled = enabled,
        shape = CircleShape,
        colors = FilterChipDefaults.filterChipColors(
            labelColor = colors.onSurfaceVariant,
            selectedLabelColor = colors.primary,
            selectedContainerColor = colors.secondaryContainer,
        ),
        border = FilterChipDefaults.filterChipBorder(
            enabled = enabled,
            selected = selected,
            borderColor = colors.outlineVariant,
            selectedBorderColor = Color.Transparent,
        ),
    )
}
