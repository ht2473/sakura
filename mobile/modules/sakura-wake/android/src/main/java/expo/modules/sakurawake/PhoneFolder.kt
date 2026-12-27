package expo.modules.sakurawake

import android.app.KeyguardManager
import android.content.Context
import android.content.Intent
import android.database.Cursor
import android.net.Uri
import android.os.CancellationSignal
import android.os.PowerManager
import android.os.SystemClock
import android.provider.DocumentsContract
import android.provider.DocumentsContract.Document
import expo.modules.sakurawake.FolderSearch.Entry
import expo.modules.sakurawake.PhoneDocumentText.Match

/** The sole persisted folder is chosen on this device. No path, provider or grant comes from a job. */
internal object PhoneFolder {
  private const val PROVIDER = "com.android.externalstorage.documents"
  private const val READ = Intent.FLAG_GRANT_READ_URI_PERMISSION
  private const val PERSIST = Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION
  private val fields = arrayOf(Document.COLUMN_DOCUMENT_ID, Document.COLUMN_DISPLAY_NAME,
    Document.COLUMN_MIME_TYPE, Document.COLUMN_SIZE, Document.COLUMN_LAST_MODIFIED)

  @Volatile var generation = 0L
    private set

  data class Selection(val tree: Uri, val epoch: Long) {
    val root: String = DocumentsContract.getTreeDocumentId(tree)
    fun uri(id: String): Uri = DocumentsContract.buildDocumentUriUsingTree(tree, id)
  }

  private fun prefs(ctx: Context) = ctx.getSharedPreferences("sakura_document_folder", Context.MODE_PRIVATE)

  fun unlocked(ctx: Context) = ctx.getSystemService(KeyguardManager::class.java)?.isDeviceLocked == false &&
    ctx.getSystemService(KeyguardManager::class.java)?.isKeyguardLocked == false &&
    ctx.getSystemService(PowerManager::class.java)?.isInteractive == true

  fun picker() = Intent(Intent.ACTION_OPEN_DOCUMENT_TREE)
    .putExtra(Intent.EXTRA_LOCAL_ONLY, true)
    .addFlags(READ or PERSIST or Intent.FLAG_GRANT_PREFIX_URI_PERMISSION)

  private fun valid(uri: Uri): Boolean = runCatching {
    val root = DocumentsContract.getTreeDocumentId(uri)
    FolderSearch.validRoot(root) && uri == DocumentsContract.buildTreeDocumentUri(PROVIDER, root)
  }.getOrDefault(false)

  @Synchronized fun selection(ctx: Context): Selection? =
    prefs(ctx).getString("tree", null)?.let(Uri::parse)?.takeIf(::valid)?.let { Selection(it, generation) }

  fun available(ctx: Context, folder: Selection) = generation == folder.epoch && runCatching {
    ctx.contentResolver.persistedUriPermissions.any { it.uri == folder.tree && it.isReadPermission }
  }.getOrDefault(false)

  private fun release(ctx: Context, uri: Uri) = runCatching {
    ctx.contentResolver.releasePersistableUriPermission(uri, READ)
  }.isSuccess || runCatching {
    ctx.contentResolver.persistedUriPermissions.none { it.uri == uri && it.isReadPermission }
  }.getOrDefault(false)

  @Synchronized fun disconnect(ctx: Context): Boolean {
    val old = selection(ctx)
    generation++
    if (old == null) return true
    val removed = prefs(ctx).edit().remove("tree").commit()
    val released = release(ctx, old.tree)
    return removed && released
  }

  @Synchronized fun connect(ctx: Context, data: Intent, epoch: Long): Boolean {
    val uri = data.data ?: return false
    if (generation != epoch || !unlocked(ctx) || !valid(uri) ||
        data.flags and (READ or PERSIST) != (READ or PERSIST)) return false
    val old = selection(ctx)
    if (runCatching { ctx.contentResolver.takePersistableUriPermission(uri, READ) }.isFailure) return false
    if (!available(ctx, Selection(uri, epoch)) ||
        !prefs(ctx).edit().putString("tree", uri.toString()).commit() ||
        (old != null && old.tree != uri && !release(ctx, old.tree))) {
      if (old?.tree != uri) release(ctx, uri)
      prefs(ctx).edit().putString("tree", old?.tree?.toString()).apply()
      return false
    }
    generation++
    return true
  }

  private fun Cursor.entry() = Entry(
    getString(0).orEmpty(), getString(1).orEmpty(), getString(2).orEmpty(),
    if (isNull(3)) null else getLong(3).takeIf { it >= 0 },
    if (isNull(4)) null else getLong(4).takeIf { it > 0 },
    getString(2) == Document.MIME_TYPE_DIR
  )

  class Reader(private val ctx: Context, val folder: Selection, private val request: PhoneRequest) {
    private val signal = CancellationSignal()
    private val deadline = SystemClock.elapsedRealtime() + 15_000
    private var nextLockCheck = 0L
    private val resolver = ctx.contentResolver

    fun cancel() = signal.cancel()

    fun current() = !signal.isCanceled && generation == folder.epoch &&
      SakuraNativeTransport.isPhoneRequestActive(request) && unlocked(ctx)

    private fun running(): Boolean {
      val now = SystemClock.elapsedRealtime()
      if (signal.isCanceled || generation != folder.epoch || now >= deadline ||
          !SakuraNativeTransport.isPhoneRequestActive(request)) return false
      // Avoid multiple binder calls on every 8 KiB read. onPause also cancels immediately.
      if (now < nextLockCheck) return true
      if (!unlocked(ctx)) return false
      nextLockCheck = now + 100
      return true
    }

    private fun metadata(id: String): Entry? {
      if (!running()) return null
      return resolver.query(folder.uri(id), fields, null, null, null, signal)?.use {
        if (it.moveToFirst()) it.entry().takeIf { entry -> entry.id == id } else null
      }
    }

    private fun list(dir: String, remaining: Int): List<Entry> {
      val uri = DocumentsContract.buildChildDocumentsUriUsingTree(folder.tree, dir)
      val rows = mutableListOf<Entry>()
      check(running())
      checkNotNull(resolver.query(uri, fields, null, null, null, signal)).use {
        while (rows.size < remaining && running() && it.moveToNext()) rows.add(it.entry())
      }
      return rows
    }

    private fun scan(file: Entry, query: String): Match {
      if (!running()) return Match.UNCHECKED
      return runCatching {
        resolver.openAssetFileDescriptor(folder.uri(file.id), "r", signal)?.use { descriptor ->
          descriptor.createInputStream().use { input ->
            PhoneDocumentText.scan(input, file.mime, query, checkNotNull(file.bytes).toInt(), ::running)
          }
        }
      }.getOrNull() ?: Match.UNCHECKED
    }

    fun search(withText: Boolean, recent: Boolean = false): FolderSearch.Result {
      check(available(ctx, folder) && metadata(folder.root)?.folder == true)
      return FolderSearch.search(folder.root, if (recent) "*" else request.arg, withText, ::running, ::list, ::scan)
    }

    fun recheck(file: Entry): PhoneTools.Document? {
      if (!available(ctx, folder) || !file.id.startsWith(folder.root + "/") ||
          !FolderSearch.unchanged(folder.root, file, metadata(file.id)) || !running()) return null
      return PhoneTools.Document(folder.uri(file.id), file.mime, file.name, file.bytes, Match.NAME)
    }
  }
}
