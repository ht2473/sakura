package expo.modules.sakurawake

import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.os.Bundle
import android.view.WindowManager
import android.widget.Toast

/** This screen only manages the grant. Choosing a folder never starts a search. */
class PhoneFolderActivity : Activity() {
  private var dialog: AlertDialog? = null
  private val epoch = PhoneFolder.generation

  override fun onCreate(savedInstanceState: Bundle?) {
    super.onCreate(savedInstanceState)
    window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
    if (savedInstanceState != null || !PhoneFolder.unlocked(this)) return finish()
    val folder = PhoneFolder.selection(this)
    val status = when {
      folder == null -> "Папка не подключена."
      PhoneFolder.available(this, folder) -> "Подключена папка «" + folder.root + "»."
      else -> "Android отозвал доступ. Выберите папку заново."
    }
    val builder = AlertDialog.Builder(this).setTitle("Папка для поиска")
      .setMessage(status + "\n\nСакура сохранит доступ на чтение к одной локальной папке и её подпапкам. " +
        "Поиск только по вашему нажатию. Имена и содержимое документов останутся на телефоне.")
      .setNegativeButton("Закрыть") { _, _ -> finish() }
      .setOnCancelListener { finish() }
      .setPositiveButton(if (folder == null) "Выбрать" else "Заменить") { _, _ ->
        if (epoch != PhoneFolder.generation || !PhoneFolder.unlocked(this)) return@setPositiveButton finish()
        try {
          startActivityForResult(PhoneFolder.picker(), PICK_TREE)
        } catch (_: RuntimeException) {
          close("Системный выбор папки недоступен. Используйте разовый выбор документов.")
        }
      }
    if (folder != null) builder.setNeutralButton("Отключить") { _, _ ->
      if (epoch != PhoneFolder.generation) return@setNeutralButton finish()
      if (PhoneFolder.disconnect(this)) close("Папка отключена")
      else close("Поиск выключен. Проверьте доступ к папке в настройках Android.")
    }
    dialog = builder.create().also {
      it.window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
      it.window?.decorView?.filterTouchesWhenObscured = true
      it.show()
    }
  }

  override fun onActivityResult(code: Int, result: Int, data: Intent?) {
    super.onActivityResult(code, result, data)
    if (code != PICK_TREE || result != RESULT_OK || data == null || isFinishing) return finish()
    if (PhoneFolder.connect(this, data, epoch)) {
      setResult(RESULT_OK)
      close("Папка подключена. Запустите поиск вручную.")
    } else close("Не удалось подключить папку. Выберите локальную подпапку, например «Документы/Работа».")
  }

  private fun close(message: String) {
    Toast.makeText(this, message, Toast.LENGTH_LONG).show()
    finish()
  }

  override fun onDestroy() {
    dialog?.dismiss()
    super.onDestroy()
  }

  companion object {
    private const val PICK_TREE = 1

    fun open(host: Activity?): Boolean {
      if (host == null || host.isFinishing || host.isDestroyed || !PhoneFolder.unlocked(host)) return false
      return runCatching { host.startActivity(Intent(host, PhoneFolderActivity::class.java)) }.isSuccess
    }
  }
}
