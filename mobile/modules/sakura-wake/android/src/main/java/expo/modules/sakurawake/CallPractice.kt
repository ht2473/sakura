package expo.modules.sakurawake

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.pm.PackageManager
import android.media.AudioManager
import android.os.Build
import android.speech.SpeechRecognizer
import android.view.WindowManager
import android.widget.Toast

/** Settings-only rehearsal. It has no PhoneRequest, dial intent or access to the actual call handler. */
internal object CallPractice {
  private fun AlertDialog.showPrivate() = apply {
    window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
    window?.decorView?.filterTouchesWhenObscured = true
    show()
  }

  fun choose(host: Activity, rows: List<PhoneContact>, epoch: Long) {
    val labels = rows.map { "${it.name}\n${it.number}" }.toTypedArray()
    AlertDialog.Builder(host).setTitle("Проверка голоса без звонка")
      .setItems(labels) { _, i ->
        if (PhoneTrusted.allowed(host) && epoch == PhoneQuick.contactEpoch) check(host, rows[i], epoch)
      }.setNegativeButton("Отмена", null).create().showPrivate()
  }

  private fun problem(host: Activity, contact: PhoneContact): String? {
    val audio = host.getSystemService(AudioManager::class.java)
    return when {
      Build.VERSION.SDK_INT < 33 -> "Для локального распознавания нужен Android 13 или новее."
      !PhoneQuick.trusts(host, contact) -> "Включите голосовое подтверждение на экране с этим номером."
      host.checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED ->
        "Разрешите Сакуре доступ к микрофону в настройках Android."
      !runCatching { SpeechRecognizer.isOnDeviceRecognitionAvailable(host) }.getOrDefault(false) ->
        "На телефоне нет локального распознавателя речи."
      !PhoneTrusted.audioFree(host) -> "Звуковой канал занят разговором или звонком."
      audio == null || audio.isMusicActive || SakuraTtsPlayer.isSpeaking() -> "Остановите музыку и озвучку."
      PhoneQuick.wakeListening?.invoke() == true -> "Приостановите ожидание голосовой команды."
      contact.promptKey() in PhoneQuick.announcements(host) && audio.getStreamVolume(AudioManager.STREAM_MUSIC) == 0 ->
        "Для озвучки кода включите звук мультимедиа."
      else -> null
    }
  }

  private fun check(host: Activity, contact: PhoneContact, epoch: Long) {
    val key = contact.promptKey()
    val short = key in PhoneQuick.shortCalls(host)
    val immediate = PhoneQuick.listenOnPrompt(host, contact)
    val speaks = key in PhoneQuick.announcements(host)
    val issue = problem(host, contact)
    val details = if (immediate) {
      "Для пробы скажите «Набирай» и четыре цифры кода. " +
        if (short) "Короткая фраза уже включена." else "Включить её можно после проверки."
    } else {
      "Скажите «Подтверждаю звонок» и код. Для короткой фразы включите «Сразу слушать код» на экране с номером."
    }
    val note = if (speaks) "Телефон произнесёт окончание номера и код вслух." else "Код появится на экране."
    val builder = AlertDialog.Builder(host).setTitle("Проверка без звонка")
      .setMessage("${contact.name}\n${contact.number}\n\n" + (issue ?: "$details\n$note"))
      .setNegativeButton("Закрыть", null)
    if (short) builder.setNeutralButton("Вернуть полную фразу", null)
    lateinit var dialog: AlertDialog
    var rehearsed = false
    fun ready() = !host.isDestroyed && !host.isFinishing && dialog.isShowing &&
      dialog.window?.decorView?.hasWindowFocus() == true && PhoneTrusted.allowed(host) &&
      epoch == PhoneQuick.contactEpoch && key in PhoneQuick.prompts(host)
    fun save(enabled: Boolean) {
      if (!ready() || (enabled && !rehearsed)) return dialog.dismiss()
      val button = dialog.getButton(if (enabled) AlertDialog.BUTTON_POSITIVE else AlertDialog.BUTTON_NEUTRAL)
      button.isEnabled = false
      Thread({
        val current = if (enabled) runCatching { PhoneTrusted.selected(host, key) }.getOrNull() else contact
        host.runOnUiThread {
          if (!ready() || (enabled && !rehearsed)) return@runOnUiThread dialog.dismiss()
          val saved = current == contact && PhoneQuick.setShortCall(host, contact, enabled, epoch)
          val message = when {
            !saved -> "Контакт или разрешение изменились. Проверьте номер заново."
            enabled -> "Короткая фраза включена только для этого номера."
            else -> "Снова используется полная фраза."
          }
          dialog.dismiss()
          Toast.makeText(host, message, Toast.LENGTH_LONG).show()
        }
      }, "SakuraCheckVoiceGrant").start()
    }
    val canEnable = issue == null && immediate && !short
    if (canEnable) builder.setPositiveButton("Включить «Набирай»", null)
    val speech = if (issue == null && Build.VERSION.SDK_INT >= 33) {
      CallSpeech(host, contact, epoch, focused = ::ready, practice = true,
        dismissed = { dialog.dismiss() }, approved = {
          if (ready()) {
            rehearsed = true
            dialog.setMessage("${contact.name}\n${contact.number}\n\nКод принят. Звонка не было.")
            if (canEnable) dialog.getButton(AlertDialog.BUTTON_POSITIVE).isEnabled = true
          }
        })
    } else null
    if (speech != null) builder.setView(speech.controls())
    dialog = builder.create().showPrivate()
    dialog.window?.decorView?.viewTreeObserver?.addOnWindowFocusChangeListener { focus ->
      if (!focus) {
        rehearsed = false
        if (canEnable) dialog.getButton(AlertDialog.BUTTON_POSITIVE).isEnabled = false
        speech?.cancel()
      }
    }
    dialog.setOnDismissListener { speech?.cancel() }
    if (canEnable) dialog.getButton(AlertDialog.BUTTON_POSITIVE).apply {
      filterTouchesWhenObscured = true
      isEnabled = false
      setOnClickListener { save(true) }
    }
    if (short) dialog.getButton(AlertDialog.BUTTON_NEUTRAL).setOnClickListener { save(false) }
  }
}
