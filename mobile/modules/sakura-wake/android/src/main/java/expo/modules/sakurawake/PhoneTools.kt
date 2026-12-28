package expo.modules.sakurawake

import android.content.ClipData
import android.content.ContentUris
import android.content.Context
import android.content.Intent
import android.media.AudioManager
import android.net.Uri
import android.os.Build
import android.os.SystemClock
import android.provider.CalendarContract
import android.provider.DocumentsContract
import android.provider.OpenableColumns
import android.provider.Settings
import android.view.KeyEvent

/** Each operation is initiated locally. No URI, package, Android setting or key code comes from the network. */
internal object PhoneTools {
  fun settings(context: Context, key: String): Intent = when (key) {
    "wifi" -> Intent(Settings.ACTION_WIFI_SETTINGS)
    "bluetooth" -> Intent(Settings.ACTION_BLUETOOTH_SETTINGS)
    "sound" -> Intent(Settings.ACTION_SOUND_SETTINGS)
    "battery" -> Intent(Settings.ACTION_BATTERY_SAVER_SETTINGS)
    "storage" -> Intent(Settings.ACTION_INTERNAL_STORAGE_SETTINGS)
    "apps" -> Intent(Settings.ACTION_MANAGE_APPLICATIONS_SETTINGS)
    "display" -> Intent(Settings.ACTION_DISPLAY_SETTINGS)
    "location" -> Intent(Settings.ACTION_LOCATION_SOURCE_SETTINGS)
    "notifications" -> when {
      Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU -> Intent(Settings.ACTION_ALL_APPS_NOTIFICATION_SETTINGS)
      Build.VERSION.SDK_INT >= Build.VERSION_CODES.O -> Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
        .putExtra(Settings.EXTRA_APP_PACKAGE, context.packageName)
      else -> Intent(Settings.ACTION_SETTINGS)
    }
    else -> error("Unknown setting")
  }

  fun calendar(date: String): Intent {
    val day = PhoneRequest.dayFormat().parse(date)!!
    val uri = CalendarContract.CONTENT_URI.buildUpon().appendPath("time")
    ContentUris.appendId(uri, day.time)
    return Intent(Intent.ACTION_VIEW, uri.build())
  }

  fun media(context: Context, key: String): String {
    val code = when (key) {
      "play" -> KeyEvent.KEYCODE_MEDIA_PLAY
      "pause" -> KeyEvent.KEYCODE_MEDIA_PAUSE
      "next" -> KeyEvent.KEYCODE_MEDIA_NEXT
      "previous" -> KeyEvent.KEYCODE_MEDIA_PREVIOUS
      else -> error("Unknown media command")
    }
    val audio = context.getSystemService(Context.AUDIO_SERVICE) as AudioManager
    val now = SystemClock.uptimeMillis()
    audio.dispatchMediaKeyEvent(KeyEvent(now, now, KeyEvent.ACTION_DOWN, code, 0))
    audio.dispatchMediaKeyEvent(KeyEvent(now, now, KeyEvent.ACTION_UP, code, 0))
    return "Команда передана Android. Проверьте плеер."
  }

  fun volume(context: Context, percent: Int): String {
    val audio = context.getSystemService(Context.AUDIO_SERVICE) as AudioManager
    val stream = AudioManager.STREAM_MUSIC
    val max = audio.getStreamMaxVolume(stream)
    if (audio.isVolumeFixed || max <= 0) return "Громкость регулируется на подключённом устройстве"
    val index = (max * percent + 50) / 100
    audio.setStreamVolume(stream, index, AudioManager.FLAG_SHOW_UI)
    val actual = audio.getStreamVolume(stream)
    val result = (actual * 100 + max / 2) / max
    return if (actual == index) "Громкость мультимедиа $result%" else "Android ограничил громкость до $result%"
  }

  data class App(val label: String, val packageName: String, val intent: Intent)

  fun apps(context: Context, query: String? = null): List<App> {
    val pm = context.packageManager
    val main = Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER)
    return pm.queryIntentActivities(main, 0).mapNotNull { item ->
      val info = item.activityInfo
      if (!info.exported || !info.enabled || !info.applicationInfo.enabled) return@mapNotNull null
      val name = item.loadLabel(pm).toString().filterNot {
        it.isISOControl() || it.category == CharCategory.FORMAT
      }.take(80)
      if (name.isBlank() || (query != null && !PhoneRequest.matchesApp(query, name))) return@mapNotNull null
      App(name, info.packageName, Intent(main).setClassName(info.packageName, info.name)
        .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
    }.distinctBy { it.intent.component }.sortedBy { it.label }
  }

  data class Document(val uri: Uri, val mime: String, val name: String, val size: Long?,
                      val match: PhoneDocumentText.Match, val modified: Long? = null)

  val supported = AttachmentApp.formats.keys

  fun picker() = Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
    .setType("*/*").putExtra(Intent.EXTRA_MIME_TYPES, supported.toTypedArray())
    .putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true)

  fun document(context: Context, uri: Uri, query: String, searchText: Boolean, running: () -> Boolean,
               attachment: Boolean = false): Document? {
    if (uri.scheme != "content" || !DocumentsContract.isDocumentUri(context, uri)) return null
    // The manual picker grants access to individual documents, never a tree or a provider root.
    if (attachment && (uri != DocumentsContract.buildDocumentUri(uri.authority, DocumentsContract.getDocumentId(uri)) ||
        !readable(context, uri))) return null
    val resolver = context.contentResolver
    val mime = resolver.getType(uri)?.takeIf { it in supported } ?: return null
    val basic = arrayOf(OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE)
    val fields = if (attachment) basic + DocumentsContract.Document.COLUMN_LAST_MODIFIED else basic
    return resolver.query(uri, fields, null, null, null)?.use {
      if (!it.moveToFirst()) return null
      val name = it.getString(0)?.takeIf { label ->
        label.isNotBlank() && label.length < 220 &&
          label.none { c -> c.isISOControl() || c.category == CharCategory.FORMAT }
      } ?: return null
      val size = if (it.isNull(1)) null else it.getLong(1).takeIf { bytes -> bytes >= 0 }
      if (attachment && !AttachmentApp.validDocument(name, mime)) return null
      val modified = if (attachment && it.columnCount >= 3 && !it.isNull(2)) it.getLong(2) else null
      val match = when {
        query == "*" || PhoneRequest.matchesLabel(query, name) -> PhoneDocumentText.Match.NAME
        !searchText || !running() -> PhoneDocumentText.Match.NONE
        !PhoneDocumentText.supports(mime) || (size != null && size > PhoneDocumentText.MAX_BYTES) ->
          PhoneDocumentText.Match.UNCHECKED
        else -> runCatching {
          resolver.openInputStream(uri)?.use { input -> PhoneDocumentText.scan(input, mime, query, running = running) }
        }.getOrNull() ?: PhoneDocumentText.Match.UNCHECKED
      }
      Document(uri, mime, name, size, match, modified)
    }
  }

  private fun readable(context: Context, uri: Uri) =
    context.checkUriPermission(uri, android.os.Process.myPid(), android.os.Process.myUid(),
      Intent.FLAG_GRANT_READ_URI_PERMISSION) == android.content.pm.PackageManager.PERMISSION_GRANTED

  fun attachmentIntent(context: Context, file: Document, app: AttachmentApp,
                       selected: PhoneHandoff.Target?): Intent? {
    if (file.uri.scheme != "content" || !DocumentsContract.isDocumentUri(context, file.uri) ||
        !AttachmentApp.validDocument(file.name, file.mime) || !readable(context, file.uri)) return null
    if (app == AttachmentApp.CHOOSER && selected == null) return openDocument(file, true)
    if (selected == null || selected.component.packageName !in app.packages ||
        selected !in PhoneHandoff.attachments(context, app, file.mime)) return null
    return documentIntent(file, true).setComponent(selected.component)
  }

  private fun documentIntent(file: Document, share: Boolean): Intent {
    val intent = if (share) Intent(Intent.ACTION_SEND).setType(file.mime)
      .putExtra(Intent.EXTRA_STREAM, file.uri)
    else Intent(Intent.ACTION_VIEW).setDataAndType(file.uri, file.mime)
    intent.clipData = ClipData.newRawUri("Документ", file.uri)
    intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
    return intent
  }

  fun openDocument(file: Document, share: Boolean): Intent = Intent.createChooser(documentIntent(file, share),
    if (share) "Поделиться документом" else "Открыть документ")
}
