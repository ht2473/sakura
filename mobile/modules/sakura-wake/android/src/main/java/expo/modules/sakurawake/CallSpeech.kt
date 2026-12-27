package expo.modules.sakurawake

import android.Manifest
import android.annotation.TargetApi
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.media.AudioManager
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.speech.RecognitionListener
import android.speech.RecognitionSupport
import android.speech.RecognitionSupportCallback
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import android.widget.Button
import android.widget.CheckBox
import android.widget.LinearLayout
import android.widget.TextView

/** Android 13 added installed-language checks. No generic recognizer, remote fallback or model download. */
@TargetApi(33)
internal class CallSpeech(
  private val activity: Activity,
  private val contact: PhoneContact,
  private val epoch: Long,
  private val focused: () -> Boolean,
  private val approved: () -> Unit
) : RecognitionListener {
  private val handler = Handler(Looper.getMainLooper())
  private var engine: SpeechRecognizer? = null
  private var challenge: CallChallenge? = null
  private var started = false
  private var closed = false
  private var ready = false
  private val status = TextView(activity)
  private val listen = Button(activity)
  private val watchdog = object : Runnable {
    override fun run() {
      if (!valid()) cancel() else handler.postDelayed(this, 200)
    }
  }

  fun controls(): LinearLayout {
    val trusted = PhoneQuick.trusts(activity, contact)
    listen.text = "Слушать подтверждение"
    listen.isEnabled = trusted
    listen.setOnClickListener { start() }
    val choice = CheckBox(activity).apply {
      text = "Разрешить голосовое подтверждение этому контакту"
      isChecked = trusted
      setOnCheckedChangeListener { _, enabled ->
        if (!focused()) return@setOnCheckedChangeListener
        PhoneQuick.trust(activity, contact, enabled, epoch)
        if (!enabled && started) cancel()
        listen.isEnabled = enabled && !started && !closed
      }
    }
    return LinearLayout(activity).apply {
      orientation = LinearLayout.VERTICAL
      val gap = (16 * resources.displayMetrics.density).toInt()
      setPadding(gap, 0, gap, 0)
      addView(choice)
      addView(listen)
      addView(status)
    }
  }

  private fun valid() = !closed && epoch == PhoneQuick.contactEpoch && focused() && PhoneQuick.trusts(activity, contact) &&
    activity.checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED &&
    !SakuraTtsPlayer.isSpeaking() && PhoneQuick.wakeListening?.invoke() != true &&
    activity.getSystemService(AudioManager::class.java)?.let { it.mode == AudioManager.MODE_NORMAL && !it.isMusicActive } == true

  private fun start() {
    if (started || closed) return
    started = true
    listen.isEnabled = false
    if (!valid()) {
      cancel()
      status.text = "Остановите музыку, озвучку и ожидание голосовой команды или подтвердите кнопкой."
      return
    }
    status.text = "Проверяю локальную русскую модель…"
    handler.postDelayed(watchdog, 200)
    handler.postDelayed({ cancel() }, CallChallenge.TTL)
    val intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH)
      .putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
      .putExtra(RecognizerIntent.EXTRA_LANGUAGE, "ru-RU")
      .putExtra(RecognizerIntent.EXTRA_PREFER_OFFLINE, true)
      .putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, false)
      .putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1)
    try {
      val recognizer = SpeechRecognizer.createOnDeviceSpeechRecognizer(activity)
      engine = recognizer
      recognizer.setRecognitionListener(this)
      recognizer.checkRecognitionSupport(intent, activity.mainExecutor, object : RecognitionSupportCallback {
        override fun onSupportResult(support: RecognitionSupport) {
          if (!valid() || support.installedOnDeviceLanguages.none {
              it.equals("ru-RU", true) || it.equals("ru", true)
            }) {
            cancel()
            status.text = "Нет доступной локальной модели русского языка. Подтвердите кнопкой."
            return
          }
          try {
            recognizer.startListening(intent)
          } catch (_: RuntimeException) { cancel() }
        }
        override fun onError(error: Int) = cancel()
      })
    } catch (_: RuntimeException) { cancel() }
  }

  override fun onReadyForSpeech(params: Bundle?) {
    if (!valid() || ready) return cancel()
    ready = true
    val generated = CallChallenge.create(SystemClock.elapsedRealtime())
    challenge = generated
    status.text = "Слушаю. Чтобы позвонить, скажите «${generated.phrase}»"
  }

  override fun onResults(results: Bundle?) {
    val options = results?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION).orEmpty()
    val accepted = challenge?.accept(options, SystemClock.elapsedRealtime(), valid() && ready) == true
    cancel()
    if (accepted) approved()
  }

  fun cancel() {
    if (closed) return
    closed = true
    challenge = null
    handler.removeCallbacksAndMessages(null)
    val recognizer = engine
    engine = null
    runCatching { recognizer?.cancel() }
    runCatching { recognizer?.destroy() }
    listen.isEnabled = false
    status.text = "Голосовое подтверждение завершено. Можно использовать кнопку «Позвонить»."
  }

  override fun onError(error: Int) = cancel()
  override fun onBeginningOfSpeech() {}
  override fun onRmsChanged(rmsdB: Float) {}
  override fun onBufferReceived(buffer: ByteArray?) {}
  override fun onEndOfSpeech() {}
  override fun onPartialResults(partialResults: Bundle?) {}
  override fun onEvent(eventType: Int, params: Bundle?) {}
}
