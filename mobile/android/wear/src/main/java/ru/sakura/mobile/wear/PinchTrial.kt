package ru.sakura.mobile.wear

/** Passive trial. Discard samples, count detections, never dispatch actions. */
internal class PinchTrial(profile: PinchProfile) {
  var hits = 0
    private set
  private val detector = DoublePinchDetector(profile, requireGyro = true) { hits++ }
  private var lastGyro = -1L
  private var lastAccel = -1L
  private var covered = 0L

  fun gyro(x: Float, y: Float, z: Float, t: Long) {
    detector.onGyro(x, y, z, t)
    lastGyro = if (x.isFinite() && y.isFinite() && z.isFinite()) t else -1L
  }

  fun accel(x: Float, y: Float, z: Float, t: Long) {
    detector.onLinearAccel(x, y, z, t)
    if (lastAccel >= 0 && lastGyro >= 0 && t - lastAccel in 1..100 &&
        t - lastGyro in -120..120 && x.isFinite() && y.isFinite() && z.isFinite()) {
      covered += t - lastAccel
    }
    lastAccel = t
  }

  fun adequate() = covered >= 12_000L
}
