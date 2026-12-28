package expo.modules.sakurawake

import android.Manifest
import android.annotation.TargetApi
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Rect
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
import android.view.HapticFeedbackConstants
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
  private var turn: CallTurn? = null
  private var output: CallAnnouncement? = null
  private var speaking = false
  private var started = false
  private var closed = false
  private val enabledBeforeOpen = PhoneQuick.listenOnPrompt(activity, contact)
  private val announceBeforeOpen = contact.promptKey() in PhoneQuick.announcements(activity)
  private var automatic = false
  private val status = TextView(activity)
  private val listen = Button(activity)
  private val quick = CheckBox(activity)
  private val announce = CheckBox(activity)
  private val watchdog = object : Runnable {
    override fun run() {
      if (!valid()) cancel() else handler.postDelayed(this, 200)
    }
  }

  fun controls(): LinearLayout {
    val trusted = PhoneQuick.trusts(activity, contact)
    listen.text = "Слушать подтверждение"
    listen.filterTouchesWhenObscured = true
    listen.isEnabled = trusted
    listen.setOnClickListener { start() }
    quick.text = "Сразу слушать код при быстром показе этого номера"
    quick.filterTouchesWhenObscured = true
    quick.isChecked = enabledBeforeOpen
    quick.setOnClickListener {
      if (!focused() || !PhoneQuick.setListenOnPrompt(activity, contact, quick.isChecked, epoch))
        quick.isChecked = false
      if (automatic && !quick.isChecked) cancel()
      refresh()
    }
    announce.text = "Озвучивать последние 4 цифры номера и код при быстром показе. Их услышат окружающие."
    announce.filterTouchesWhenObscured = true
    announce.setOnClickListener {
      if (!focused() || !PhoneQuick.setAnnouncement(activity, contact, announce.isChecked, epoch))
        announce.isChecked = false
      if (!announce.isChecked && turn?.spoken == true) cancel()
      if (announce.isChecked && !started)
        status.text = "При следующем запросе после озвучки скажите «Подтверждаю звонок» и четыре цифры кода."
    }
    val choice = CheckBox(activity).apply {
      text = "Разрешить голосовое подтверждение этому контакту"
      filterTouchesWhenObscured = true
      isChecked = trusted
      setOnCheckedChangeListener { _, enabled ->
        if (!focused()) return@setOnCheckedChangeListener
        PhoneQuick.trust(activity, contact, enabled, epoch)
        if (!enabled && started) cancel()
        refresh()
      }
    }
    refresh()
    return LinearLayout(activity).apply {
      orientation = LinearLayout.VERTICAL
      val gap = (16 * resources.displayMetrics.density).toInt()
      setPadding(gap, 0, gap, 0)
      addView(choice)
      addView(quick)
      addView(announce)
      addView(listen)
      addView(status)
    }
  }

  fun refresh() {
    val trusted = PhoneQuick.trusts(activity, contact)
    listen.isEnabled = trusted && !started && !closed
    quick.isEnabled = trusted && contact.promptKey() in PhoneQuick.prompts(activity)
    quick.isChecked = PhoneQuick.listenOnPrompt(activity, contact)
    announce.isEnabled = quick.isChecked
    announce.isChecked = quick.isChecked && contact.promptKey() in PhoneQuick.announcements(activity)
  }

  /** Only a visible, recently opened trusted prompt with a previous local opt-in. */
  fun startOnPrompt(request: PhoneRequest) {
    val now = SystemClock.elapsedRealtime()
    if (started || closed || !focused() || !contact.mayStartVoice(request, PhoneQuick.prompts(activity),
        now, PhoneQuick.alias(activity, request), enabledBeforeOpen,
        PhoneQuick.listenOnPrompt(activity, contact))) return
    // Let Sakura finish its acknowledgement. Never record the acknowledgement itself.
    if ((SakuraTtsPlayer.isSpeaking() || PhoneQuick.wakeListening?.invoke() == true) &&
      now - request.created < 4000L) {
      status.text = "Жду освобождения микрофона и окончания озвучки."
      handler.postDelayed({ startOnPrompt(request) }, 200)
      return
    }
    if (!valid()) {
      status.text = "Для голоса остановите музыку, озвучку и ожидание команды, затем нажмите «Слушать подтверждение»."
      return
    }
    automatic = true
    start()
  }

  private fun valid() = !closed && epoch == PhoneQuick.contactEpoch && focused() && PhoneQuick.trusts(activity, contact) &&
    (!automatic || PhoneQuick.listenOnPrompt(activity, contact)) &&
    (turn?.spoken != true || contact.promptKey() in PhoneQuick.announcements(activity)) &&
    activity.checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED &&
    !SakuraTtsPlayer.isSpeaking() && PhoneQuick.wakeListening?.invoke() != true &&
    activity.getSystemService(AudioManager::class.java)?.let {
      it.mode == AudioManager.MODE_NORMAL && (speaking || !it.isMusicActive)
    } == true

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
          prepareTurn(recognizer, intent)
        }
        override fun onError(error: Int) = cancel()
      })
    } catch (_: RuntimeException) { cancel() }
  }

  private fun prepareTurn(recognizer: SpeechRecognizer, intent: Intent) {
    if (turn != null || !valid()) return cancel()
    val spoken = automatic && announceBeforeOpen && announce.isChecked
    val attempt = CallTurn(CallChallenge.create(SystemClock.elapsedRealtime()), spoken)
    turn = attempt
    fun openMic() {
      speaking = false
      if (!valid() || !attempt.openMic(SystemClock.elapsedRealtime())) return cancel()
      try {
        recognizer.startListening(intent)
      } catch (_: RuntimeException) { cancel() }
    }
    if (!spoken) return openMic()
    val prompt = attempt.challenge.announcement(contact) ?: return cancel()
    val audio = activity.getSystemService(AudioManager::class.java)
    if (audio == null || audio.getStreamVolume(AudioManager.STREAM_MUSIC) == 0) {
      cancel()
      status.text = "Звук выключен. Для вызова используйте кнопку."
      return
    }
    status.text = "Озвучиваю окончание номера и код. Микрофон пока выключен."
    val speaker = CallAnnouncement(eligible = { valid() && !audio.isMusicActive }) { done ->
      if (!done || !valid() || !attempt.finishedOutput(SystemClock.elapsedRealtime())) {
        cancel()
        status.text = "Не удалось озвучить код локально. Подтвердите кнопкой."
      } else {
        handler.postDelayed({ openMic() }, CallTurn.QUIET_MS)
      }
    }
    output = speaker
    speaking = true
    speaker.start(activity, prompt)
  }

  override fun onReadyForSpeech(params: Bundle?) {
    val attempt = turn ?: return cancel()
    if (!valid() || !attempt.ready(SystemClock.elapsedRealtime())) return cancel()
    // Neither the local prompt nor an accessibility announcement should read out a valid answer.
    val cue = "Слушаю. Код " + attempt.challenge.code.toList().joinToString(" ")
    status.contentDescription = cue
    status.text = if (attempt.spoken) cue else "Слушаю. Чтобы позвонить, скажите «${attempt.challenge.phrase}»"
    if (attempt.spoken) status.performHapticFeedback(HapticFeedbackConstants.CONFIRM)
    status.post {
      if (!closed) status.requestRectangleOnScreen(Rect(0, 0, status.width, status.height), true)
    }
  }

  override fun onResults(results: Bundle?) {
    val options = results?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION).orEmpty()
    val result = turn?.finish(options, SystemClock.elapsedRealtime(), valid())
    cancel()
    if (result == CallTurn.Result.DISMISS) activity.finish()
    else if (result == CallTurn.Result.ACCEPT) approved()
  }

  fun cancel() {
    if (closed) return
    closed = true
    turn?.close()
    turn = null
    output?.close()
    output = null
    handler.removeCallbacksAndMessages(null)
    val recognizer = engine
    engine = null
    runCatching { recognizer?.cancel() }
    runCatching { recognizer?.destroy() }
    listen.isEnabled = false
    status.contentDescription = null
    status.text = "Голосовое подтверждение завершено. Можно использовать кнопку «Позвонить»."
  }

  override fun onError(error: Int) = cancel()
  override fun onBeginningOfSpeech() {
    if (!valid() || turn?.speech(SystemClock.elapsedRealtime()) != true) cancel()
  }
  override fun onRmsChanged(rmsdB: Float) {}
  override fun onBufferReceived(buffer: ByteArray?) {}
  override fun onEndOfSpeech() {}
  override fun onPartialResults(partialResults: Bundle?) {}
  override fun onEvent(eventType: Int, params: Bundle?) {}
}
