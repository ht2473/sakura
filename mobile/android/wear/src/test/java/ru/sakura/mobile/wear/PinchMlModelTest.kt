package ru.sakura.mobile.wear

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.cos
import kotlin.math.sin

class PinchMlModelTest {
  private fun blank() = Array(6) { FloatArray(PinchMlModel.WINDOW_SIZE) }

  @Test
  fun quietWindowReturnsZero() {
    val ws = PinchMlModel.Workspace()
    val b = blank()
    for (i in 0 until PinchMlModel.WINDOW_SIZE) {
      b[2][i] = 0.2f
      b[3][i] = 0.1f
    }
    assertEquals(0f, PinchMlModel.predict(b[0], b[1], b[2], b[3], b[4], b[5], 0, ws), 1e-6f)
  }

  @Test
  fun rejectsSustainedHighGyroWristWave() {
    val ws = PinchMlModel.Workspace()
    val b = blank()
    for (i in 0 until PinchMlModel.WINDOW_SIZE) {
      b[1][i] = 3.5f * sin(i * 0.2f)
      b[2][i] = 2.5f * cos(i * 0.15f)
      b[3][i] = 5.0f
      b[4][i] = 2.2f
    }
    val p = PinchMlModel.predict(b[0], b[1], b[2], b[3], b[4], b[5], 0, ws)
    assertTrue("Expected wave prob < threshold, got $p", p < PinchMlModel.DEFAULT_THRESHOLD)
  }

  @Test
  fun rejectsContinuousTypingChatter() {
    val ws = PinchMlModel.Workspace()
    val b = blank()
    for (i in 0 until PinchMlModel.WINDOW_SIZE) {
      b[0][i] = (if (i % 5 == 0) 1.5f else 0.7f) * (if (i % 2 == 0) 1f else -1f)
      b[1][i] = (if (i % 7 == 0) 1.8f else 0.8f) * (if (i % 3 == 0) 1f else -1f)
      b[2][i] = (if (i % 6 == 0) 1.6f else 0.5f) * (if (i % 4 < 2) 1f else -1f)
      b[3][i] = 0.6f
      b[4][i] = 0.4f
    }
    val p = PinchMlModel.predict(b[0], b[1], b[2], b[3], b[4], b[5], 0, ws)
    assertTrue("Expected typing chatter prob < threshold, got $p", p < PinchMlModel.DEFAULT_THRESHOLD)
  }

  @Test
  fun rejectsHapticBuzzAndZeroGyroRestSpikes() {
    val ws = PinchMlModel.Workspace()
    val buzz = blank()
    for (i in 10..24) buzz[1][i] = 2.5f * sin(i * 2.1f)
    for (i in 35..49) buzz[1][i] = 2.5f * sin(i * 2.1f)
    assertEquals(0f, PinchMlModel.predict(buzz[0], buzz[1], buzz[2], buzz[3], buzz[4], buzz[5], 0, ws), 1e-6f)

    val rest = blank()
    rest[2][15] = 2.0f
    rest[2][40] = 2.0f
    assertEquals(0f, PinchMlModel.predict(rest[0], rest[1], rest[2], rest[3], rest[4], rest[5], 0, ws), 1e-6f)
  }

  @Test
  fun predictsValidProbabilityWithRingBufferWrapAndFastLatency() {
    val ws = PinchMlModel.Workspace()
    val b = blank()
    // Synthetic sharp double pinch centered at offsets 15 and 38 with wrap-around head=41
    val head = 41
    for (i in 0 until PinchMlModel.WINDOW_SIZE) {
      val idx = (head + i) % PinchMlModel.WINDOW_SIZE
      val az = when (i) {
        14 -> 1.8f; 15 -> 4.3f; 16 -> 1.4f
        37 -> 1.6f; 38 -> 4.5f; 39 -> 1.5f
        53 -> -1.7f
        else -> 0.15f
      }
      b[2][idx] = az
      b[1][idx] = az * 0.25f
      b[0][idx] = az * 0.15f
      b[3][idx] = if (i in 13..17 || i in 36..40) 0.45f else 0.12f
    }
    // Warm up JIT
    var p = 0f
    repeat(20) {
      p = PinchMlModel.predict(b[0], b[1], b[2], b[3], b[4], b[5], head, ws)
    }
    val t0 = System.nanoTime()
    val iters = 1000
    repeat(iters) {
      p = PinchMlModel.predict(b[0], b[1], b[2], b[3], b[4], b[5], head, ws)
    }
    val avgUs = (System.nanoTime() - t0) / 1000.0 / iters
    assertTrue("Probability out of range: $p", p in 0f..1f)
    assertTrue("Synthetic sharp double pinch should score >= threshold, got $p", p >= PinchMlModel.DEFAULT_THRESHOLD)
    assertTrue("Inference too slow: ${avgUs}us", avgUs < 500.0)
  }
}
