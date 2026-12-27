package expo.modules.sakurawake

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.database.Cursor
import android.os.Build
import android.os.CancellationSignal
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.ContactsContract.CommonDataKinds.Phone
import android.view.WindowManager
import android.widget.Toast
import java.util.concurrent.FutureTask
import java.util.concurrent.TimeUnit

/** Local shortcuts only bring up the regular confirmation on an already visible Sakura screen. */
internal object PhoneTrusted {
  const val EXTRA_PROMPT = "sakura.confirm_contact"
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

  private fun host() = PhoneQuick.foreground?.invoke()?.takeIf {
    !it.isDestroyed && !it.isFinishing && it.hasWindowFocus() && SakuraNativeTransport.phoneUiActive()
  }

  fun prompt(ctx: Context, req: PhoneRequest): Boolean {
    if (req.action != "phone.dial" || PhoneRequest.number(req.arg) != null ||
        !SakuraNativeTransport.phoneUiActive() || !allowed(ctx) ||
        !SakuraNativeTransport.isPhoneRequestActive(req) || Looper.myLooper() == Looper.getMainLooper()) return false
    val keys = PhoneQuick.prompts(ctx)
    if (keys.isEmpty()) return false
    val activity = onMain(::host) ?: return false
    val signal = CancellationSignal()
    val main = Handler(Looper.getMainLooper())
    val timeout = Runnable { signal.cancel() }
    main.postDelayed(timeout, 800)
    val contact = try {
      current(ctx, keys, signal).values.singleOrNull {
        it.matchesPrompt(req, keys, SystemClock.elapsedRealtime())
      }
    } finally { main.removeCallbacks(timeout) } ?: return false
    return onMain {
      if (signal.isCanceled || host() !== activity || !SakuraNativeTransport.isPhoneRequestActive(req) ||
          !allowed(ctx) || !contact.matchesPrompt(req, PhoneQuick.prompts(ctx), SystemClock.elapsedRealtime()))
        return@onMain false
      activity.startActivity(Intent(activity, PhoneActionActivity::class.java).setAction(req.id)
        .putExtra(EXTRA_PROMPT, contact.promptKey()))
      true
    }
  }

  fun configure(host: Activity?): Boolean {
    if (host == null || host.isDestroyed || host.isFinishing || !PhoneQuick.unlocked(host)) return false
    val prompts = PhoneQuick.prompts(host)
    val voices = PhoneQuick.voices(host)
    val keys = prompts.toList() + voices.toList()
    Thread({
      val contacts = runCatching { current(host, keys.toSet()) }.getOrDefault(emptyMap())
      host.runOnUiThread {
        if (host.isFinishing || host.isDestroyed || !host.hasWindowFocus() || !PhoneQuick.unlocked(host) ||
            PhoneQuick.prompts(host) != prompts || PhoneQuick.voices(host) != voices) return@runOnUiThread
        val builder = AlertDialog.Builder(host).setTitle("Доверенные контакты")
          .setNegativeButton("Закрыть", null)
          .setNeutralButton("Сбросить всё") { _, _ ->
            PhoneQuick.forgetContacts(host)
            Toast.makeText(host, "Разрешения контактов сброшены", Toast.LENGTH_SHORT).show()
          }
        if (keys.isEmpty()) {
          builder.setMessage("Включите звонки из Сакуры и запросите звонок по имени. На экране с номером отметьте " +
            "быстрое подтверждение и нажмите «Отмена». Сакура запомнит выбор без звонка.")
        } else {
          val rows = keys.mapIndexed { i, key ->
            val contact = contacts[key] ?: contacts.values.firstOrNull { it.voiceKey() == key }
            val kind = if (i < prompts.size) "Быстрый экран" else "Голос"
            if (contact == null) kind + " · запись №" + (i + 1) + " недоступна"
            else kind + " · " + contact.name + "\n" + contact.number
          }
          val checked = BooleanArray(keys.size) { true }
          builder.setMultiChoiceItems(rows.toTypedArray(), checked) { _, i, on -> checked[i] = on }
            .setPositiveButton("Сохранить") { _, _ ->
              val removed = keys.indices.filterNot { checked[it] }
              PhoneQuick.removeContacts(host,
                removed.filter { it < prompts.size }.map { keys[it] }.toSet(),
                removed.filter { it >= prompts.size }.map { keys[it] }.toSet())
            }
        }
        builder.create().apply {
          window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
          window?.decorView?.filterTouchesWhenObscured = true
          show()
        }
      }
    }, "SakuraTrustedContacts").start()
    return true
  }
}
