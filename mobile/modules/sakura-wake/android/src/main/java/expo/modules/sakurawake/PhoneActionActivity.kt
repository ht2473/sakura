package expo.modules.sakurawake

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.app.KeyguardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.provider.AlarmClock
import android.provider.ContactsContract.CommonDataKinds.Phone
import android.provider.MediaStore
import android.view.WindowManager
import android.widget.Toast

/** Entered only from an immutable PendingIntent. Contacts stay on the phone. */
class PhoneActionActivity : Activity() {
  private lateinit var request: PhoneRequest
  private var dialog: AlertDialog? = null
  private val expire = Runnable { close("Срок запроса истёк") }
  private val sessionCheck = object : Runnable {
    override fun run() {
      if (active()) window.decorView.postDelayed(this, 1000)
    }
  }

  override fun onCreate(savedInstanceState: Bundle?) {
    super.onCreate(savedInstanceState)
    window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
    request = PhoneActions.take(intent.action.orEmpty()) ?: return close("Запрос уже закрыт")
    if (!active()) return
    window.decorView.postDelayed(expire,
      PhoneRequest.TTL_MS - (SystemClock.elapsedRealtime() - request.created))
    val arg = request.arg
    when (request.action) {
      "phone.message" -> {
        val to = PhoneRequest.number(arg.substringBefore('\n')) ?: return finish()
        val text = arg.substringAfter('\n')
        confirm("Открыть черновик SMS?\n$to", text) {
          launch(Intent(Intent.ACTION_SENDTO, Uri.fromParts("smsto", to, null))
            .putExtra("sms_body", text))
        }
      }
      "phone.photo" -> confirm("Дата съёмки · $arg", "Выберите до 20 фото. Сверю дату только у выбранных снимков.") {
        pickPhotos()
      }
      "phone.alarm" -> confirm("Открыть будильник на $arg?") {
        launch(Intent(AlarmClock.ACTION_SET_ALARM)
          .putExtra(AlarmClock.EXTRA_HOUR, arg.take(2).toInt())
          .putExtra(AlarmClock.EXTRA_MINUTES, arg.takeLast(2).toInt())
          .putExtra(AlarmClock.EXTRA_SKIP_UI, false))
      }
      "phone.navigate" -> confirm("Открыть в картах?\n$arg") {
        launch(Intent(Intent.ACTION_VIEW, Uri.parse("geo:0,0?q=" + Uri.encode(arg))))
      }
      "phone.dial" -> {
        val number = PhoneRequest.number(arg)
        if (number != null) confirmNumber(number)
        else if (contactsAllowed()) searchContacts()
        else chooseManually("Кому позвонить?\n$arg", allowSearch = true)
      }
      else -> finish()
    }
  }

  override fun onResume() {
    super.onResume()
    if (::request.isInitialized) sessionCheck.run()
  }

  override fun onPause() {
    window.decorView.removeCallbacks(sessionCheck)
    super.onPause()
  }

  override fun onDestroy() {
    window.decorView.removeCallbacks(expire)
    dialog?.dismiss()
    super.onDestroy()
  }

  private fun active(): Boolean {
    if (!::request.isInitialized || isFinishing || isDestroyed) return false
    val lock = getSystemService(Context.KEYGUARD_SERVICE) as KeyguardManager
    if (lock.isDeviceLocked || !SakuraNativeTransport.isPhoneRequestActive(request)) {
      close("Разблокируйте телефон и повторите запрос при активном подключении")
      return false
    }
    return true
  }

  private fun close(text: String) {
    Toast.makeText(this, text, Toast.LENGTH_LONG).show()
    finish()
  }

  private fun prompt(title: String) = AlertDialog.Builder(this).setTitle(title)
    .setNegativeButton("Отмена") { _, _ -> finish() }.setOnCancelListener { finish() }

  private fun confirm(title: String, message: String? = null, onAccept: () -> Unit) {
    dialog = prompt(title).setMessage(message).setPositiveButton("Открыть") { _, _ -> onAccept() }.show()
  }

  private fun contactsAllowed() =
    checkSelfPermission(Manifest.permission.READ_CONTACTS) == PackageManager.PERMISSION_GRANTED

  private fun chooseManually(title: String, allowSearch: Boolean = false) {
    val builder = prompt(title).setPositiveButton("Выбрать вручную") { _, _ ->
      if (active()) try {
        startActivityForResult(Intent(Intent.ACTION_PICK, Phone.CONTENT_URI), PICK)
      } catch (_: RuntimeException) {
        close("Не удалось открыть список контактов")
      }
    }
    if (allowSearch) builder.setNeutralButton("Разрешить поиск по имени") { _, _ ->
      if (active()) requestPermissions(arrayOf(Manifest.permission.READ_CONTACTS), ACCESS)
    }
    dialog = builder.show()
  }

  override fun onRequestPermissionsResult(code: Int, permissions: Array<out String>, results: IntArray) {
    super.onRequestPermissionsResult(code, permissions, results)
    if (code != ACCESS || !active()) return
    if (contactsAllowed()) searchContacts()
    else chooseManually("Поиск по имени выключен. Выберите номер для «${request.arg}».")
  }

  override fun onActivityResult(code: Int, result: Int, data: Intent?) {
    super.onActivityResult(code, result, data)
    if (!active()) return
    if (code == PHOTOS && request.action == "phone.photo") {
      if (result != RESULT_OK || data == null) return finish()
      return checkPhotos(data)
    }
    if (code != PICK || request.action != "phone.dial") return
    val uri = data?.data
    if (result != RESULT_OK || uri == null || uri.scheme != "content" ||
        uri.authority != Phone.CONTENT_URI.authority) return finish()
    val number = runCatching {
      contentResolver.query(uri, arrayOf(Phone.NUMBER), null, null, null)?.use {
        if (it.moveToFirst()) PhoneRequest.number(it.getString(0).orEmpty()) else null
      }
    }.getOrNull()
    if (number != null) confirmNumber(number) else close("У контакта нет подходящего номера")
  }

  private fun pickPhotos() {
    if (!active()) return
    try {
      val picker = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
        Intent(MediaStore.ACTION_PICK_IMAGES)
          .putExtra(MediaStore.EXTRA_PICK_IMAGES_MAX, minOf(20, MediaStore.getPickImagesMaxLimit()))
      } else {
        Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
          .putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true)
      }
      startActivityForResult(picker.setType("image/*"), PHOTOS)
    } catch (_: RuntimeException) {
      close("Не удалось открыть выбор фотографий")
    }
  }

  private fun checkPhotos(data: Intent) {
    val clip = data.clipData
    if (clip != null && clip.itemCount > 20) return close("Выберите не более 20 снимков")
    val uris = if (clip == null) listOfNotNull(data.data)
    else (0 until clip.itemCount).mapNotNull { clip.getItemAt(it).uri }
    if (uris.isEmpty() || uris.any { it.scheme != "content" }) return close("Нет выбранных снимков")
    dialog = prompt("Проверяю дату съёмки…").show()
    Thread({
      val day = PhoneRequest.dayFormat()
      val rows = linkedMapOf<Uri, String>()
      var missing = 0
      for ((index, uri) in uris.withIndex()) {
        if (isFinishing || isDestroyed) return@Thread
        val taken = runCatching {
          contentResolver.query(uri, arrayOf(MediaStore.Images.ImageColumns.DATE_TAKEN),
            null, null, null)?.use {
            if (it.moveToFirst()) it.getLong(0).takeIf { value -> value > 0 } else null
          }
        }.getOrNull()
        if (taken == null) missing++
        else if (day.format(java.util.Date(taken)) == request.arg) {
          rows[uri] = "Фото №${index + 1} · ${android.text.format.DateFormat.format("HH:mm", taken)}"
        }
      }
      runOnUiThread {
        if (!active()) return@runOnUiThread
        dialog?.dismiss()
        val note = if (missing > 0) "\nДата недоступна у $missing из ${uris.size}" else ""
        if (rows.isEmpty()) close("Совпадений за ${request.arg} не найдено.$note")
        else dialog = prompt("Открыть фото за ${request.arg}?$note")
          .setItems(rows.values.toTypedArray()) { _, i ->
            val view = Intent(Intent.ACTION_VIEW).setDataAndType(rows.keys.elementAt(i), "image/*")
              .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            launch(Intent.createChooser(view, "Просмотреть фото"))
          }.show()
      }
    }, "SakuraPhotoDate").start()
  }

  private fun searchContacts() {
    dialog = prompt("Ищу в контактах…").show()
    val matches = PhoneRequest.contactFilter(request.arg)
    Thread({
      val found = linkedSetOf<Pair<String, String>>()
      val ok = runCatching {
        contentResolver.query(Phone.CONTENT_URI, arrayOf(Phone.DISPLAY_NAME, Phone.NUMBER),
          null, null, Phone.DISPLAY_NAME + " ASC")?.use { cursor ->
          while (found.size < 21 && cursor.moveToNext() && !isDestroyed) {
            val name = cursor.getString(0).orEmpty()
            if (!matches(name)) continue
            val number = PhoneRequest.number(cursor.getString(1).orEmpty()) ?: continue
            found.add(name to number)
          }
        } != null
      }.getOrDefault(false)
      runOnUiThread {
        if (!active()) return@runOnUiThread
        dialog?.dismiss()
        when {
          !ok -> chooseManually("Не удалось прочитать контакты")
          found.isEmpty() -> chooseManually("Нет совпадений для «${request.arg}»")
          found.size > 20 -> chooseManually("Слишком много совпадений для «${request.arg}»")
          else -> {
            val rows = found.map { "${it.first}\n${it.second}" }.toTypedArray()
            dialog = prompt("Набрать номер · ${request.arg}").setItems(rows) { _, i ->
              dial(found.elementAt(i).second)
            }.show()
          }
        }
      }
    }, "SakuraContactSearch").start()
  }

  private fun confirmNumber(number: String) = confirm("Открыть набор номера?\n$number") { dial(number) }
  private fun dial(number: String) = launch(Intent(Intent.ACTION_DIAL, Uri.fromParts("tel", number, null)))

  private fun launch(intent: Intent) {
    if (!active()) return
    try {
      startActivity(intent)
      finish()
    } catch (_: RuntimeException) {
      close("Нет доступного приложения для этого действия")
    }
  }

  companion object {
    private const val ACCESS = 41
    private const val PICK = 42
    private const val PHOTOS = 43
  }
}
