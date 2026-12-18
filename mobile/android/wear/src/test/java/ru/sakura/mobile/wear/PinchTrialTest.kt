package ru.sakura.mobile.wear

import org.junit.Assert.*
import org.junit.Test

class PinchTrialTest {
  @Test fun onlyPairedContinuousSamplesCountAsCoverage() {
    val test = PinchTrial(PinchProfile())
    for (t in 0L..15000L step 10) test.accel(0f,0f,0f,t)
    assertFalse(test.adequate())
    for (t in 16000L..32000L step 1000) {
      test.gyro(0f,0f,0f,t)
      test.accel(0f,0f,0f,t)
    }
    assertFalse(test.adequate())
  }

  @Test fun capturesRealisticPairAndSuppressesRotations() {
    for (speed in listOf(0.1f, 3f)) {
      val test = PinchTrial(PinchProfile())
      for (t in 0L..15000L step 10) {
        test.gyro(speed,0f,0f,t)
        test.accel(if (t in 80..119 || t in 320..359) 3f else 0.1f,0f,0f,t)
      }
      assertTrue(test.adequate())
      assertEquals(if (speed < 1f) 1 else 0, test.hits)
    }
  }

  @Test fun controlNeedsExplicitReceiptNotLegacyAck() {
    val ack = WatchAck(control = true)
    ack.complete("accepted")
    assertEquals(false, ack.await(0))
    val done = WatchAck(control = true)
    done.complete("control_done")
    assertEquals(true, done.await(0))
  }
}
