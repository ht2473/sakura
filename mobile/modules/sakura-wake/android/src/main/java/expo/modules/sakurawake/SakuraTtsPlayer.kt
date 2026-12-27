package expo.modules.sakurawake

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioTrack
import android.media.PlaybackParams
import android.os.Build
import android.os.SystemClock
import android.util.Base64
import android.util.Log
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.atomic.AtomicInteger
import kotlin.math.sqrt

/**
 * Native streaming PCM16 mono AudioTrack TTS player (default 24 kHz from Sakura VPS).
 *
 * - Streams audio from the very first tts_chunk with ~120ms jitter prebuffer (no WAV temp files!).
 * - Requests Android AudioFocus (USAGE_ASSISTANT + CONTENT_TYPE_SPEECH + AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
 *   so YouTube / Spotify / Yandex Music duck automatically and resume on tts_end.
 * - Computes real-time RMS audioLevel (0..1) for live Orb reactivity.
 * - Works 100% in background with screen off inside SakuraClanService.
 */
object SakuraTtsPlayer {
  private const val TAG = "SakuraTTS"
  private const val DEFAULT_SAMPLE_RATE = 24000
  private const val PREBUFFER_MS = 120
  private const val FRAME_MS = 40

  private sealed class QueueItem {
    class Pcm(val gen: Int, val bytes: ByteArray, val sampleRate: Int, val speed: Float) : QueueItem()
    class End(val gen: Int) : QueueItem()
  }

  private val queue = LinkedBlockingQueue<QueueItem>()
  private val generation = AtomicInteger(0)
  private val threadLock = Any()

  @Volatile
  private var appContext: Context? = null

  @Volatile
  private var activeTurnId: String? = null

  @Volatile
  private var isSpeakingNow: Boolean = false

  internal fun isSpeaking(): Boolean = isSpeakingNow

  @Volatile
  private var workerThread: Thread? = null

  @Volatile
  var onSpeakingChange: ((Boolean) -> Unit)? = null

  @Volatile
  var onAudioLevel: ((Float) -> Unit)? = null

  private val stateLock = Any()
  private var focusRequest: AudioFocusRequest? = null
  private var hasAudioFocus = false
  @Volatile
  private var activeTrack: AudioTrack? = null

  private val focusListener = AudioManager.OnAudioFocusChangeListener { change ->
    if (change == AudioManager.AUDIOFOCUS_LOSS) {
      Log.i(TAG, "Permanent AudioFocus loss — stopping TTS")
      stop()
    }
  }

  fun feedChunk(
    context: Context,
    audioBase64: String,
    sampleRate: Int = DEFAULT_SAMPLE_RATE,
    turnId: String? = null,
    speed: Float = 1.0f
  ): Boolean {
    if (audioBase64.isBlank()) return false
    appContext = context.applicationContext
    val pcm = try {
      Base64.decode(audioBase64, Base64.DEFAULT)
    } catch (e: Exception) {
      Log.w(TAG, "Invalid base64 PCM chunk: ${e.message}")
      return false
    }
    if (pcm.size < 2) return false

    synchronized(stateLock) {
      if (!turnId.isNullOrBlank() && activeTurnId != null && activeTurnId != turnId) {
        // New turn preempts previous turn cleanly
        generation.incrementAndGet()
        queue.clear()
      }
      if (!turnId.isNullOrBlank()) {
        activeTurnId = turnId
      }
    }

    val safeRate = if (sampleRate in 8000..48000) sampleRate else DEFAULT_SAMPLE_RATE
    val safeSpeed = speed.coerceIn(0.75f, 1.75f)
    val gen = generation.get()

    SakuraClanService.acquireProcessingWakeLock(context.applicationContext, "tts_stream", 45_000L)
    ensureWorkerStarted()
    queue.offer(QueueItem.Pcm(gen, pcm, safeRate, safeSpeed))
    return true
  }

  fun finishTurn(turnId: String? = null) {
    val gen: Int
    synchronized(stateLock) {
      if (!turnId.isNullOrBlank() && activeTurnId != null && activeTurnId != turnId) {
        return
      }
      gen = generation.get()
      activeTurnId = null
    }
    queue.offer(QueueItem.End(gen))
  }

  fun stop() {
    synchronized(stateLock) {
      generation.incrementAndGet()
      activeTurnId = null
      queue.clear()
      queue.offer(QueueItem.End(-1))
      try {
        activeTrack?.pause()
        activeTrack?.flush()
      } catch (_: Exception) {}
    }
    emitLevel(0f)
    setSpeaking(false)
    abandonAudioFocus()
  }

  private fun ensureWorkerStarted() {
    synchronized(threadLock) {
      if (workerThread?.isAlive == true) return
      val t = Thread({ runPlaybackLoop() }, "SakuraTtsAudioTrack").apply {
        isDaemon = true
        priority = Thread.MAX_PRIORITY - 1
        start()
      }
      workerThread = t
    }
  }

  private fun runPlaybackLoop() {
    var track: AudioTrack? = null
    var trackRate = 0
    var trackSpeed = 1.0f
    var trackPlaying = false
    val prebuffer = ArrayList<ByteArray>()
    var prebufferBytes = 0
    var currentGen = -1
    var lastLevelEmitMs = 0L

    fun releaseTrack() {
      val toRelease: AudioTrack?
      synchronized(stateLock) {
        toRelease = track
        track = null
        activeTrack = null
        trackRate = 0
        trackPlaying = false
      }
      try {
        if (toRelease != null) {
          try {
            toRelease.pause()
            toRelease.flush()
          } catch (_: Exception) {}
          toRelease.stop()
          toRelease.release()
        }
      } catch (_: Exception) {}
      prebuffer.clear()
      prebufferBytes = 0
      emitLevel(0f)
      setSpeaking(false)
      abandonAudioFocus()
    }

    fun writePcmFrames(t: AudioTrack, data: ByteArray, sampleRate: Int, gen: Int) {
      val frameBytes = ((sampleRate * 2 * FRAME_MS) / 1000).coerceAtLeast(512) and 0xFFFFFFFE.toInt()
      var off = 0
      while (off < data.size) {
        if (generation.get() != gen) return
        val len = minOf(frameBytes, data.size - off) and 0xFFFFFFFE.toInt()
        if (len <= 0) break
        val written = t.write(data, off, len, AudioTrack.WRITE_BLOCKING)
        if (written < 0) {
          Log.w(TAG, "AudioTrack.write error: $written")
          return
        }
        val now = SystemClock.elapsedRealtime()
        if (now - lastLevelEmitMs >= 36L) {
          lastLevelEmitMs = now
          emitLevel(computeRmsNormalized(data, off, len))
        }
        off += len
      }
    }

    fun ensureTrack(sampleRate: Int, speed: Float): AudioTrack? {
      if (track != null && trackRate == sampleRate) {
        if (trackSpeed != speed) {
          applyPlaybackSpeed(track!!, speed)
          trackSpeed = speed
        }
        return track
      }
      releaseTrack()
      val minBuf = AudioTrack.getMinBufferSize(
        sampleRate,
        AudioFormat.CHANNEL_OUT_MONO,
        AudioFormat.ENCODING_PCM_16BIT
      )
      if (minBuf <= 0) return null
      val bufBytes = maxOf(minBuf * 2, (sampleRate * 2 * 250) / 1000)

      val attrs = AudioAttributes.Builder()
        .setUsage(AudioAttributes.USAGE_ASSISTANT)
        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
        .build()

      val format = AudioFormat.Builder()
        .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
        .setSampleRate(sampleRate)
        .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
        .build()

      return try {
        val created = AudioTrack.Builder()
          .setAudioAttributes(attrs)
          .setAudioFormat(format)
          .setTransferMode(AudioTrack.MODE_STREAM)
          .setBufferSizeInBytes(bufBytes)
          .build()
        applyPlaybackSpeed(created, speed)
        track = created
        activeTrack = created
        trackRate = sampleRate
        trackSpeed = speed
        trackPlaying = false
        created
      } catch (e: Exception) {
        Log.e(TAG, "Failed to create AudioTrack: ${e.message}")
        null
      }
    }

    while (true) {
      val item = try {
        queue.take()
      } catch (_: InterruptedException) {
        break
      }

      when (item) {
        is QueueItem.Pcm -> {
          if (item.gen != generation.get()) continue
          if (currentGen != item.gen) {
            releaseTrack()
            currentGen = item.gen
          }

          val t = ensureTrack(item.sampleRate, item.speed) ?: continue
          if (!trackPlaying) {
            prebuffer.add(item.bytes)
            prebufferBytes += item.bytes.size
            val thresholdBytes = (item.sampleRate * 2 * PREBUFFER_MS) / 1000
            if (prebufferBytes >= thresholdBytes) {
              requestAudioFocus()
              setSpeaking(true)
              try {
                t.play()
                trackPlaying = true
                for (chunk in prebuffer) {
                  if (generation.get() != item.gen) break
                  writePcmFrames(t, chunk, item.sampleRate, item.gen)
                }
              } catch (e: Exception) {
                Log.w(TAG, "AudioTrack start error: ${e.message}")
              } finally {
                prebuffer.clear()
                prebufferBytes = 0
              }
            }
          } else {
            writePcmFrames(t, item.bytes, item.sampleRate, item.gen)
          }
        }

        is QueueItem.End -> {
          if (item.gen < 0) {
            releaseTrack()
            currentGen = -1
            continue
          }
          if (item.gen != generation.get()) continue
          val t = track
          if (t != null) {
            // Flush any short utterance still in prebuffer (<120ms)
            if (!trackPlaying && prebuffer.isNotEmpty()) {
              requestAudioFocus()
              setSpeaking(true)
              try {
                t.play()
                trackPlaying = true
                for (chunk in prebuffer) {
                  if (generation.get() != item.gen) break
                  writePcmFrames(t, chunk, trackRate.coerceAtLeast(DEFAULT_SAMPLE_RATE), item.gen)
                }
              } catch (_: Exception) {} finally {
                prebuffer.clear()
                prebufferBytes = 0
              }
            }
            if (trackPlaying && generation.get() == item.gen) {
              try {
                // Append 60ms silence tail so AudioTrack drains the final syllable cleanly
                val tail = ByteArray((trackRate.coerceAtLeast(DEFAULT_SAMPLE_RATE) * 2 * 60) / 1000)
                t.write(tail, 0, tail.size, AudioTrack.WRITE_BLOCKING)
                t.stop()
              } catch (_: Exception) {}
            }
          }
          releaseTrack()
          currentGen = -1
          if (queue.isEmpty()) {
            SakuraClanService.releaseProcessingWakeLock("tts_stream")
          }
        }
      }
    }
  }

  private fun applyPlaybackSpeed(track: AudioTrack, speed: Float) {
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.M) return
    try {
      val params = PlaybackParams().setSpeed(speed).setPitch(1.0f)
      track.playbackParams = params
    } catch (_: Exception) {}
  }

  private fun computeRmsNormalized(pcm: ByteArray, offset: Int, length: Int): Float {
    var sumSq = 0.0
    var count = 0
    var i = offset
    val end = minOf(pcm.size - 1, offset + length - 1)
    while (i < end) {
      val sample = ((pcm[i + 1].toInt() shl 8) or (pcm[i].toInt() and 0xFF)).toShort().toDouble() / 32768.0
      sumSq += sample * sample
      count++
      i += 2
    }
    if (count == 0) return 0f
    val rms = sqrt(sumSq / count)
    // Speech RMS typically sits around 0.04..0.28 -> scale smoothly into 0..1
    return (rms * 3.8).toFloat().coerceIn(0f, 1f)
  }

  private fun setSpeaking(speaking: Boolean) {
    if (isSpeakingNow == speaking) return
    isSpeakingNow = speaking
    try {
      onSpeakingChange?.invoke(speaking)
    } catch (_: Exception) {}
  }

  private fun emitLevel(level: Float) {
    try {
      onAudioLevel?.invoke(level)
    } catch (_: Exception) {}
  }

  private fun requestAudioFocus() {
    synchronized(stateLock) {
      if (hasAudioFocus) return
      val ctx = appContext ?: return
      val am = ctx.getSystemService(AudioManager::class.java) ?: return
      try {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
          val attrs = AudioAttributes.Builder()
            .setUsage(AudioAttributes.USAGE_ASSISTANT)
            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
            .build()
          val req = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
            .setAudioAttributes(attrs)
            .setAcceptsDelayedFocusGain(false)
            .setOnAudioFocusChangeListener(focusListener)
            .build()
          val granted = am.requestAudioFocus(req) == AudioManager.AUDIOFOCUS_REQUEST_GRANTED
          if (granted) {
            focusRequest = req
            hasAudioFocus = true
          }
        } else {
          @Suppress("DEPRECATION")
          val granted = am.requestAudioFocus(
            focusListener,
            AudioManager.STREAM_MUSIC,
            AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK
          ) == AudioManager.AUDIOFOCUS_REQUEST_GRANTED
          hasAudioFocus = granted
        }
      } catch (e: Exception) {
        Log.w(TAG, "requestAudioFocus error: ${e.message}")
      }
    }
  }

  private fun abandonAudioFocus() {
    synchronized(stateLock) {
      if (!hasAudioFocus) return
      val ctx = appContext ?: return
      val am = ctx.getSystemService(AudioManager::class.java) ?: return
      try {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
          focusRequest?.let { am.abandonAudioFocusRequest(it) }
          focusRequest = null
        } else {
          @Suppress("DEPRECATION")
          am.abandonAudioFocus(focusListener)
        }
      } catch (_: Exception) {}
      hasAudioFocus = false
    }
  }
}
