package expo.modules.sakurawake

import android.content.Context
import android.media.AudioAttributes
import android.os.Handler
import android.os.Looper
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener

/** One local prompt. Refuse missing voices before setVoice can start a model download. */
internal class CallAnnouncement(
  private val eligible: () -> Boolean,
  private val finished: (Boolean) -> Unit
) {
  private val handler = Handler(Looper.getMainLooper())
  private var player: TextToSpeech? = null
  private var closed = false
  private val tag = "sakura-call-prompt"

  fun start(context: Context, prompt: String) {
    try {
      player = TextToSpeech(context.applicationContext) { status ->
        handler.post {
          if (closed) return@post
          val ok = status == TextToSpeech.SUCCESS && eligible() &&
            runCatching { player?.let { speak(it, prompt) } == true }.getOrDefault(false)
          if (!ok) complete(false)
        }
      }
    } catch (_: RuntimeException) { complete(false) }
  }

  private fun speak(tts: TextToSpeech, prompt: String): Boolean {
    val voice = tts.voices.firstOrNull {
      it.locale.language == "ru" && !it.isNetworkConnectionRequired &&
        TextToSpeech.Engine.KEY_FEATURE_NOT_INSTALLED !in it.features
    } ?: return false
    if (tts.setVoice(voice) != TextToSpeech.SUCCESS || tts.voice != voice) return false
    val attrs = AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
      .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build()
    if (tts.setAudioAttributes(attrs) != TextToSpeech.SUCCESS) return false
    val progress = object : UtteranceProgressListener() {
      override fun onStart(id: String?) {}
      override fun onDone(id: String?) { handler.post { complete(id == tag) } }
      @Deprecated("Required by UtteranceProgressListener")
      override fun onError(id: String?) { handler.post { complete(false) } }
      override fun onError(id: String?, error: Int) { handler.post { complete(false) } }
      override fun onStop(id: String?, interrupted: Boolean) { handler.post { complete(false) } }
    }
    if (tts.setOnUtteranceProgressListener(progress) != TextToSpeech.SUCCESS || !eligible()) return false
    return tts.speak(prompt, TextToSpeech.QUEUE_FLUSH, null, tag) == TextToSpeech.SUCCESS
  }

  private fun complete(ok: Boolean) {
    if (closed) return
    close()
    finished(ok)
  }

  fun close() {
    if (closed) return
    closed = true
    handler.removeCallbacksAndMessages(null)
    runCatching { player?.stop() }
    runCatching { player?.shutdown() }
    player = null
  }
}
