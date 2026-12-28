package expo.modules.sakurawake

import android.app.Activity
import android.app.AlertDialog
import android.text.Editable
import android.text.InputFilter
import android.text.InputType
import android.text.TextWatcher
import android.view.View
import android.view.WindowManager
import android.view.inputmethod.EditorInfo
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast

/** Entry through the local trusted contacts dialog only. No calling intent in this flow. */
internal object ContactAliasEditor {
  private fun AlertDialog.showPrivate() = apply {
    window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
    window?.decorView?.filterTouchesWhenObscured = true
    show()
  }

  fun choose(host: Activity, rows: List<PhoneContact>, epoch: Long) {
    val assigned = PhoneQuick.aliases(host).map { it.substringBefore('|') }.toSet()
    val labels = rows.map {
      val note = if (it.promptKey() in assigned) " · есть обращение" else ""
      "${it.name}\n${it.number}$note"
    }
    AlertDialog.Builder(host).setTitle("К какому номеру привязать обращение?")
      .setItems(labels.toTypedArray()) { _, i ->
        if (epoch == PhoneQuick.contactEpoch && PhoneTrusted.allowed(host))
          edit(host, rows[i], rows[i].promptKey() in assigned, epoch)
      }.setNegativeButton("Отмена", null).create().showPrivate()
  }

  private fun edit(host: Activity, contact: PhoneContact, assigned: Boolean, epoch: Long) {
    val input = EditText(host).apply {
      hint = "Например, мама, мамочка"
      setSingleLine()
      inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
      imeOptions = EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING or EditorInfo.IME_ACTION_DONE
      importantForAutofill = View.IMPORTANT_FOR_AUTOFILL_NO
      filters = arrayOf(InputFilter.LengthFilter(124))
      filterTouchesWhenObscured = true
      isSaveEnabled = false
    }
    val preview = TextView(host)
    val panel = LinearLayout(host).apply {
      orientation = LinearLayout.VERTICAL
      val gap = (20 * resources.displayMetrics.density).toInt()
      setPadding(gap, 0, gap, gap)
      addView(input)
      addView(preview)
    }
    val builder = AlertDialog.Builder(host)
      .setTitle(if (assigned) "Заменить обращение" else "Новое обращение")
      .setMessage("${contact.name}\n${contact.number}\n\nПри совпадении Сакура предложит этот номер, " +
        "даже если в справочнике есть одноимённые контакты. Звонок нужно подтвердить.")
      .setView(panel).setPositiveButton("Сохранить", null).setNegativeButton("Отмена", null)
    if (assigned) builder.setNeutralButton("Удалить", null)
    val dialog = builder.create().showPrivate()
    val save = dialog.getButton(AlertDialog.BUTTON_POSITIVE)
    save.isEnabled = false
    input.addTextChangedListener(object : TextWatcher {
      override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) {}
      override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) {}
      override fun afterTextChanged(s: Editable?) {
        val words = CallAliases.variants(s.toString())
        save.isEnabled = words.isNotEmpty()
        preview.text = if (words.isEmpty()) "До трёх обращений через запятую, каждое до 40 букв, без цифр."
          else "Сработает для " + words.joinToString(", ") { "«$it»" }
      }
    })
    fun ready() = !host.isDestroyed && !host.isFinishing && dialog.isShowing &&
      dialog.window?.decorView?.hasWindowFocus() == true && PhoneTrusted.allowed(host) &&
      epoch == PhoneQuick.contactEpoch
    fun applyChange(label: String?) {
      if (!ready()) return dialog.dismiss()
      panel.isEnabled = false
      input.isEnabled = false
      save.isEnabled = false
      if (assigned) dialog.getButton(AlertDialog.BUTTON_NEUTRAL).isEnabled = false
      Thread({
        val current = runCatching { PhoneTrusted.selected(host, contact.promptKey()) }.getOrNull()
        host.runOnUiThread {
          if (!ready()) return@runOnUiThread dialog.dismiss()
          val ok = current == contact && PhoneQuick.setAlias(host, contact, label, epoch)
          val message = when {
            !ok -> "Обращение занято или контакт изменился. Проверьте доверенные номера."
            label == null -> "Обращение удалено"
            else -> "Обращение сохранено на телефоне"
          }
          dialog.dismiss()
          Toast.makeText(host, message, Toast.LENGTH_LONG).show()
        }
      }, "SakuraCheckAlias").start()
    }
    save.setOnClickListener { applyChange(input.text.toString()) }
    if (assigned) dialog.getButton(AlertDialog.BUTTON_NEUTRAL).setOnClickListener { applyChange(null) }
  }
}
