package ru.sakura.mobile.wear

import org.junit.Assert.assertEquals
import org.junit.Test

class DoublePinchDetectorTest {
  @Test
  fun detectsCrispDoublePinchWithoutWristRotation() {
    var hits = 0
    val d = DoublePinchDetector { hits += 1 }
    d.onGyro(0.05f, 0.02f, 0.03f, 0L)
    d.onLinearAccel(0.1f, 0.0f, 0.0f, 0L)
    // Pinch 1 (~3.2 m/s^2 micro-impulse, matches real Watch 4 readings)
    d.onLinearAccel(0.4f, 3.15f, 0.3f, 20L)
    d.onLinearAccel(0.1f, 0.25f, 0.0f, 60L)
    // Gap ~200ms -> Pinch 2
    d.onLinearAccel(0.4f, 3.30f, 0.2f, 260L)
    d.onLinearAccel(0.1f, 0.20f, 0.0f, 300L)

    assertEquals(1, hits)
  }

  @Test
  fun rejectsSharpWristTurn() {
    var hits = 0
    val d = DoublePinchDetector { hits += 1 }
    d.onGyro(2.8f, 0.5f, 0.2f, 10L)
    d.onLinearAccel(0.4f, 3.2f, 0.2f, 20L)
    d.onLinearAccel(0.1f, 0.2f, 0.0f, 60L)
    d.onLinearAccel(0.4f, 3.3f, 0.2f, 260L)
    d.onLinearAccel(0.1f, 0.2f, 0.0f, 300L)

    assertEquals(0, hits)
  }

  @Test
  fun rejectsSinglePinch() {
    var hits = 0
    val d = DoublePinchDetector { hits += 1 }
    d.onGyro(0.05f, 0.02f, 0.03f, 0L)
    d.onLinearAccel(0.4f, 3.2f, 0.2f, 20L)
    d.onLinearAccel(0.1f, 0.20f, 0.0f, 60L)

    assertEquals(0, hits)
  }

  @Test
  fun rejectsSubtleTremorBelowPinchThreshold() {
    var hits = 0
    val d = DoublePinchDetector { hits += 1 }
    d.onGyro(0.05f, 0.02f, 0.03f, 0L)
    d.onLinearAccel(0.1f, 1.05f, 0.1f, 20L)
    d.onLinearAccel(0.1f, 0.20f, 0.0f, 60L)
    d.onLinearAccel(0.1f, 1.15f, 0.1f, 260L)
    d.onLinearAccel(0.1f, 0.20f, 0.0f, 300L)

    assertEquals(0, hits)
  }

  @Test
  fun rejectsKeyboardTypingBurstWithIsolationFilter() {
    var hits = 0
    val d = DoublePinchDetector(preQuietMs = 260L, isolationMs = 220L) { hits += 1 }
    var t = 0L
    // Quiet baseline
    repeat(40) { d.onLinearAccel(0.05f, 0.05f, 0.05f, t); t += 10L }
    // 4 rhythmic keyboard taps every 180ms -> must be cancelled as typing burst
    repeat(4) {
      repeat(3) { d.onLinearAccel(3.8f, 0.2f, 0.1f, t); t += 10L }
      repeat(15) { d.onLinearAccel(0.05f, 0.05f, 0.05f, t); t += 10L }
    }
    // Trailing silence
    repeat(40) { d.onLinearAccel(0.05f, 0.05f, 0.05f, t); t += 10L }

    assertEquals(0, hits)
  }

  @Test
  fun acceptsIsolatedDoublePinchWithIsolationFilter() {
    var hits = 0
    val d = DoublePinchDetector(preQuietMs = 260L, isolationMs = 220L) { hits += 1 }
    var t = 0L
    // Quiet before
    repeat(40) { d.onLinearAccel(0.05f, 0.05f, 0.05f, t); t += 10L }
    // Pinch 1
    repeat(3) { d.onLinearAccel(3.5f, 0.1f, 0.1f, t); t += 10L }
    repeat(20) { d.onLinearAccel(0.05f, 0.05f, 0.05f, t); t += 10L }
    // Pinch 2 (unequal natural strength: ratio ~0.44)
    repeat(3) { d.onLinearAccel(8.0f, 0.2f, 0.1f, t); t += 10L }
    // Quiet after (passes 220ms isolation window)
    repeat(35) { d.onLinearAccel(0.05f, 0.05f, 0.05f, t); t += 10L }

    assertEquals(1, hits)
  }
}
