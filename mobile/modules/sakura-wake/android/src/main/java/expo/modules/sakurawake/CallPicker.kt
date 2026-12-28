package expo.modules.sakurawake

import android.app.Activity
import android.app.AlertDialog
import android.os.Build
import android.os.SystemClock
import android.view.WindowManager
import android.widget.TextView
import android.widget.Toast

/** A tap on a row keeps the ordinary flow. Voice selection only opens a fresh number review. */
internal class CallPicker(
  private val host: Activity,
  private val request: PhoneRequest,
  private val choices: CallChoice,
  private val epoch: Long,
  private val active: () -> Boolean,
  private val review: (PhoneContact, Boolean, Long?) -> Unit
) {
  private lateinit var screen: AlertDialog
  private var input: CallChoiceVoice? = null
  private var verifying = false
  private var closed = false
  private val status = TextView(host)

  private fun current() = !closed && screen.isShowing &&
    screen.window?.decorView?.hasWindowFocus() == true && active() && epoch == PhoneQuick.contactEpoch &&
    PhoneTrusted.allowed(host) && PhoneQuick.alias(host, request) == null

  private fun combined() = choices.allowCode(request, choices.rows.filter {
    PhoneQuick.listenOnPrompt(host, it)
  }.map { it.promptKey() }.toSet())

  fun show(): AlertDialog {
    val favorites = PhoneQuick.prompts(host)
    val labels = choices.rows.mapIndexed { index, contact ->
      val star = if (contact.promptKey() in favorites) "★ " else ""
      "${index + 1}. $star${contact.name}\n${contact.number}"
    }.toTypedArray()
    val issue = PhoneTrusted.voiceProblem(host)
    val withCode = issue == null && combined()
    val hint = if (withCode) "После выбора Сакура отдельно запросит код." else "Звонок подтвердите отдельно."
    val gap = (16 * host.resources.displayMetrics.density).toInt()
    status.setPadding(gap, gap / 2, gap, gap / 2)
    status.text = issue ?: "Скажите «Выбираю второй» или «Выбираю окончание» и четыре цифры. $hint"
    // Accessibility output must not play an accepted command while recognition is starting.
    if (issue == null) status.contentDescription = "Скажите слово «Выбираю» и номер строки. $hint"
    val builder = AlertDialog.Builder(host).setTitle("Выберите контакт · ${request.arg}")
      .setItems(labels) { _, i ->
        if (!verifying && current()) {
          closed = true
          input?.cancel()
          review(choices.rows[i], false, null)
        } else host.finish()
      }
      .setView(status)
      .setNegativeButton("Отмена") { _, _ -> host.finish() }
      .setOnCancelListener { host.finish() }
    if (issue == null) builder.setNeutralButton(if (withCode) "Выбор и код голосом" else "Выбрать голосом", null)
    screen = builder.create()
    screen.window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
    screen.window?.decorView?.filterTouchesWhenObscured = true
    screen.setOnDismissListener { closed = true; input?.cancel() }
    screen.show()
    screen.window?.decorView?.viewTreeObserver?.addOnWindowFocusChangeListener { focus ->
      if (!focus) stop()
    }
    if (issue == null && Build.VERSION.SDK_INT >= 33) screen.getButton(AlertDialog.BUTTON_NEUTRAL).apply {
      filterTouchesWhenObscured = true
      setOnClickListener {
        if (!current() || verifying || input != null) return@setOnClickListener
        status.contentDescription = null
        val problem = PhoneTrusted.audioProblem(host)
        if (problem != null) {
          status.text = problem
          return@setOnClickListener
        }
        isEnabled = false
        val listener = CallChoiceVoice(host, choices, status, focused = { current() && !verifying }) {
          verify(it, withCode)
        }
        input = listener
        listener.start()
      }
    }
    return screen
  }

  fun stop() {
    input?.cancel()
    if (verifying && !closed) {
      closed = true
      host.finish()
    }
  }

  private fun verify(contact: PhoneContact, withCode: Boolean) {
    if (verifying || !current()) return
    verifying = true
    screen.listView.isEnabled = false
    status.text = "Сверяю выбранную запись…"
    val selectedAt = SystemClock.elapsedRealtime()
    status.postDelayed({
      if (verifying && !closed) stop()
    }, CallConsent.TTL)
    Thread({
      val row = runCatching { PhoneTrusted.readRow(host, contact) }.getOrNull()
      host.runOnUiThread {
        if (closed) return@runOnUiThread
        if (!current() || row != contact || SystemClock.elapsedRealtime() - selectedAt !in 0L until CallConsent.TTL ||
            (withCode && !combined())) {
          Toast.makeText(host, "Не удалось сверить номер. Повторите запрос.", Toast.LENGTH_SHORT).show()
          return@runOnUiThread stop()
        }
        closed = true
        screen.dismiss()
        review(contact, withCode, selectedAt)
      }
    }, "SakuraCheckVoiceChoice").start()
  }
}
