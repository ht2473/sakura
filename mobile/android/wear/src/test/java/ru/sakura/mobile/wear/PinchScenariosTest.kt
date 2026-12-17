package ru.sakura.mobile.wear

import org.junit.Assert.*
import org.junit.Test
import kotlin.math.sin

class PinchScenariosTest {
  private class Trace(
    val step: Int = 10, val training: PinchCalibration? = null,
    profile: PinchProfile = PinchProfile(), val axis: Int = 0
  ) {
    var hits = 0
    var time = 0L
    val d = DoublePinchDetector(profile, requireGyro = true) { hits++ }

    fun feed(duration: Int, level: Float = 0.1f, gyro: Float? = 0.05f) {
      repeat(duration / step) {
        if (gyro != null) {
          d.onGyro(gyro, 0f, 0f, time)
          training?.gyro(gyro, 0f, 0f, time)
        }
        val a = if (axis == 0) level else 0f
        val b = if (axis == 1) -level else 0f
        val c = if (axis == 2) level else 0f
        d.onLinearAccel(a, b, c, time)
        training?.accel(a, b, c, time)
        time += step
      }
    }

    fun pair(strength: Float = 3f, gap: Int = 200, second: Float = strength) {
      feed(80)
      feed(40, strength)
      feed(gap)
      feed(40, second)
      feed(80)
    }
  }

  @Test fun timingAndMagnitudeDoNotDependOnAxisOrDeliverySpeed() {
    for (period in listOf(5, 10, 20)) for (axis in 0..2) {
      val trace = Trace(period, axis = axis)
      trace.pair()
      assertEquals(1, trace.hits)
      assertEquals(200L, trace.d.pair!!.gap)
    }
  }

  @Test fun rejectsRapidTapsLongGapsAndDifferentPeaks() {
    for (gap in listOf(30, 100, 570, 900)) {
      val trace = Trace()
      trace.pair(gap = gap)
      assertEquals(0, trace.hits)
    }
    val trace = Trace()
    trace.pair(2f, second = 8f)
    assertEquals(0, trace.hits)
  }

  @Test fun noBridgingScreenOffStaleSensorOrTimestampDiscontinuity() {
    for (reason in 0..4) {
      val trace = Trace()
      trace.feed(80)
      trace.feed(40, 3f)
      trace.feed(60)
      when (reason) {
        0 -> trace.d.reset()
        1 -> trace.time += 200
        2 -> trace.feed(200, gyro = null)
        3 -> trace.time -= 20
        4 -> trace.feed(20, Float.NaN)
      }
      trace.feed(100)
      trace.feed(40, 3f)
      trace.feed(60)
      assertEquals(0, trace.hits)
    }
  }

  @Test fun slowWavesRotationAndShocksDoNotWake() {
    val trace = Trace()
    repeat(2000) { trace.feed(10, (1.3 + 1.3 * sin(it * 0.1)).toFloat()) }
    repeat(5) {
      trace.feed(200, gyro = 2.3f)
      trace.pair()
      trace.pair(15f)
    }
    assertEquals(0, trace.hits)
  }

  @Test fun cooldownStopsBounceThenAllowsStopGesture() {
    val trace = Trace()
    trace.pair()
    trace.pair()
    assertEquals(1, trace.hits)
    trace.feed(1100)
    trace.pair()
    assertEquals(2, trace.hits)
  }

  @Test fun learnsWeakPairAfterFiveExamplesAndTwoHeldOutChecks() {
    val session = PinchCalibration()
    val trace = Trace(training = session)
    trace.feed(2000)
    for (i in 0..4) {
      trace.pair(if (i == 2) 5f else 1.35f, 240 + 10*i)
      trace.feed(1600)
    }
    assertEquals(PinchCalibration.Stage.VERIFY, session.stage)
    assertNull(session.result)
    trace.pair(1.25f, 230)
    trace.feed(1600)
    assertNull(session.result)
    trace.pair(1.45f, 280)
    assertEquals(PinchCalibration.Stage.READY, session.stage)
    val profile = session.result!!
    assertEquals(profile, PinchProfile.decode(profile.encode()))
    val weak = Trace(profile = profile)
    weak.pair(1.3f, 240)
    assertEquals(1, weak.hits)
    // The uncalibrated detector fired on the single 5 m/s² outlier, not the weak pairs.
    assertEquals(1, trace.hits)
    val default = Trace()
    default.pair(1.3f, 240)
    assertEquals(0, default.hits)
    weak.feed(1600)
    weak.pair(1.3f, 520)
    assertEquals(1, weak.hits)
  }

  @Test fun rejectsUnstableCalibrationAndLoudBaseline() {
    for (noisy in listOf(true, false)) {
      val session = PinchCalibration()
      val trace = Trace(training = session)
      trace.feed(2000, if (noisy) 1.2f else 0.1f)
      for (gap in listOf(90, 150, 280, 550, 690)) {
        trace.pair(gap = gap)
        trace.feed(1500)
      }
      assertNull(session.result)
      assertEquals(PinchCalibration.Stage.FAILED, session.stage)
    }
  }

  @Test fun invalidPersistenceFallsBack() {
    for (v in listOf(null, "old", "1:NaN:90:500:8:90", "1:2:400:100:7:150", "1:0:100:300:2:40")) {
      assertNull(PinchProfile.decode(v))
    }
  }

  @Test fun walkingAndDisconnectedWatchDoNotChooseDesktop() {
    val desk = ClanTelemetry(btConnected=true, phoneOnline=true, pcOnline=true, pcPresence="AT_DESK")
    assertEquals("pc", desk.resolveEffectiveMic(MicRouteMode.AUTO, 10000))
    val walk = desk.copy(lastStepDetectedAtMs=9500)
    assertEquals("watch", walk.resolveEffectiveMic(MicRouteMode.AUTO, 10000))
    assertEquals("phone", walk.copy(headphonesConnected=true).resolveEffectiveMic(MicRouteMode.AUTO, 10000))
    assertEquals("watch", desk.copy(btConnected=false).resolveEffectiveMic(MicRouteMode.PC, 10000))
  }

  @Test fun noRegistrationOrFrozenGyroCannotProduceAWake() {
    val trace = Trace()
    trace.feed(100)
    trace.feed(200, gyro = null)
    repeat(2) {
      trace.feed(40, 3f, gyro = null)
      trace.feed(200, gyro = null)
    }
    assertEquals(0, trace.hits)
  }

  @Test fun randomizedReplayAtDifferentRatesAndSensitivities() {
    // Deliberately specified synthetic signal families, not a population accuracy estimate.
    val rng = kotlin.random.Random(417)
    for (period in listOf(5, 10, 20)) {
      for (strength in listOf(1.35f, 3.2f)) {
        val session = PinchCalibration()
        val training = Trace(period, session)
        training.feed(2000)
        repeat(7) {
          training.pair(strength, 240)
          training.feed(1600)
        }
        val fit = requireNotNull(session.result)
        repeat(100) {
          val trace = Trace(period, profile = fit, axis = rng.nextInt(3))
          val a = strength * (0.85f + 0.3f * rng.nextFloat())
          val b = strength * (0.85f + 0.3f * rng.nextFloat())
          val gap = rng.nextInt(180, 310)
          trace.feed(180, level = rng.nextFloat() * 0.3f)
          trace.pair(a, gap, b)
          assertEquals(1, trace.hits)

          val other = Trace(period, profile = fit, axis = rng.nextInt(3))
          when (it % 5) {
            0 -> other.pair(a, rng.nextInt(40, 95), b)
            1 -> other.pair(a, rng.nextInt(460, 750), b)
            2 -> other.pair(strength * 0.4f, gap)
            3 -> other.pair(a, gap, 14f)
            else -> {
              other.feed(100, gyro = 2f + rng.nextFloat())
              other.pair(a, gap, b)
            }
          }
          assertEquals(0, other.hits)
        }
      }
    }
  }
}
