package ru.sakura.mobile.wear

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.runtime.withFrameNanos
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.text.font.Font
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.wear.compose.material.Text
import kotlinx.coroutines.delay
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import kotlin.math.PI
import kotlin.math.acos
import kotlin.math.cos
import kotlin.math.hypot
import kotlin.math.sin
import kotlin.math.sqrt

private data class OrbNode(
    val phi: Float,
    val theta: Float,
    val shell: Float,
    val cyan: Boolean,
    val phase: Float,
)

private data class Petal(
    var nx: Float,
    var ny: Float,
    val size: Float,
    val vx: Float,
    val vy: Float,
    val phase: Float,
    var rot: Float,
    val vrot: Float,
)

@Composable
fun SakuraCoreScreen(
    telemetry: ClanTelemetry,
    isListening: Boolean,
    hasMirPay: Boolean,
    onOrbTap: () -> Unit,
    onMirPayTap: () -> Unit,
    onCloseTap: () -> Unit,
) {
    val orbitronReg = remember { FontFamily(Font(R.font.orbitron_regular)) }
    val orbitronMed = remember { FontFamily(Font(R.font.orbitron_medium)) }

    var clockText by remember { mutableStateOf("00:00") }
    LaunchedEffect(Unit) {
        val fmt = SimpleDateFormat("HH:mm", Locale.US)
        while (true) {
            clockText = fmt.format(Date())
            delay(5000L)
        }
    }

    val activeState = if (isListening) "listening" else telemetry.sakuraState
    val rotSpeed = when (activeState) {
        "listening" -> 0.09f
        "thinking" -> 0.11f
        "speaking" -> 0.10f
        else -> 0.07f
    }
    val petalSpeed = when (activeState) {
        "listening", "thinking", "speaking" -> 0.11f
        else -> 0.08f
    }

    val nodes = remember {
        val count = 72
        List(count) { i ->
            val phi = acos(1f - (2f * (i + 0.5f)) / count)
            val theta = (PI * (1.0 + sqrt(5.0)) * i).toFloat()
            val shell = if (i % 4 == 0) 0.68f else (0.90f + (i % 3) * 0.05f)
            OrbNode(phi, theta, shell, i % 3 == 0, (i * 0.73f) % (2f * PI.toFloat()))
        }
    }

    val petals = remember {
        List(12) { i ->
            Petal(
                nx = ((i * 37) % 100) / 100f,
                ny = ((i * 61) % 100) / 100f,
                size = 5.5f + (i % 4) * 1.6f,
                vx = ((i % 5) - 2) * 0.00025f,
                vy = 0.00065f + (i % 3) * 0.0002f,
                phase = i * 0.9f,
                rot = i * 0.6f,
                vrot = ((i % 3) - 1) * 0.009f,
            )
        }
    }

    var rotY by remember { mutableFloatStateOf(0f) }
    var pulsePhase by remember { mutableFloatStateOf(0f) }
    var ringPhase by remember { mutableFloatStateOf(0f) }

    LaunchedEffect(activeState) {
        var lastNanos = 0L
        while (true) {
            withFrameNanos { now ->
                if (lastNanos != 0L) {
                    val dt = ((now - lastNanos) / 1_000_000_000f).coerceAtMost(0.05f)
                    rotY += dt * rotSpeed
                    pulsePhase += dt * 0.75f
                    ringPhase += dt * 0.14f
                    val spd = petalSpeed * dt * 60f
                    for (p in petals) {
                        p.nx += (p.vx + sin(pulsePhase + p.phase) * 0.0003f) * spd
                        p.ny += p.vy * spd
                        p.rot += p.vrot * spd
                        if (p.ny > 1.08f || p.nx < -0.08f || p.nx > 1.08f) {
                            p.ny = -0.05f
                            p.nx = ((p.nx + 0.37f) % 1f).let { if (it < 0f) it + 1f else it }
                        }
                    }
                }
                lastNanos = now
            }
        }
    }

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(Color.Black)
            .clickable(
                interactionSource = remember { MutableInteractionSource() },
                indication = null,
                onClick = onOrbTap,
            ),
    ) {
        // 3D Neural Core + Petals Canvas
        Canvas(modifier = Modifier.fillMaxSize()) {
            val cx = size.width * 0.5f
            val cy = size.height * 0.5f
            val minDim = size.minDimension
            val baseR = minDim * (0.21f + sin(pulsePhase * 0.7f) * 0.006f)

            // Soft core glow (balanced, no white blowout)
            val coreBrush = Brush.radialGradient(
                colors = if (activeState == "listening") {
                    listOf(Color(0x3872EFFF), Color(0x22FF6CB2), Color.Transparent)
                } else {
                    listOf(Color(0x38FFD7EE), Color(0x22FF6CB2), Color.Transparent)
                },
                center = Offset(cx, cy),
                radius = baseR * 1.15f,
            )
            drawCircle(brush = coreBrush, radius = baseR * 1.15f, center = Offset(cx, cy))

            val rotX = sin(pulsePhase * 0.35f) * 0.24f
            val cxr = cos(rotX)
            val sxr = sin(rotX)
            val cyr = cos(rotY)
            val syr = sin(rotY)

            val proj = ArrayList<FloatArray>(nodes.size)
            for (n in nodes) {
                val r = baseR * n.shell
                val th = n.theta + rotY * (if (n.shell > 0.85f) 0.4f else -0.3f)
                val x0 = r * sin(n.phi) * cos(th)
                val y0 = r * cos(n.phi)
                val z0 = r * sin(n.phi) * sin(th)

                val y1 = y0 * cxr - z0 * sxr
                val z1 = y0 * sxr + z0 * cxr
                val x2 = x0 * cyr + z1 * syr
                val z2 = -x0 * syr + z1 * cyr
                val s = 420f / (420f - z2)
                proj.add(floatArrayOf(cx + x2 * s, cy + y1 * s, x2, y1, z2, if (n.cyan) 1f else 0f))
            }

            // 3D Synapses
            val linkDist = baseR * 0.52f
            val linkDistSq = linkDist * linkDist
            for (i in proj.indices) {
                val a = proj[i]
                for (j in i + 1 until proj.size) {
                    val b = proj[j]
                    val dx = a[2] - b[2]
                    val dy = a[3] - b[3]
                    val dz = a[4] - b[4]
                    val d2 = dx * dx + dy * dy + dz * dz
                    if (d2 < linkDistSq) {
                        val strength = 1f - sqrt(d2) / linkDist
                        val alpha = (strength * 0.48f).coerceIn(0.03f, 0.55f)
                        val isCyan = (a[5] > 0.5f && b[5] > 0.5f) || activeState == "listening"
                        val lineColor = if (isCyan) {
                            Color(0xFF72EFFF).copy(alpha = alpha)
                        } else {
                            Color(0xFFFF91CD).copy(alpha = alpha)
                        }
                        drawLine(
                            color = lineColor,
                            start = Offset(a[0], a[1]),
                            end = Offset(b[0], b[1]),
                            strokeWidth = 1.1f,
                        )
                    }
                }
            }

            // Nodes
            for (p in proj) {
                val depth = ((p[4] + baseR) / (2f * baseR)).coerceIn(0.25f, 1f)
                val isCyan = p[5] > 0.5f || activeState == "listening"
                val nodeColor = if (isCyan) {
                    Color(0xFFACF6FF).copy(alpha = depth * 0.9f)
                } else {
                    Color(0xFFFFC6E6).copy(alpha = depth * 0.9f)
                }
                drawCircle(color = nodeColor, radius = 2.1f, center = Offset(p[0], p[1]))
            }

            // Dual orbital rings
            val ringPath1 = Path()
            val ringPath2 = Path()
            for (i in 0..48) {
                val ang = (i / 48f) * 2f * PI.toFloat()
                val rx1 = cos(ang) * baseR * 1.24f
                val ry1 = sin(ang) * baseR * 1.24f
                val y1a = ry1 * cos(1.05f)
                val z1a = ry1 * sin(1.05f)
                val x1b = rx1 * cos(ringPhase) + z1a * sin(ringPhase)
                val z1b = -rx1 * sin(ringPhase) + z1a * cos(ringPhase)
                val s1 = 420f / (420f - z1b)
                val px1 = cx + x1b * s1
                val py1 = cy + y1a * s1
                if (i == 0) ringPath1.moveTo(px1, py1) else ringPath1.lineTo(px1, py1)

                val rx2 = cos(ang) * baseR * 1.32f
                val ry2 = sin(ang) * baseR * 1.32f
                val y2a = ry2 * cos(-0.88f)
                val z2a = ry2 * sin(-0.88f)
                val x2b = rx2 * cos(-ringPhase * 0.75f) + z2a * sin(-ringPhase * 0.75f)
                val z2b = -rx2 * sin(-ringPhase * 0.75f) + z2a * cos(-ringPhase * 0.75f)
                val s2 = 420f / (420f - z2b)
                val px2 = cx + x2b * s2
                val py2 = cy + y2a * s2
                if (i == 0) ringPath2.moveTo(px2, py2) else ringPath2.lineTo(px2, py2)
            }
            drawPath(ringPath1, color = Color(0x52FFB2DC), style = Stroke(width = 1.2f))
            drawPath(ringPath2, color = Color(0x3878EEFF), style = Stroke(width = 1.2f))

            // Gentle sakura petals
            for (p in petals) {
                val px = p.nx * size.width
                val py = p.ny * size.height
                val petalColor = if (activeState == "listening") {
                    Color(0xCC8CD7FF)
                } else {
                    Color(0xCCFF88BC)
                }
                drawCircle(
                    color = petalColor,
                    radius = p.size * 0.55f,
                    center = Offset(px, py),
                )
            }
        }

        // Top Clock (Orbitron, matching watchface.xml y~50)
        Column(
            modifier = Modifier
                .align(Alignment.TopCenter)
                .padding(top = 20.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            Text(
                text = clockText,
                fontFamily = orbitronMed,
                fontSize = 24.sp,
                color = Color(0xFFFAEFF5),
            )
        }

        // Left Stats (matching watchface.xml)
        Column(
            modifier = Modifier
                .align(Alignment.CenterStart)
                .padding(start = 16.dp),
            verticalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            Text(
                text = if (telemetry.watchBat >= 0) "BAT ${telemetry.watchBat}%" else "BAT --",
                fontFamily = orbitronReg,
                fontSize = 9.sp,
                color = Color(0xE6FF9ECF),
            )
            Text(
                text = if (telemetry.heartRate > 0) "HR ${telemetry.heartRate}" else "HR --",
                fontFamily = orbitronReg,
                fontSize = 9.sp,
                color = Color(0xE6FAEFF5),
            )
            Text(
                text = if (telemetry.steps > 0) "ST ${telemetry.steps}" else "ST --",
                fontFamily = orbitronReg,
                fontSize = 9.sp,
                color = Color(0xE672EFFF),
            )
        }

        // Right Stats (PC, A34, VPS in Orbitron)
        Column(
            modifier = Modifier
                .align(Alignment.CenterEnd)
                .padding(end = 16.dp),
            horizontalAlignment = Alignment.End,
            verticalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            Text(
                text = telemetry.pcShortText(),
                fontFamily = orbitronReg,
                fontSize = 9.sp,
                color = Color(0xE672EFFF),
            )
            Text(
                text = telemetry.a34ShortText(),
                fontFamily = orbitronReg,
                fontSize = 9.sp,
                color = Color(0xE680FFC4),
            )
            Text(
                text = telemetry.vpsShortText(),
                fontFamily = orbitronReg,
                fontSize = 9.sp,
                color = Color(0xE6FF9ECF),
            )
        }

        // Bottom Voice Status / Cyrillic Reply (System Sans!) + Mir Pay shortcut
        Column(
            modifier = Modifier
                .align(Alignment.BottomCenter)
                .fillMaxWidth()
                .padding(horizontal = 28.dp, vertical = 18.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            val statusLine = when {
                isListening -> "Слушаю тебя…"
                telemetry.lastReply.isNotBlank() -> telemetry.lastReply
                telemetry.a34Online -> "Сакура на связи · тап для голоса"
                else -> "Ожидание Bluetooth A34…"
            }
            Text(
                text = statusLine,
                fontFamily = FontFamily.SansSerif,
                fontSize = 11.sp,
                color = if (isListening) Color(0xFF72EFFF) else Color(0xFFFAEFF5),
                textAlign = TextAlign.Center,
                maxLines = 2,
                overflow = TextOverflow.Ellipsis,
            )
            if (hasMirPay) {
                Spacer(modifier = Modifier.height(6.dp))
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    Box(
                        modifier = Modifier
                            .clip(RoundedCornerShape(12.dp))
                            .background(Color(0x2872EFFF))
                            .clickable(onClick = onMirPayTap)
                            .padding(horizontal = 10.dp, vertical = 4.dp),
                    ) {
                        Text(
                            text = "MIR PAY",
                            fontFamily = orbitronReg,
                            fontSize = 9.sp,
                            color = Color(0xFF72EFFF),
                        )
                    }
                    Box(
                        modifier = Modifier
                            .clip(RoundedCornerShape(12.dp))
                            .background(Color(0x22FF85B8))
                            .clickable(onClick = onCloseTap)
                            .padding(horizontal = 10.dp, vertical = 4.dp),
                    ) {
                        Text(
                            text = "CLOSE",
                            fontFamily = orbitronReg,
                            fontSize = 9.sp,
                            color = Color(0xFFFF9ECF),
                        )
                    }
                }
            }
        }
    }
}
