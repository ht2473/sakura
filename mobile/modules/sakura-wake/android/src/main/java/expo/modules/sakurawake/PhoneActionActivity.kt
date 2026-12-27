package expo.modules.sakurawake

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.app.KeyguardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.database.Cursor
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.provider.AlarmClock
import android.provider.ContactsContract.CommonDataKinds.Phone
import android.provider.MediaStore
import android.speech.SpeechRecognizer
import android.telecom.TelecomManager
import android.telephony.TelephonyManager
import android.view.WindowManager
import android.widget.Toast

/** Entered only from an immutable PendingIntent. Contacts stay on the phone. */
class PhoneActionActivity : Activity() {
  private lateinit var request: PhoneRequest
  private var dialog: AlertDialog? = null
  private var checkingCall = false
  private var callSpeech: CallSpeech? = null
  private var searchDocumentText = false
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
      "phone.file" -> {
        if (arg == "*") confirm("Выбор документов", "Выберите до 20 документов для просмотра или отправки.") {
          pickDocuments()
        }
        else dialog = prompt("Поиск по запросу «$arg»")
          .setMessage("Выберите до 20 документов. Поиск по содержимому выполняется на телефоне. Поддерживаются текстовые файлы, DOCX, XLSX, PPTX, ODT и ODS.")
          .setPositiveButton("Имена") { _, _ -> pickDocuments() }
          .setNeutralButton("Имена и текст") { _, _ ->
            searchDocumentText = true
            pickDocuments()
          }.showPrivate()
      }
      "phone.app" -> chooseApp(arg)
      "phone.settings" -> confirm("Открыть настройки · ${PhoneRequest.settings.getValue(arg)}?") {
        launch(PhoneTools.settings(this, arg))
      }
      "phone.volume" -> audioConfirm("Громкость мультимедиа · $arg%") {
        PhoneTools.volume(this, arg.toInt())
      }
      "phone.media" -> audioConfirm(PhoneRequest.media.getValue(arg)) {
        PhoneTools.media(this, arg)
      }
      "phone.calendar" -> confirm("Открыть календарь на $arg?") {
        launch(PhoneTools.calendar(arg))
      }
      "phone.timer" -> confirm("Настроить таймер на ${arg.toInt()} с?") {
        launch(Intent(AlarmClock.ACTION_SET_TIMER)
          .putExtra(AlarmClock.EXTRA_LENGTH, arg.toInt())
          .putExtra(AlarmClock.EXTRA_SKIP_UI, false))
      }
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
    callSpeech?.cancel()
    // Never initiate a call from a now-background Activity after a slow Contacts lookup.
    if (checkingCall && !isFinishing) finish()
    window.decorView.removeCallbacks(sessionCheck)
    super.onPause()
  }

  override fun onDestroy() {
    callSpeech?.cancel()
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

  private fun AlertDialog.Builder.showPrivate() = create().also {
    it.window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
    it.window?.decorView?.filterTouchesWhenObscured = true
    it.show()
  }

  private fun confirm(title: String, message: String? = null, onAccept: () -> Unit) {
    dialog = prompt(title).setMessage(message).setPositiveButton("Открыть") { _, _ -> onAccept() }.showPrivate()
  }

  private fun audioConfirm(title: String, apply: () -> String) {
    dialog = prompt(title).setPositiveButton("Применить") { _, _ ->
      if (active()) close(runCatching { apply() }.getOrDefault("Android не подтвердил действие"))
    }.showPrivate()
  }

  private fun chooseApp(query: String) {
    dialog = prompt("Ищу приложение…").showPrivate()
    Thread({
      val apps = runCatching { PhoneTools.apps(this, query) }.getOrDefault(emptyList())
      runOnUiThread {
        if (!active()) return@runOnUiThread
        dialog?.dismiss()
        if (apps.isEmpty()) return@runOnUiThread close("Нет приложений с таким названием")
        if (apps.size > 20) return@runOnUiThread close("Уточните название приложения")
        val labels = apps.map { "${it.label}\n${it.packageName}" }.toTypedArray()
        dialog = prompt("Открыть приложение").setItems(labels) { _, i -> launch(apps[i].intent) }.showPrivate()
      }
    }, "SakuraAppSearch").start()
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
    dialog = builder.showPrivate()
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
    if (code == DOCUMENTS && request.action == "phone.file") {
      if (result != RESULT_OK || data == null) return finish()
      return chooseDocument(data)
    }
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

  private fun pickDocuments() {
    if (!active()) return
    try {
      startActivityForResult(PhoneTools.picker(), DOCUMENTS)
    } catch (_: RuntimeException) {
      close("Не удалось открыть список документов")
    }
  }

  private fun chooseDocument(data: Intent) {
    val clip = data.clipData
    if (clip != null && clip.itemCount > 20) return close("Выберите до 20 документов")
    val uris = if (clip == null) listOfNotNull(data.data)
    else (0 until clip.itemCount).mapNotNull { clip.getItemAt(it).uri }
    dialog = prompt("Проверяю документы…").showPrivate()
    Thread({
      val docs = uris.distinct().mapNotNull { uri ->
        if (isFinishing || isDestroyed) return@Thread
        if (!SakuraNativeTransport.isPhoneRequestActive(request)) return@Thread
        runCatching { PhoneTools.document(this, uri, request.arg, searchDocumentText) }.getOrNull()
      }.sortedBy { it.match }
      runOnUiThread {
        if (!active()) return@runOnUiThread
        dialog?.dismiss()
        if (docs.isEmpty()) return@runOnUiThread close("Нет доступных документов")
        val labels = docs.map {
          val size = it.size?.let { bytes -> android.text.format.Formatter.formatFileSize(this, bytes) } ?: "—"
          val status = when {
            request.arg == "*" -> ""
            it.match == PhoneDocumentText.Match.NAME -> " · название"
            it.match == PhoneDocumentText.Match.CONTENT -> " · текст"
            it.match == PhoneDocumentText.Match.UNCHECKED -> " · текст не проверен"
            else -> " · без совпадения"
          }
          "${it.name}\n$size$status"
        }
        dialog = prompt("Выберите документ").setItems(labels.toTypedArray()) { _, i ->
          if (!active()) return@setItems
          val file = docs[i]
          dialog = prompt("Действие с документом").setMessage(labels[i])
            .setPositiveButton("Открыть") { _, _ -> launch(PhoneTools.openDocument(file, false)) }
            .setNeutralButton("Поделиться") { _, _ -> launch(PhoneTools.openDocument(file, true)) }.showPrivate()
        }.showPrivate()
      }
    }, "SakuraDocuments").start()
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
    dialog = prompt("Проверяю дату съёмки…").showPrivate()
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
          }.showPrivate()
      }
    }, "SakuraPhotoDate").start()
  }

  private fun searchContacts() {
    dialog = prompt("Ищу в контактах…").showPrivate()
    val matches = PhoneRequest.contactFilter(request.arg)
    Thread({
      val found = linkedMapOf<Pair<String, String>, PhoneContact>()
      val ok = runCatching {
        contentResolver.query(Phone.CONTENT_URI, CONTACT_FIELDS,
          null, null, Phone.DISPLAY_NAME + " ASC")?.use { cursor ->
          while (found.size < 21 && cursor.moveToNext() && !isFinishing && !isDestroyed) {
            val name = cursor.getString(0).orEmpty()
            if (!matches(name)) continue
            val contact = cursor.phoneContact() ?: continue
            found[name to contact.number] = contact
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
            val choices = found.values.toList()
            val one = choices.singleOrNull()
            if (one != null && one.directTarget(one, SakuraNativeTransport.directCallsAllowed(), callAllowed()) != null) {
              selectedContact(one)
              return@runOnUiThread
            }
            val rows = choices.map { "${it.name}\n${it.number}" }.toTypedArray()
            dialog = prompt("Выберите контакт · ${request.arg}").setItems(rows) { _, i ->
              selectedContact(choices[i])
            }.showPrivate()
          }
        }
      }
    }, "SakuraContactSearch").start()
  }

  private fun Cursor.phoneContact(): PhoneContact? {
    val number = PhoneRequest.number(getString(1).orEmpty()) ?: return null
    return PhoneContact(getLong(2), getLong(3), getString(0).orEmpty(), number, getInt(4) == Phone.TYPE_MOBILE)
  }

  private fun callAllowed() = Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q && contactsAllowed() &&
    checkSelfPermission(Manifest.permission.CALL_PHONE) == PackageManager.PERMISSION_GRANTED

  private fun selectedContact(contact: PhoneContact) {
    if (!active()) return
    val number = contact.directTarget(contact, SakuraNativeTransport.directCallsAllowed(), callAllowed())
      ?: return dial(contact.number)
    val builder = prompt("Позвонить из Сакуры?")
      .setMessage("${contact.name}\n$number\n\nВозможна плата по тарифу оператора.")
      .setNeutralButton("Открыть набор") { _, _ -> dial(number) }
      .setPositiveButton("Позвонить") { _, _ -> call(contact) }
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
        checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED &&
        runCatching { SpeechRecognizer.isOnDeviceRecognitionAvailable(this) }.getOrDefault(false)) {
      val speech = CallSpeech(this, contact, focused = {
        !checkingCall && active() && callAllowed() && SakuraNativeTransport.directCallsAllowed() &&
          dialog?.window?.decorView?.hasWindowFocus() == true
      }, approved = { call(contact, voice = true) })
      callSpeech = speech
      builder.setView(speech.controls())
    }
    val confirmation = builder.showPrivate()
    confirmation.window?.decorView?.viewTreeObserver?.addOnWindowFocusChangeListener { hasFocus ->
      if (!hasFocus) callSpeech?.cancel()
    }
    confirmation.setOnDismissListener { callSpeech?.cancel() }
    confirmation.getButton(AlertDialog.BUTTON_POSITIVE).filterTouchesWhenObscured = true
    dialog = confirmation
  }

  private fun call(contact: PhoneContact, voice: Boolean = false) {
    if (checkingCall || !active()) return
    if (voice && dialog?.window?.decorView?.hasWindowFocus() != true) return
    checkingCall = true
    callSpeech?.cancel()
    dialog?.dismiss()
    dialog = prompt("Проверяю номер…").showPrivate()
    Thread({
      val current = runCatching {
        contentResolver.query(Phone.CONTENT_URI, CONTACT_FIELDS, "${Phone._ID} = ?",
          arrayOf(contact.rowId.toString()), null)?.use {
          if (it.count == 1 && it.moveToFirst()) it.phoneContact() else null
        }
      }.getOrNull()
      runOnUiThread {
        if (!active()) return@runOnUiThread
        dialog?.dismiss()
        val number = contact.directTarget(current, SakuraNativeTransport.directCallsAllowed(), callAllowed())
          ?: return@runOnUiThread close("Контакт или разрешения изменились. Повторите запрос.")
        try {
          if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q ||
              getSystemService(TelephonyManager::class.java)?.isEmergencyNumber(number) != false)
            return@runOnUiThread close("Не удалось подтвердить номер для прямого вызова")
          val telecom = getSystemService(TelecomManager::class.java)
            ?: return@runOnUiThread close("На телефоне нет службы звонков")
          if (!active()) return@runOnUiThread
          if (voice && (!PhoneQuick.trusts(this, contact) ||
              checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED))
            return@runOnUiThread close("Голосовое подтверждение отключено.")
          telecom.placeCall(Uri.fromParts("tel", number, null), Bundle())
          finish()
        } catch (_: RuntimeException) {
          close("Проверьте приложение «Телефон» и разрешения. Повторного вызова не будет.")
        }
      }
    }, "SakuraCheckContact").start()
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
    private val CONTACT_FIELDS = arrayOf(Phone.DISPLAY_NAME, Phone.NUMBER, Phone._ID, Phone.CONTACT_ID, Phone.TYPE)
    private const val ACCESS = 41
    private const val PICK = 42
    private const val PHOTOS = 43
    private const val DOCUMENTS = 44
  }
}
