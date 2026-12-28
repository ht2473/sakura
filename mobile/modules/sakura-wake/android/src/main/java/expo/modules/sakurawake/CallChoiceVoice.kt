package expo.modules.sakurawake

import android.Manifest
import android.annotation.TargetApi
import android.app.Activity
import android.content.pm.PackageManager
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.speech.RecognitionListener
import android.speech.SpeechRecognizer
import android.widget.TextView

/** Separate one-shot recognizer. Selection never hands the microphone or a transcript to confirmation. */
@TargetApi(33)
internal class CallChoiceVoice(
  private val host: Activity,
  private val choice: CallChoice,
  private val status: TextView,
  private val focused: () -> Boolean,
  private val picked: (PhoneContact) -> Unit
) : RecognitionListener {
  private val handler = Handler(Looper.getMainLooper())
  private val attempt = choice.Attempt(SystemClock.elapsedRealtime())
  private var engine: SpeechRecognizer? = null
  private val watchdog = object : Runnable {
    override fun run() {
      if (valid()) handler.postDelayed(this, 200) else cancel()
    }
  }

  private fun valid() = engine != null && attempt.current(SystemClock.elapsedRealtime()) && focused() &&
    host.checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED &&
    PhoneTrusted.audioProblem(host) == null

  fun start() {
    if (!focused() || !attempt.current(SystemClock.elapsedRealtime())) return
    val problem = PhoneTrusted.voiceProblem(host) ?: PhoneTrusted.audioProblem(host)
    if (problem != null) {
      status.text = problem
      return
    }
    status.text = "Проверяю локальную русскую модель…"
    try {
      val recognizer = SpeechRecognizer.createOnDeviceSpeechRecognizer(host)
      engine = recognizer
      recognizer.setRecognitionListener(this)
      handler.postDelayed(watchdog, 200)
      CallInput.prepare(host, recognizer) { intent ->
        if (engine !== recognizer) return@prepare
        if (intent == null) return@prepare cancel("Нет доступной локальной модели русского языка.")
        if (!valid()) return@prepare cancel()
        try {
          recognizer.startListening(intent)
        } catch (_: RuntimeException) { cancel() }
      }
    } catch (_: RuntimeException) {
      cancel()
      status.text = "Не удалось открыть микрофон. Выберите строку вручную."
    }
  }

  fun cancel(message: String = "Прослушивание закончено. Выберите строку вручную.") {
    val recognizer = engine ?: return
    engine = null
    attempt.close()
    handler.removeCallbacksAndMessages(null)
    runCatching { recognizer.cancel() }
    runCatching { recognizer.destroy() }
    status.text = message
  }

  override fun onReadyForSpeech(params: Bundle?) {
    if (!valid() || !attempt.ready(SystemClock.elapsedRealtime())) return cancel()
    status.text = "Слушаю выбор номера. Можно сказать «Отмена»."
  }

  override fun onBeginningOfSpeech() {
    if (!valid() || !attempt.speech(SystemClock.elapsedRealtime())) cancel()
  }

  override fun onResults(results: Bundle?) {
    if (engine == null) return
    val words = results?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION).orEmpty()
    val answer = attempt.finish(words, SystemClock.elapsedRealtime(), valid())
    cancel("Не удалось однозначно выбрать номер. Нажмите на нужную строку.")
    if (!focused()) return
    when (answer) {
      CallChoice.Result.Dismiss -> host.finish()
      CallChoice.Result.Reject -> Unit
      is CallChoice.Result.Pick -> picked(answer.contact)
    }
  }

  override fun onError(error: Int) = cancel()
  override fun onRmsChanged(rmsdB: Float) {}
  override fun onBufferReceived(buffer: ByteArray?) {}
  override fun onEndOfSpeech() {}
  override fun onPartialResults(partialResults: Bundle?) {}
  override fun onEvent(eventType: Int, params: Bundle?) {}
}
