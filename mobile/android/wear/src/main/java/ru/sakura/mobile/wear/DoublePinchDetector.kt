package ru.sakura.mobile.wear

import kotlin.math.abs
import kotlin.math.max
import kotlin.math.min
import kotlin.math.sqrt

/** Magnitudes in m/s², time in sensor milliseconds. Only these scalars leave calibration. */
data class PinchProfile(
  val threshold: Float = 1.65f,
  val minGap: Long = 110,
  val maxGap: Long = 560,
  val maxPeak: Float = 11.5f,
  val maxWidth: Long = 220
) {
  fun encode() = "1:$threshold:$minGap:$maxGap:$maxPeak:$maxWidth"

  companion object {
    fun decode(raw: String?): PinchProfile? = runCatching {
      val v = raw!!.split(':')
      require(v.size == 6 && v[0] == "1")
      PinchProfile(v[1].toFloat(), v[2].toLong(), v[3].toLong(), v[4].toFloat(), v[5].toLong()).also {
        require(it.threshold in 0.8f..3.5f && it.minGap in 80L..500L &&
          it.maxGap in (it.minGap + 100)..700L && it.maxPeak in (it.threshold * 1.5f)..18.0f &&
          it.maxWidth in 60L..240L)
      }
    }.getOrNull()
  }
}

data class PinchPair(val first: Float, val second: Float, val gap: Long, val width: Long)

/** Constant work and memory per sample. No wall clock, Android services or network. */
class DoublePinchDetector(
  private val profile: PinchProfile = PinchProfile(),
  private val cooldownMs: Long = 1100L,
  private val requireGyro: Boolean = false,
  private val preQuietMs: Long = 0L,
  private val isolationMs: Long = 0L,
  private val logger: (String) -> Unit = {},
  private val onDoublePinch: () -> Unit
) {
  private var lastAccel = -1L
  private var lastGyro = -1L
  private var lastBurstAt = Long.MIN_VALUE / 2
  private var suppressUntil = 0L
  private var cooldownUntil = 0L
  private var previous = 0f
  private var peakStart = -1L
  private var peak = 0f
  private var firstEnd = -1L
  private var firstPeak = 0f
  private var firstWidth = 0L
  private var pendingPair: PinchPair? = null
  private var pendingConfirmAt = -1L
  private var quiet = false
  private var movement = 0L
  var pair: PinchPair? = null
    private set

  private fun clear() {
    peakStart = -1
    firstEnd = -1
    movement = 0
    quiet = false
  }

  private fun cancelPending(nowMs: Long, reason: String) {
    if (pendingPair != null) {
      logger("Burst cancel ($reason)")
      pendingPair = null
      pendingConfirmAt = -1L
      lastBurstAt = nowMs
      clear()
    }
  }

  fun reset() {
    clear()
    pendingPair = null
    pendingConfirmAt = -1L
    lastAccel = -1
    lastGyro = -1
    lastBurstAt = Long.MIN_VALUE / 2
    previous = 0f
    suppressUntil = 0
    cooldownUntil = 0
    pair = null
  }

  fun onGyro(gx: Float, gy: Float, gz: Float, nowMs: Long) {
    val energy = gx*gx + gy*gy + gz*gz
    if (nowMs < lastGyro || !energy.isFinite() || energy > 1.9f * 1.9f) {
      if (peakStart >= 0 || firstEnd >= 0) logger("Gyro suppress energy=${"%.2f".format(energy)}")
      cancelPending(nowMs, "gyro")
      clear()
      suppressUntil = max(suppressUntil, nowMs + 350)
    }
    lastGyro = nowMs
  }

  fun onLinearAccel(ax: Float, ay: Float, az: Float, nowMs: Long) {
    val mag = sqrt(ax*ax + ay*ay + az*az)
    val dt = nowMs - lastAccel
    if (!mag.isFinite() || nowMs <= lastAccel) {
      cancelPending(nowMs, "invalid_sample")
      clear()
      return
    }
    if (lastAccel >= 0 && dt > (if (requireGyro) 100 else 300)) {
      cancelPending(nowMs, "gap_reset")
      clear()
    }
    lastAccel = nowMs
    val rise = mag - previous
    previous = mag

    // Isolated-pair confirmation window: cancels keyboard/typing bursts if a 3rd tap arrives.
    if (pendingPair != null) {
      if (nowMs >= pendingConfirmAt) {
        val confirmed = pendingPair!!
        pendingPair = null
        pendingConfirmAt = -1L
        pair = confirmed
        cooldownUntil = nowMs + cooldownMs
        logger("Double pinch, gap=${confirmed.gap}ms (isolated)")
        onDoublePinch()
        return
      } else if (mag >= profile.threshold && nowMs - (pendingConfirmAt - isolationMs) >= 100L) {
        cancelPending(nowMs, "3rd_impulse")
        return
      }
      return
    }

    if (requireGyro && (lastGyro < 0 || abs(nowMs - lastGyro) > 120) ||
        nowMs < cooldownUntil || nowMs < suppressUntil || mag > profile.maxPeak) {
      if (mag >= profile.threshold) {
        if (mag > profile.maxPeak) lastBurstAt = nowMs
        logger("Reject gate mag=${"%.2f".format(mag)} gyroAge=${if (lastGyro < 0) -1 else nowMs - lastGyro} cd=${nowMs < cooldownUntil} sup=${nowMs < suppressUntil} max=${mag > profile.maxPeak}")
      }
      clear()
      return
    }

    val settle = min(0.75f, profile.threshold * 0.55f)
    if (peakStart >= 0) {
      val width = nowMs - peakStart
      peak = max(peak, mag)
      if (width > profile.maxWidth) {
        logger("Reject width=${width}ms peak=${"%.2f".format(peak)}")
        lastBurstAt = nowMs
        clear()
      } else if (mag < settle) {
        val gap = peakStart - firstEnd
        peakStart = -1
        quiet = true
        if (width < 5) {
          logger("Reject short width=${width}ms peak=${"%.2f".format(peak)}")
          clear()
        } else if (firstEnd < 0) {
          if (preQuietMs > 0L && nowMs - lastBurstAt < preQuietMs) {
            logger("Reject pre-burst age=${nowMs - lastBurstAt}ms")
            lastBurstAt = nowMs
            clear()
          } else {
            firstPeak = peak
            firstWidth = width
            firstEnd = nowMs
            logger("Peak1 ok mag=${"%.2f".format(peak)} w=${width}ms")
          }
        } else {
          val similar = min(firstPeak, peak) >= 0.30f * max(firstPeak, peak)
          val detected = PinchPair(firstPeak, peak, gap, max(firstWidth, width))
          clear()
          if (similar) {
            if (isolationMs > 0L) {
              pendingPair = detected
              pendingConfirmAt = nowMs + isolationMs
              logger("Peak2 ok, verifying isolation (${isolationMs}ms)")
            } else {
              pair = detected
              cooldownUntil = nowMs + cooldownMs
              logger("Double pinch, gap=${gap}ms")
              onDoublePinch()
            }
          } else {
            logger("Reject ratio p1=${"%.2f".format(detected.first)} p2=${"%.2f".format(detected.second)} gap=${gap}ms")
            lastBurstAt = nowMs
          }
        }
      }
      return
    }

    // Expiration must not consume the first impulse of the next valid pair.
    if (firstEnd >= 0 && nowMs - firstEnd > profile.maxGap) firstEnd = -1
    if (mag < settle) {
      quiet = true
      movement = 0
      return
    }
    if (mag >= profile.threshold) {
      // Ignore brief post-peak ringing (<=24ms) so tendon rebound does not erase Peak1.
      if (firstEnd >= 0 && nowMs - firstEnd < 25L) {
        return
      }
      // Accept crisp impulses rising from below settle into threshold within <=40ms (movement <= 40),
      // or with a sharp single-sample jump. Slow waves (70ms+) stay rejected.
      val sharpJump = rise >= min(0.7f, profile.threshold * 0.4f)
      val fastAttack = quiet && movement <= 40L
      if ((!sharpJump && !fastAttack) || !quiet ||
          (firstEnd >= 0 && nowMs - firstEnd < profile.minGap)) {
        logger("Reject rise/quiet mag=${"%.2f".format(mag)} rise=${"%.2f".format(rise)} mv=${movement}ms quiet=$quiet gap=${if (firstEnd >= 0) nowMs - firstEnd else -1}")
        // Preserve Peak1 if a minor sample fell slightly short of minGap; only clear peakStart/quiet.
        if (firstEnd >= 0 && nowMs - firstEnd < profile.minGap) {
          peakStart = -1
          movement = 0
          quiet = false
        } else {
          clear()
        }
        return
      }
      peakStart = nowMs
      peak = mag
      quiet = false
      movement = 0
    } else {
      movement += dt
      if (movement > 60) clear()
    }
  }
}

/** User-supervised session. Require five consistent examples and two independent checks. */
class PinchCalibration {
  enum class Stage { REST, LEARN, VERIFY, READY, FAILED }
  var stage = Stage.REST
    private set
  var progress = 0
    private set
  var message = "Держите руку спокойно"
    private set
  var result: PinchProfile? = null
    private set
  private val rest = ArrayList<Float>(220)
  private val examples = mutableListOf<PinchPair>()
  private var started = -1L
  private var gyroAt = -1L
  private var noise = 0f
  private var candidate: PinchProfile? = null
  private var detector: DoublePinchDetector? = null

  private fun fail(reason: String) {
    stage = Stage.FAILED
    message = reason
    detector = null
  }

  fun gyro(x: Float, y: Float, z: Float, ms: Long) {
    gyroAt = ms
    if (stage == Stage.REST && x*x + y*y + z*z > 1f) {
      rest.clear()
      started = -1
    }
    detector?.onGyro(x, y, z, ms)
  }

  fun accel(x: Float, y: Float, z: Float, ms: Long) {
    if (stage != Stage.REST) {
      detector?.onLinearAccel(x, y, z, ms)
      return
    }
    if (started < 0) started = ms
    val mag = sqrt(x*x + y*y + z*z)
    if (!mag.isFinite()) return fail("Ошибка акселерометра")
    if (rest.size < 512) rest.add(mag)
    if (ms - started < 1800) return
    if (rest.size < 45 || gyroAt < 0 || abs(ms - gyroAt) > 120) return fail("Нет данных датчиков")
    noise = rest.sorted()[rest.size * 95 / 100]
    if (noise > 0.55f) return fail("Слишком много движения")
    stage = Stage.LEARN
    message = "Двойная щепотка"
    install(PinchProfile(max(0.8f, noise * 3f), 80, 700))
  }

  private fun install(p: PinchProfile) {
    detector = DoublePinchDetector(p, requireGyro = true) { accept(detector!!.pair!!) }
  }

  private fun accept(pair: PinchPair) {
    if (stage == Stage.VERIFY) {
      progress++
      if (progress == 2) {
        result = candidate
        stage = Stage.READY
        message = "Профиль сохранён"
        detector = null
      }
      return
    }
    examples.add(pair)
    progress = examples.size
    if (progress < 5) return
    val center = examples.map { it.gap }.sorted()[2]
    val soft = examples.map { min(it.first, it.second) }.sorted()[2]
    val high = examples.map { max(it.first, it.second) }.sorted()[2]
    val margin = max(120L, center * 5 / 10)
    val consistent = examples.filter {
      abs(it.gap - center) <= margin && min(it.first, it.second) in (soft * 0.45f)..(soft * 2.2f)
    }
    if (consistent.size < 3 || soft < max(1.0f, noise * 4)) return fail("Повторите в ровном ритме")
    candidate = PinchProfile(
      max(noise * 3, soft * 0.62f).coerceIn(0.8f, 3.5f),
      max(80, center - margin), min(700, center + margin),
      (high * 2.1f).coerceIn(4.5f, 18.0f),
      (consistent.maxOf { it.width } + 50).coerceIn(80, 240)
    )
    stage = Stage.VERIFY
    message = "Проверка жеста"
    progress = 0
    install(requireNotNull(candidate))
  }
}
