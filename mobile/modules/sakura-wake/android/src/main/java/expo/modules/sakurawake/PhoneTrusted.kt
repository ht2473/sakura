package expo.modules.sakurawake

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.database.Cursor
import android.media.AudioManager
import android.os.Build
import android.os.CancellationSignal
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.ContactsContract.CommonDataKinds.Phone
import android.speech.SpeechRecognizer
import android.view.WindowManager
import android.widget.Button
import android.widget.LinearLayout
import android.widget.Toast
import java.util.concurrent.FutureTask
import java.util.concurrent.TimeUnit

/** Local shortcuts only bring up the regular confirmation on an already visible Sakura screen. */
internal object PhoneTrusted {
  const val EXTRA_PROMPT = "sakura.confirm_contact"
  const val EXTRA_CHOICES = "sakura.choose_contact"
  val fields = arrayOf(Phone.DISPLAY_NAME, Phone.NUMBER, Phone._ID, Phone.CONTACT_ID, Phone.TYPE)

  fun parse(cursor: Cursor): PhoneContact? = with(cursor) {
    val number = PhoneRequest.number(getString(1).orEmpty()) ?: return null
    PhoneContact(getLong(2), getLong(3), getString(0).orEmpty(), number, getInt(4) == Phone.TYPE_MOBILE)
  }

  fun configured(ctx: Context) = Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q &&
    ctx.checkSelfPermission(Manifest.permission.READ_CONTACTS) == PackageManager.PERMISSION_GRANTED &&
    ctx.checkSelfPermission(Manifest.permission.CALL_PHONE) == PackageManager.PERMISSION_GRANTED &&
    SakuraNativeTransport.directCallsAllowed()

  fun allowed(ctx: Context) = configured(ctx) && PhoneQuick.unlocked(ctx)

  /** Configuration only. No Contacts query, recording, model download or disclosure of which row. */
  fun voiceReady(ctx: Context) = configured(ctx) && PhoneQuick.voices(ctx).isNotEmpty() &&
    voiceProblem(ctx) == null

  fun voiceProblem(ctx: Context): String? = when {
    Build.VERSION.SDK_INT < 33 -> "Для локального распознавания нужен Android 13 или новее."
    ctx.checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED ->
      "Для голоса разрешите Сакуре доступ к микрофону в настройках Android."
    !runCatching { SpeechRecognizer.isOnDeviceRecognitionAvailable(ctx) }.getOrDefault(false) ->
      "На телефоне нет локального распознавателя речи."
    else -> null
  }

  /** Do not request call-log or phone-state access just to guard against a busy audio route. */
  fun audioFree(ctx: Context) = ctx.getSystemService(AudioManager::class.java)?.mode == AudioManager.MODE_NORMAL

  fun audioProblem(ctx: Context): String? {
    val audio = ctx.getSystemService(AudioManager::class.java)
    return when {
      audio == null || audio.mode != AudioManager.MODE_NORMAL -> "Звуковой канал занят разговором или звонком."
      audio.isMusicActive || SakuraTtsPlayer.isSpeaking() -> "Остановите музыку и озвучку."
      PhoneQuick.wakeListening?.invoke() == true -> "Приостановите ожидание голосовой команды."
      else -> null
    }
  }

  /** Recheck a candidate selected by speech, including a row not saved as a shortcut. */
  fun readRow(ctx: Context, contact: PhoneContact): PhoneContact? {
    if (!allowed(ctx)) return null
    return ctx.contentResolver.query(Phone.CONTENT_URI, fields, "${Phone._ID} = ?",
      arrayOf(contact.rowId.toString()), null)?.use {
      if (it.count == 1 && it.moveToFirst()) parse(it) else null
    }
  }

  /** Read only opted-in phone rows. No cached names or numbers, no lookup while locked. */
  private fun current(ctx: Context, keys: Set<String>, signal: CancellationSignal? = null): Map<String, PhoneContact> {
    val ids = keys.mapNotNull { it.substringBefore(':').toLongOrNull() }
      .distinct().take(24).map(Long::toString).toTypedArray()
    if (ids.isEmpty() || !allowed(ctx)) return emptyMap()
    val found = mutableMapOf<String, PhoneContact>()
    val where = Phone._ID + " IN (" + ids.joinToString(",") { "?" } + ")"
    ctx.contentResolver.query(Phone.CONTENT_URI, fields, where, ids, null, signal)?.use { cursor ->
      while (cursor.moveToNext() && found.size < ids.size) {
        val contact = parse(cursor) ?: continue
        val key = contact.promptKey()
        if (key in keys && contact.directTarget(contact, true, true) != null) found[key] = contact
      }
    }
    return found
  }

  private fun <T> onMain(work: () -> T): T {
    val task = FutureTask<T> { work() }
    Handler(Looper.getMainLooper()).post(task)
    return try { task.get(500, TimeUnit.MILLISECONDS) } finally { task.cancel(false) }
  }

  fun selected(ctx: Context, key: String): PhoneContact? {
    if (key.isEmpty() || key !in PhoneQuick.prompts(ctx)) return null
    return current(ctx, setOf(key))[key]
  }

  private fun host() = PhoneQuick.foreground?.invoke()?.takeIf {
    !it.isDestroyed && !it.isFinishing && it.hasWindowFocus() && SakuraNativeTransport.phoneUiActive()
  }

  fun prompt(ctx: Context, req: PhoneRequest): Boolean {
    if (req.action != "phone.dial" || PhoneRequest.number(req.arg) != null ||
        !SakuraNativeTransport.phoneUiActive() || !allowed(ctx) ||
        !SakuraNativeTransport.isPhoneRequestActive(req) || Looper.myLooper() == Looper.getMainLooper()) return false
    val keys = PhoneQuick.prompts(ctx)
    if (keys.isEmpty()) return false
    val alias = PhoneQuick.alias(ctx, req)
    if (alias != null && alias !in keys) return false
    val activity = onMain(::host) ?: return false
    val signal = CancellationSignal()
    val main = Handler(Looper.getMainLooper())
    val timeout = Runnable { signal.cancel() }
    main.postDelayed(timeout, 800)
    val contacts = try {
      current(ctx, if (alias == null) keys else setOf(alias), signal).values.filter {
        it.matchesPrompt(req, keys, SystemClock.elapsedRealtime(), alias)
      }
    } finally { main.removeCallbacks(timeout) }
    val one = contacts.singleOrNull()
    if (one == null && (alias != null || CallChoice.create(contacts)?.allowPrompt(req, keys) != true))
      return false
    return onMain {
      val currentKeys = PhoneQuick.prompts(ctx)
      if (signal.isCanceled || host() !== activity || !SakuraNativeTransport.isPhoneRequestActive(req) ||
          !allowed(ctx) || PhoneQuick.alias(ctx, req) != alias ||
          contacts.any { !it.matchesPrompt(req, currentKeys, SystemClock.elapsedRealtime(), alias) })
        return@onMain false
      val screen = Intent(activity, PhoneActionActivity::class.java).setAction(req.id)
      if (one != null) screen.putExtra(EXTRA_PROMPT, one.promptKey())
      else screen.putStringArrayListExtra(EXTRA_CHOICES, ArrayList(contacts.map { it.promptKey() }))
      activity.startActivity(screen)
      true
    }
  }

  fun configure(host: Activity?): Boolean {
    if (host == null || host.isDestroyed || host.isFinishing || !PhoneQuick.unlocked(host)) return false
    val prompts = PhoneQuick.prompts(host)
    val voices = PhoneQuick.voices(host)
    val listeners = PhoneQuick.listeners(host)
    val announcements = PhoneQuick.announcements(host)
    val shortCalls = PhoneQuick.shortCalls(host)
    val epoch = PhoneQuick.contactEpoch
    val keys = prompts.toList() + voices.toList() + listeners.toList()
    Thread({
      val contacts = runCatching { current(host, keys.toSet()) }.getOrDefault(emptyMap())
      host.runOnUiThread {
        if (host.isFinishing || host.isDestroyed || !host.hasWindowFocus() || !PhoneQuick.unlocked(host) ||
            PhoneQuick.prompts(host) != prompts || PhoneQuick.voices(host) != voices ||
            PhoneQuick.listeners(host) != listeners || epoch != PhoneQuick.contactEpoch) return@runOnUiThread
        val builder = AlertDialog.Builder(host).setTitle("Доверенные контакты")
          .setNegativeButton("Закрыть", null)
          .setNeutralButton("Сбросить всё") { _, _ ->
            PhoneQuick.forgetContacts(host)
            Toast.makeText(host, "Разрешения контактов сброшены", Toast.LENGTH_SHORT).show()
          }
        val eligible = prompts.mapNotNull(contacts::get)
        val edit = Button(host).apply {
          text = "Обращения для звонков"
          filterTouchesWhenObscured = true
        }
        val practice = Button(host).apply {
          text = "Проверить голос без звонка"
          filterTouchesWhenObscured = true
        }
        if (eligible.isNotEmpty()) builder.setView(LinearLayout(host).apply {
          orientation = LinearLayout.VERTICAL
          addView(edit)
          addView(practice)
        })
        if (keys.isEmpty()) {
          builder.setMessage("Включите звонки из Сакуры и запросите звонок по имени. На экране с номером отметьте " +
            "быстрое подтверждение и нажмите «Отмена». Сакура запомнит выбор без звонка.")
        } else {
          val rows = keys.mapIndexed { i, key ->
            val contact = contacts[key] ?: contacts.values.firstOrNull { it.voiceKey() == key }
            val kind = when {
              i < prompts.size -> "Быстрый экран"
              i < prompts.size + voices.size -> "Голос"
              key in shortCalls -> "Короткая фраза «Набирай»"
              key in announcements -> "Слушать и озвучивать код"
              else -> "Сразу слушать код"
            }
            if (contact == null) kind + " · запись №" + (i + 1) + " недоступна"
            else kind + " · " + contact.name + "\n" + contact.number
          }
          val checked = BooleanArray(keys.size) { true }
          builder.setMultiChoiceItems(rows.toTypedArray(), checked) { _, i, on ->
            checked[i] = on
            edit.isEnabled = checked.all { it }
            practice.isEnabled = edit.isEnabled
          }
            .setPositiveButton("Сохранить") { _, _ ->
              val removed = keys.indices.filterNot { checked[it] }
              PhoneQuick.removeContacts(host,
                removed.filter { it < prompts.size }.map { keys[it] }.toSet(),
                removed.filter { it - prompts.size in voices.indices }.map { keys[it] }.toSet(),
                removed.filter { it >= prompts.size + voices.size }.map { keys[it] }.toSet())
            }
        }
        builder.create().apply {
          window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
          window?.decorView?.filterTouchesWhenObscured = true
          edit.setOnClickListener {
            if (window?.decorView?.hasWindowFocus() == true && PhoneTrusted.allowed(host) &&
                epoch == PhoneQuick.contactEpoch) {
              dismiss()
              ContactAliasEditor.choose(host, eligible, epoch)
            }
          }
          practice.setOnClickListener {
            if (window?.decorView?.hasWindowFocus() == true && PhoneTrusted.allowed(host) &&
                epoch == PhoneQuick.contactEpoch) {
              dismiss()
              CallPractice.choose(host, eligible, epoch)
            }
          }
          show()
        }
      }
    }, "SakuraTrustedContacts").start()
    return true
  }
}
