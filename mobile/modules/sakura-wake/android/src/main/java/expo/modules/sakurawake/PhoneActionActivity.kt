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
import android.telecom.TelecomManager
import android.telephony.TelephonyManager
import android.view.WindowManager
import android.widget.CheckBox
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Toast

/** Entered only from an immutable PendingIntent. Contacts stay on the phone. */
class PhoneActionActivity : Activity() {
  private lateinit var request: PhoneRequest
  private var dialog: AlertDialog? = null
  private var checkingCall = false
  private val contactEpoch = PhoneQuick.contactEpoch
  private var quickContact: String? = null
  private var quickChoices: List<String>? = null
  private var aliasContact: String? = null
  private var callSpeech: CallSpeech? = null
  private var callPicker: CallPicker? = null
  private var searchDocumentText = false
  @Volatile private var checkingDocuments = false
  private var folderReader: PhoneFolder.Reader? = null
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
      "phone.file", "phone.sendfile" -> fileOptions()
      "phone.search", "phone.note", "phone.share", "phone.mail", "phone.route",
      "phone.event", "phone.event_place" -> chooseHandoff()
      "phone.ui" -> prepareAppStep()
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
        quickContact = intent.getStringExtra(PhoneTrusted.EXTRA_PROMPT)
        quickChoices = intent.getStringArrayListExtra(PhoneTrusted.EXTRA_CHOICES)
        if ((quickContact != null || quickChoices != null) && !PhoneTrusted.allowed(this))
          return close("Разрешения на звонки изменились")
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
    callPicker?.stop()
    callSpeech?.cancel()
    if (checkingDocuments) {
      checkingDocuments = false
      finish()
    }
    folderReader?.let {
      it.cancel()
      folderReader = null
      finish()
    }
    // Never initiate a call from a now-background Activity after a slow Contacts lookup.
    if ((checkingCall || quickContact != null || quickChoices != null || aliasContact != null) && !isFinishing) finish()
    window.decorView.removeCallbacks(sessionCheck)
    super.onPause()
  }

  override fun onDestroy() {
    callPicker?.stop()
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

  private fun prepareAppStep() {
    val step = AppStep.parse(request.arg) ?: return finish()
    val target = PhoneSteps.installed(this, step.app)
      ?: return close("Поддерживаемое приложение не установлено")
    val issue = PhoneSteps.issue(this, target)
    if (issue != null) return close(issue)
    val hint = if (step.action == AppStep.Action.SEARCH) "Покажите кнопку поиска или пустое поле с курсором."
      else "Покажите на экране нужную вкладку или список."
    dialog = prompt("Один шаг · ${step.app.title}")
      .setMessage("${step.app.pkg}\n\n${step.description}\n\n$hint " +
        "В течение 30 секунд нажмите системную кнопку специальных возможностей «Шаг Сакуры». " +
        "Без нажатия ничего не произойдёт.")
      .setPositiveButton("Открыть и подготовить") { _, _ ->
        if (!active()) return@setPositiveButton
        val error = PhoneSteps.begin(this, target, request, step)
        if (error == null) finish() else close(error)
      }.showPrivate()
  }

  private fun chooseHandoff() {
    val task = PhoneHandoff.from(request)
    dialog = prompt("Проверяю доступные приложения…").showPrivate()
    Thread({
      val targets = runCatching { PhoneHandoff.choices(this, task) }.getOrDefault(emptyList())
      runOnUiThread {
        if (!active()) return@runOnUiThread
        dialog?.dismiss()
        if (targets.isEmpty()) return@runOnUiThread close("Нет приложений с поддержкой этого действия")
        val title = when {
          targets.first().link?.browserFallback == true ->
            "Приложение недоступно для поиска. Выберите браузер для веб-версии"
          task.action == "phone.note" && targets.first().mode == PhoneHandoff.Mode.SHARE ->
            "Нет прямого создания заметок. Выберите приложение для передачи текста"
          else -> PhoneRequest.titles.getValue(task.action)
        }
        fun preview(selected: PhoneHandoff.Target) {
          if (!active()) return
          val detail = when (selected.mode) {
            PhoneHandoff.Mode.RESULTS -> {
              if (task.action == "phone.route") "Сервис карт получит адреса. Проверьте маршрут перед началом поездки."
              else "Запрос получит выбранный поисковый сервис. Он может остаться в истории."
            }
            PhoneHandoff.Mode.EVENT -> "Проверьте данные встречи, часовой пояс и выберите календарь. Сохранение вручную."
            PhoneHandoff.Mode.MANUAL -> "Приложение не поддерживает внешний поиск. Запрос придётся ввести вручную."
            PhoneHandoff.Mode.WEB -> "Приложение передаст запрос поисковой системе в интернете."
            PhoneHandoff.Mode.SHARE -> "Приложение получит текст. Получателя и отправку проверьте в нём."
            PhoneHandoff.Mode.NOTE -> "Приложение получит текст для создания заметки."
            PhoneHandoff.Mode.MAIL -> "Проверьте адрес, тему и текст в почтовом приложении. Отправка вручную."
            else -> "Приложение получит запрос и может искать в интернете."
          }
          confirm(selected.title, "${selected.label}\n${selected.component.packageName}\n\n${task.text}\n\n$detail") {
            if (!active()) return@confirm
            val intent = runCatching { PhoneHandoff.recheck(this, task, selected) }.getOrNull()
              ?: return@confirm close("Приложение изменилось или действие недоступно")
            if (task.event != null) {
              if (!task.event.current()) return@confirm close("Часовой пояс изменился. Повторите запрос.")
              if (!PhoneQuick.claim(this, request.id)) return@confirm close("Повторное открытие отменено")
            }
            launch(intent)
          }
        }
        val exact = targets.singleOrNull()?.takeIf {
          if (it.link == null) task.namedExactly(it.label)
          else !it.link.browserFallback && task.action == "phone.search" &&
            task.links?.count { link -> !link.browserFallback } == 1
        }
        if (exact != null) return@runOnUiThread preview(exact)
        val rows = targets.map { "${it.label} · ${it.title}\n${it.component.packageName}" }
        dialog = prompt(title).setItems(rows.toTypedArray()) { _, i -> preview(targets[i]) }.showPrivate()
      }
    }, "SakuraAppActions").start()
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
    if (code == FOLDER && request.isFile) {
      if (result == RESULT_OK) return fileOptions()
      return manualOptions()
    }
    if (code == DOCUMENTS && request.isFile) {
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

  private fun fileTitle(title: String) = request.attachment?.let { title + "\n" + it.title } ?: title

  private fun fileOptions() {
    val folder = PhoneFolder.selection(this) ?: return manualOptions()
    if (!PhoneFolder.available(this, folder)) return folderUnavailable()
    val browse = request.arg == "*"
    val title = if (browse) "Недавние документы" else "Поиск · «${request.arg}»"
    val builder = prompt(fileTitle(title) + "\n" + folder.root)
    val items = if (browse) arrayOf("Недавние в папке", "Выбрать вручную")
      else arrayOf("В папке по имени и дате", "В папке по имени, дате и тексту", "Выбрать вручную")
    dialog = builder.setItems(items) { _, i ->
      when {
        i == items.lastIndex -> manualOptions()
        else -> readFolder(folder, "Ищу документы…", { it.search(i == 1) }) { showFolder(folder, it) }
      }
    }.showPrivate()
  }

  private fun manualOptions() {
    if (!active()) return
    if (request.arg == "*") return confirm("Выбор документов",
      "Выберите до 20 документов для просмотра или отправки.") { pickDocuments() }
    dialog = prompt(fileTitle("Поиск по запросу «${request.arg}»"))
      .setMessage("Выберите до 20 документов. Поиск по содержимому выполняется на телефоне. " +
        "Для поиска без ручного выбора подключите папку в настройках Сакуры.")
      .setPositiveButton("Имена") { _, _ -> pickDocuments() }
      .setNeutralButton("Имена и текст") { _, _ ->
        searchDocumentText = true
        pickDocuments()
      }.showPrivate()
  }

  private fun folderUnavailable() {
    dialog = prompt("Не удалось проверить папку или документ")
      .setMessage("Возможно, файл изменился или доступ потерян. Проверьте папку в настройках Сакуры.")
      .setPositiveButton("Вручную") { _, _ -> manualOptions() }
      .setNeutralButton("Настроить") { _, _ ->
        if (active()) startActivityForResult(Intent(this, PhoneFolderActivity::class.java), FOLDER)
      }.showPrivate()
  }

  private fun <T : Any> readFolder(folder: PhoneFolder.Selection, title: String,
                                  work: (PhoneFolder.Reader) -> T?, ready: (T) -> Unit) {
    if (!active() || folderReader != null) return
    val reader = PhoneFolder.Reader(applicationContext, folder, request)
    folderReader = reader
    dialog = prompt(title).showPrivate()
    val timeout = Runnable {
      if (folderReader === reader) {
        folderReader = null
        reader.cancel()
        dialog?.dismiss()
        if (active()) folderUnavailable()
      }
    }
    window.decorView.postDelayed(timeout, 16_000)
    Thread({
      val value = runCatching { work(reader) }.getOrNull()
      runOnUiThread {
        window.decorView.removeCallbacks(timeout)
        if (folderReader !== reader || !active()) return@runOnUiThread
        folderReader = null
        dialog?.dismiss()
        if (value == null || !reader.current() || !PhoneFolder.available(this, folder)) folderUnavailable()
        else ready(value)
      }
    }, "SakuraFolder").start()
  }

  private fun showFolder(folder: PhoneFolder.Selection, result: FolderSearch.Result,
                         recent: Boolean = request.arg == "*") {
    val rows = result.hits.map {
      val size = it.entry.bytes?.let { n -> android.text.format.Formatter.formatFileSize(this, n) } ?: "—"
      val date = it.entry.modified?.let { ms -> PhoneRequest.dayFormat().format(java.util.Date(ms)) } ?: "—"
      val where = if (it.match == PhoneDocumentText.Match.CONTENT) " · текст" else ""
      "${it.entry.id.removePrefix(folder.root + "/")}\n$date · $size$where"
    }
    val title = buildString {
      append(when {
        rows.isEmpty() -> "Совпадений нет"
        recent -> "Недавние документы"
        else -> "Выберите документ"
      })
      if (result.limited) append("\nПоиск ограничен")
      if (result.unchecked > 0) append("\nБез проверки текста · ${result.unchecked}")
    }
    val builder = prompt(title).setNeutralButton("Вручную") { _, _ -> manualOptions() }
    if (!recent) builder.setPositiveButton("Недавние") { _, _ ->
      readFolder(folder, "Ищу недавние документы…", { it.search(false, recent = true) }) {
        showFolder(folder, it, recent = true)
      }
    }
    if (rows.isNotEmpty()) builder.setItems(rows.toTypedArray()) { _, i ->
      if (!active()) return@setItems
      val file = result.hits[i].entry
      if (request.attachment != null) {
        return@setItems prepareAttachment(folder.root + "/" + rows[i], file.name, file.mime) { ready ->
          readFolder(folder, "Проверяю документ…", { it.recheck(file) }, ready)
        }
      }
      fun open(share: Boolean) {
        readFolder(folder, "Проверяю документ…", { it.recheck(file) }) {
          launch(PhoneTools.openDocument(it, share))
        }
      }
      dialog = prompt("Действие с документом").setMessage(folder.root + "/" + rows[i])
        .setPositiveButton("Открыть") { _, _ -> open(false) }
        .setNeutralButton("Поделиться") { _, _ -> open(true) }.showPrivate()
    }
    dialog = builder.showPrivate()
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
    readDocuments(uris, request.arg, searchDocumentText, ::showDocuments)
  }

  private fun readDocuments(uris: List<Uri>, query: String, withText: Boolean,
                            ready: (List<PhoneTools.Document>) -> Unit) {
    if (!active() || checkingDocuments) return
    dialog = prompt("Проверяю документы…").showPrivate()
    checkingDocuments = true
    Thread({
      fun reading() = checkingDocuments && !isFinishing && !isDestroyed &&
        SakuraNativeTransport.isPhoneRequestActive(request)
      val docs = uris.distinct().mapNotNull { uri ->
        if (!reading()) return@Thread
        runCatching { PhoneTools.document(this, uri, query, withText, ::reading,
          attachment = request.attachment != null) }.getOrNull()
      }.sortedBy { it.match }
      runOnUiThread {
        checkingDocuments = false
        if (!active()) return@runOnUiThread
        dialog?.dismiss()
        ready(docs)
      }
    }, "SakuraDocuments").start()
  }

  private fun showDocuments(docs: List<PhoneTools.Document>) {
    if (docs.isEmpty()) return close("Нет доступных документов. Проверьте формат и право чтения.")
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
      if (request.attachment != null) {
        return@setItems prepareAttachment(labels[i], file.name, file.mime) { ready ->
          readDocuments(listOf(file.uri), "*", false) { verified ->
            val current = verified.singleOrNull()
            if (current == null || current.copy(match = file.match) != file)
              close("Документ изменился или недоступен. Повторите поиск.")
            else ready(current)
          }
        }
      }
      dialog = prompt("Действие с документом").setMessage(labels[i])
        .setPositiveButton("Открыть") { _, _ -> launch(PhoneTools.openDocument(file, false)) }
        .setNeutralButton("Поделиться") { _, _ -> launch(PhoneTools.openDocument(file, true)) }.showPrivate()
    }.showPrivate()
  }

  private fun prepareAttachment(label: String, name: String, mime: String,
                                verify: ((PhoneTools.Document) -> Unit) -> Unit) {
    val app = request.attachment ?: return finish()
    if (!active()) return
    if (!AttachmentApp.validDocument(name, mime)) return close("Проверьте расширение и тип документа")
    fun preview(selected: PhoneHandoff.Target?) {
      val destination = if (selected == null) app.title else "${selected.label}\n${selected.component.packageName}"
      val detail = "$destination\n\n$label\n$mime\n\nПриложение получит право прочитать этот документ " +
        "и сможет сохранить копию. Получателя и отправку выберите вручную."
      dialog = prompt("Подготовить вложение?").setMessage(detail).setPositiveButton("Продолжить") { _, _ ->
        if (!active()) return@setPositiveButton
        verify { file ->
          if (!active() || !PhoneFolder.unlocked(this)) return@verify finish()
          val intent = runCatching { PhoneTools.attachmentIntent(this, file, app, selected) }.getOrNull()
            ?: return@verify close("Приложение или право доступа изменилось. Повторите запрос.")
          if (!PhoneQuick.claim(this, request.id)) return@verify close("Повторная передача отменена")
          launch(intent)
        }
      }.showPrivate()
    }
    if (app == AttachmentApp.CHOOSER) return preview(null)
    val targets = runCatching { PhoneHandoff.attachments(this, app, mime) }.getOrDefault(emptyList())
    if (targets.isEmpty()) return close("${app.title} недоступно для этого формата. Выберите другое приложение новым запросом.")
    if (targets.size == 1) return preview(targets.single())
    val rows = targets.map { "${it.label}\n${it.component.packageName}" }
    dialog = prompt("Выберите приложение").setItems(rows.toTypedArray()) { _, i -> preview(targets[i]) }.showPrivate()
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
    // An explicit alias identifies one opted-in phone row, not all names with the same spelling.
    // Never redirect a stale alias to someone else by falling back to an address book search.
    val alias = PhoneQuick.alias(this, request)
    if (alias != null && quickChoices != null) return close("Обращения изменились. Повторите запрос.")
    if (alias != null) {
      aliasContact = alias
      Thread({
        val contact = runCatching { PhoneTrusted.selected(this, alias) }.getOrNull()
        runOnUiThread {
          if (!active()) return@runOnUiThread
          dialog?.dismiss()
          if (contact == null || !PhoneTrusted.allowed(this) || contactEpoch != PhoneQuick.contactEpoch ||
              alias != PhoneQuick.alias(this, request) || alias !in PhoneQuick.prompts(this) ||
              (quickContact != null && alias != quickContact)) {
            return@runOnUiThread close("Обращение или номер изменились. Проверьте доверенные контакты.")
          }
          selectedContact(contact)
        }
      }, "SakuraAliasSearch").start()
      return
    }
    val matches = PhoneRequest.contactFilter(request.arg)
    Thread({
      val found = linkedMapOf<Pair<String, String>, PhoneContact>()
      val ok = runCatching {
        contentResolver.query(Phone.CONTENT_URI, PhoneTrusted.fields,
          null, null, Phone.DISPLAY_NAME + " ASC")?.use { cursor ->
          while (found.size < 21 && cursor.moveToNext() && !isFinishing && !isDestroyed) {
            val name = cursor.getString(0).orEmpty()
            if (!matches(name)) continue
            val contact = PhoneTrusted.parse(cursor) ?: continue
            found[name to contact.number] = contact
          }
        } != null
      }.getOrDefault(false)
      runOnUiThread {
        if (!active()) return@runOnUiThread
        dialog?.dismiss()
        val shortcut = quickContact
        val group = quickChoices
        if (group != null && (!ok || !PhoneTrusted.allowed(this) || contactEpoch != PhoneQuick.contactEpoch ||
            group.size !in 2..6 || !PhoneQuick.prompts(this).containsAll(group) ||
            !found.values.map { it.promptKey() }.containsAll(group)))
          return@runOnUiThread close("Контакты или разрешения изменились. Повторите запрос.")
        if (PhoneQuick.alias(this, request) != null)
          return@runOnUiThread close("Обращения изменились. Повторите запрос.")
        if (shortcut != null && (!ok || !PhoneTrusted.allowed(this) || shortcut !in PhoneQuick.prompts(this) ||
            found.values.none { it.promptKey() == shortcut })) {
          return@runOnUiThread close("Контакт или разрешения изменились. Повторите запрос.")
        }
        // A shared name always requires a local choice, even with one favourite.
        if (found.size != 1) quickContact = null
        when {
          !ok -> chooseManually("Не удалось прочитать контакты")
          found.isEmpty() -> chooseManually("Нет совпадений для «${request.arg}»")
          found.size > 20 -> chooseManually("Слишком много совпадений для «${request.arg}»")
          else -> {
            val favorites = PhoneQuick.prompts(this)
            val choices = found.values.sortedByDescending { it.promptKey() in favorites }
            val one = choices.singleOrNull()
            if (one != null && one.directTarget(one, SakuraNativeTransport.directCallsAllowed(), callAllowed()) != null) {
              selectedContact(one)
              return@runOnUiThread
            }
            val selection = if (PhoneTrusted.allowed(this)) CallChoice.create(choices) else null
            if (selection != null) {
              val picker = CallPicker(this, request, selection, contactEpoch, ::active, ::selectedContact)
              callPicker = picker
              dialog = picker.show()
              return@runOnUiThread
            }
            val rows = choices.map {
              val star = if (it.promptKey() in favorites) "★ " else ""
              "$star${it.name}\n${it.number}"
            }.toTypedArray()
            dialog = prompt("Выберите контакт · ${request.arg}").setItems(rows) { _, i ->
              selectedContact(choices[i])
            }.showPrivate()
          }
        }
      }
    }, "SakuraContactSearch").start()
  }

  private fun callAllowed() = Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q && contactsAllowed() &&
    checkSelfPermission(Manifest.permission.CALL_PHONE) == PackageManager.PERMISSION_GRANTED

  private fun selectedContact(contact: PhoneContact, withCode: Boolean = false, pickedAt: Long? = null) {
    if (!active()) return
    val number = contact.directTarget(contact, SakuraNativeTransport.directCallsAllowed(), callAllowed())
      ?: return if (pickedAt == null) dial(contact.number) else finish()
    val alias = if (aliasContact != null) "По обращению «${request.arg}»\n" else ""
    val builder = prompt(if (quickContact == null) "Позвонить из Сакуры?" else "Позвонить доверенному контакту?")
      .setMessage("$alias${contact.name}\n$number\n\nВозможна плата по тарифу оператора.")
      .setNeutralButton("Открыть набор") { _, _ -> dial(number) }
      .setPositiveButton("Позвонить", null)
    val controls = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
    controls.addView(CheckBox(this).apply {
      text = "Быстрое подтверждение при открытой Сакуре"
      filterTouchesWhenObscured = true
      isChecked = contact.promptKey() in PhoneQuick.prompts(context)
      setOnCheckedChangeListener { _, enabled ->
        if (checkingCall || !active() || !PhoneTrusted.allowed(context) || dialog?.window?.decorView?.hasWindowFocus() != true)
          return@setOnCheckedChangeListener
        if (!PhoneQuick.togglePrompt(context, contact.promptKey(), enabled, contactEpoch))
          close("Не удалось сохранить выбор. Можно добавить до 24 контактов.")
        else if (!enabled && (quickContact != null || aliasContact != null)) close("Быстрое подтверждение отключено")
        else callSpeech?.refresh()
      }
    })
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU && PhoneTrusted.voiceProblem(this) == null) {
      val speech = CallSpeech(this, contact, contactEpoch, focused = {
        !checkingCall && active() && PhoneTrusted.allowed(this) &&
          dialog?.window?.decorView?.hasWindowFocus() == true
      }, approved = { call(contact, voice = true) })
      callSpeech = speech
      controls.addView(speech.controls())
    }
    builder.setView(ScrollView(this).apply { addView(controls) })
    val confirmation = builder.showPrivate()
    confirmation.window?.decorView?.viewTreeObserver?.addOnWindowFocusChangeListener { hasFocus ->
      if (!hasFocus) {
        callSpeech?.cancel()
        if (checkingCall && !isFinishing) finish()
      }
    }
    confirmation.setOnDismissListener { callSpeech?.cancel() }
    val button = confirmation.getButton(AlertDialog.BUTTON_POSITIVE)
    button.filterTouchesWhenObscured = true
    // Keep this exact window visible and cancellable during the second Contacts lookup.
    button.setOnClickListener { call(contact) }
    if (quickContact != null || aliasContact != null || pickedAt != null) {
      button.isEnabled = false
      button.postDelayed({
        if (!checkingCall && confirmation.isShowing && active()) {
          button.isEnabled = true
          if (quickContact != null) callSpeech?.startOnPrompt(request)
          else if (withCode && pickedAt != null) callSpeech?.startAfterChoice(request, pickedAt)
        }
      }, 650)
    }
    dialog = confirmation
  }

  private fun call(contact: PhoneContact, voice: Boolean = false) {
    if (checkingCall || !active()) return
    val confirmation = dialog ?: return finish()
    val consent = CallConsent(SystemClock.elapsedRealtime(), contactEpoch)
    if (!PhoneTrusted.audioFree(this)) return close("Звуковой канал занят. Вызов отменён.")
    fun currentConsent() = consent.current(SystemClock.elapsedRealtime(), PhoneQuick.contactEpoch,
      visible = active() && confirmation === dialog && confirmation.isShowing &&
        confirmation.window?.decorView?.hasWindowFocus() == true,
      allowed = PhoneTrusted.allowed(this), audioFree = PhoneTrusted.audioFree(this))
    if (!currentConsent()) return finish()
    checkingCall = true
    callSpeech?.cancel()
    confirmation.setTitle("Проверяю номер…")
    confirmation.getButton(AlertDialog.BUTTON_POSITIVE).isEnabled = false
    confirmation.getButton(AlertDialog.BUTTON_NEUTRAL).isEnabled = false
    window.decorView.postDelayed(object : Runnable {
      override fun run() {
        if (isFinishing || isDestroyed) return
        if (!currentConsent()) return close("Проверка номера прервана. Вызов отменён.")
        window.decorView.postDelayed(this, 200)
      }
    }, 200)
    Thread({
      val current = runCatching { PhoneTrusted.readRow(this, contact) }.getOrNull()
      runOnUiThread {
        if (!currentConsent()) return@runOnUiThread finish()
        val number = contact.directTarget(current, SakuraNativeTransport.directCallsAllowed(), callAllowed())
          ?: return@runOnUiThread close("Контакт или разрешения изменились. Повторите запрос.")
        try {
          if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q ||
              getSystemService(TelephonyManager::class.java)?.isEmergencyNumber(number) != false)
            return@runOnUiThread close("Не удалось подтвердить номер для прямого вызова")
          val telecom = getSystemService(TelecomManager::class.java)
            ?: return@runOnUiThread close("На телефоне нет службы звонков")
          if (!currentConsent()) return@runOnUiThread finish()
          if (voice && (!PhoneQuick.trusts(this, contact) ||
              checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED))
            return@runOnUiThread close("Голосовое подтверждение отключено.")
          if (!PhoneTrusted.allowed(this) ||
              (aliasContact != null && (aliasContact != contact.promptKey() ||
                aliasContact != PhoneQuick.alias(this, request) || contact.promptKey() !in PhoneQuick.prompts(this))) ||
              (quickContact != null && (quickContact != contact.promptKey() ||
                contact.promptKey() !in PhoneQuick.prompts(this))) ||
              !PhoneQuick.claim(this, request.id)) return@runOnUiThread close("Вызов отменён. Проверьте разрешения.")
          if (!currentConsent()) return@runOnUiThread finish()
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
      val reminder = when (request.action) {
        "phone.sendfile" -> "Запрос передан Android. Проверьте вложение и получателя."
        "phone.event", "phone.event_place" -> "Запрос передан Android. Проверьте и сохраните событие."
        "phone.mail", "phone.share", "phone.message" -> "Проверьте текст и получателя. Отправка вручную."
        "phone.route" -> "Запрос передан Android. Проверьте маршрут."
        else -> null
      }
      if (reminder != null) Toast.makeText(this, reminder, Toast.LENGTH_LONG).show()
      finish()
    } catch (_: RuntimeException) {
      close("Нет доступного приложения для этого действия")
    }
  }

  companion object {
    private const val ACCESS = 41
    private const val PICK = 42
    private const val PHOTOS = 43
    private const val DOCUMENTS = 44
    private const val FOLDER = 45
  }
}
