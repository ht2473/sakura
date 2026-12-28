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
  private val approved: () -> Unit,
  private val practice: Boolean = false,
  private val dismissed: () -> Unit = activity::finish
) {
  private val handler = Handler(Looper.getMainLooper())
  private var engine: SpeechRecognizer? = null
  private var turn: CallTurn? = null
  private var output: CallAnnouncement? = null
  private var speaking = false
  private var started = false
  private var closed = false
  private val enabledBeforeOpen = PhoneQuick.listenOnPrompt(activity, contact)
  private val announceBeforeOpen = contact.promptKey() in PhoneQuick.announcements(activity)
  private val shortBeforeOpen = contact.promptKey() in PhoneQuick.shortCalls(activity)
  private var automatic = false
  private var previousCode: String? = null
  private var canRepeat = false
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
    listen.text = if (practice) "Начать проверку без звонка" else "Слушать подтверждение"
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
      if (announce.isChecked && !started) {
        val answer = if (contact.promptKey() in PhoneQuick.shortCalls(activity)) "Набирай" else "Подтверждаю звонок"
        status.text = "При следующем запросе после озвучки скажите «$answer» и четыре цифры кода."
      }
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
      if (!practice) {
        addView(choice)
        addView(quick)
        addView(announce)
      }
      addView(listen)
      addView(status)
    }
  }

  fun refresh() {
    val trusted = PhoneQuick.trusts(activity, contact)
    listen.isEnabled = trusted && (!started || canRepeat) && !closed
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
    (turn?.challenge?.short != true || (PhoneQuick.listenOnPrompt(activity, contact) &&
      (practice || contact.promptKey() in PhoneQuick.shortCalls(activity)))) &&
    (turn?.spoken != true || contact.promptKey() in PhoneQuick.announcements(activity)) &&
    activity.checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED &&
    !SakuraTtsPlayer.isSpeaking() && PhoneQuick.wakeListening?.invoke() != true &&
    activity.getSystemService(AudioManager::class.java)?.let {
      it.mode == AudioManager.MODE_NORMAL && (speaking || !it.isMusicActive)
    } == true

  private fun start() {
    if (closed || (started && !canRepeat)) return
    canRepeat = false
    started = true
    listen.isEnabled = false
    if (!valid()) {
      cancel()
      status.text = "Для распознавания остановите музыку, озвучку и ожидание голосовой команды."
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
      recognizer.setRecognitionListener(Listener(recognizer))
      recognizer.checkRecognitionSupport(intent, activity.mainExecutor, object : RecognitionSupportCallback {
        override fun onSupportResult(support: RecognitionSupport) {
          if (engine !== recognizer) return
          if (!valid() || support.installedOnDeviceLanguages.none {
              it.equals("ru-RU", true) || it.equals("ru", true)
            }) {
            cancel()
            status.text = "Нет доступной локальной модели русского языка."
            return
          }
          prepareTurn(recognizer, intent)
        }
        override fun onError(error: Int) { if (engine === recognizer) cancel() }
      })
    } catch (_: RuntimeException) { cancel() }
  }

  private fun prepareTurn(recognizer: SpeechRecognizer, intent: Intent) {
    if (turn != null || !valid()) return cancel()
    val spoken = (automatic || practice) && announceBeforeOpen && announce.isChecked
    val short = enabledBeforeOpen && (practice || (automatic && shortBeforeOpen))
    val challenge = CallChallenge.create(SystemClock.elapsedRealtime(), short, previousCode)
    val attempt = CallTurn(challenge, spoken, second = previousCode != null)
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
      status.text = "Звук мультимедиа выключен. Код не озвучен."
      return
    }
    status.text = "Озвучиваю окончание номера и код. Микрофон пока выключен."
    val speaker = CallAnnouncement(eligible = { valid() && !audio.isMusicActive }) { done ->
      if (!done || !valid() || !attempt.finishedOutput(SystemClock.elapsedRealtime())) {
        cancel()
        status.text = "Не удалось озвучить код локально. Проверьте установленный русский голос."
      } else {
        handler.postDelayed({ openMic() }, CallTurn.QUIET_MS)
      }
    }
    output = speaker
    speaking = true
    speaker.start(activity, prompt)
  }

  private fun ready() {
    val attempt = turn ?: return cancel()
    if (!valid() || !attempt.ready(SystemClock.elapsedRealtime())) return cancel()
    // Neither the local prompt nor an accessibility announcement should read out a valid answer.
    val cue = "Слушаю. Код " + attempt.challenge.code.toList().joinToString(" ")
    status.contentDescription = cue
    status.text = when {
      attempt.spoken -> cue
      practice -> "Для проверки скажите «${attempt.challenge.phrase}»"
      else -> "Слушаю. Чтобы позвонить, скажите «${attempt.challenge.phrase}»"
    }
    if (attempt.spoken) status.performHapticFeedback(HapticFeedbackConstants.CONFIRM)
    status.post {
      if (!closed) status.requestRectangleOnScreen(Rect(0, 0, status.width, status.height), true)
    }
  }

  private fun results(results: Bundle?) {
    val options = results?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION).orEmpty()
    val result = turn?.finish(options, SystemClock.elapsedRealtime(), valid())
    when (result) {
      CallTurn.Result.DISMISS -> { cancel(); dismissed() }
      CallTurn.Result.ACCEPT -> { cancel(); approved() }
      CallTurn.Result.REPEAT -> offerRepeat(requested = true)
      else -> offerRepeat(requested = false)
    }
  }

  private fun offerRepeat(requested: Boolean) {
    val old = turn
    if (old == null || old.second || !valid()) return cancel()
    previousCode = old.challenge.code
    release()
    canRepeat = true
    listen.text = "Новый код"
    listen.isEnabled = !requested
    status.text = if (requested) "Готовлю новый код…" else "Нет подтверждения. Можно запросить ещё один код."
    if (requested) handler.postDelayed({ if (canRepeat && valid()) start() else cancel() }, 350)
  }

  private fun release() {
    val recognizer = engine
    engine = null
    turn?.close()
    turn = null
    speaking = false
    output?.close()
    output = null
    handler.removeCallbacksAndMessages(null)
    runCatching { recognizer?.cancel() }
    runCatching { recognizer?.destroy() }
    status.contentDescription = null
  }

  fun cancel() {
    if (closed) return
    closed = true
    canRepeat = false
    release()
    listen.isEnabled = false
    status.text = if (practice) "Проверка завершена. Звонка не было."
      else "Голосовое подтверждение завершено. Можно использовать кнопку «Позвонить»."
  }

  /** Android can deliver callbacks after cancel/destroy. Never apply them to the replacement code. */
  private inner class Listener(private val source: SpeechRecognizer) : RecognitionListener {
    override fun onReadyForSpeech(params: Bundle?) { if (engine === source) ready() }
    override fun onResults(results: Bundle?) { if (engine === source) this@CallSpeech.results(results) }
    override fun onError(error: Int) {
      if (engine !== source) return
      if (error == SpeechRecognizer.ERROR_NO_MATCH || error == SpeechRecognizer.ERROR_SPEECH_TIMEOUT)
        offerRepeat(requested = false)
      else cancel()
    }
    override fun onBeginningOfSpeech() {
      if (engine === source && (!valid() || turn?.speech(SystemClock.elapsedRealtime()) != true)) cancel()
    }
    override fun onRmsChanged(rmsdB: Float) {}
    override fun onBufferReceived(buffer: ByteArray?) {}
    override fun onEndOfSpeech() {}
    override fun onPartialResults(partialResults: Bundle?) {}
    override fun onEvent(eventType: Int, params: Bundle?) {}
  }
}
