package expo.modules.sakurawake

import expo.modules.sakurawake.PhoneDocumentText.Match
import java.util.Calendar

/** Only the local Android ExternalStorageProvider uses these volume:path document ids.
 * Never reinterpret a server argument as a path or turn an id into a filesystem handle. */
internal object FolderSearch {
  const val MAX_ROWS = 500
  const val MAX_FOLDERS = 24
  const val MAX_DEPTH = 4
  const val MAX_RESULTS = 20
  const val MAX_TEXT_FILES = 20
  const val MAX_TOTAL = 8 * 1024 * 1024
  private val volume = Regex("primary|[A-Fa-f0-9]{4,8}(?:-[A-Fa-f0-9]{4,12})+")
  private val hidden = setOf(CharCategory.FORMAT, CharCategory.LINE_SEPARATOR, CharCategory.PARAGRAPH_SEPARATOR)
  private val extensions = setOf("txt", "md", "csv", "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods")
  private val months = listOf("январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август",
    "сентябрь", "октябрь", "ноябрь", "декабрь")
  private val glue = setOf("файл", "документ", "по", "теме", "тему", "на", "про", "о", "за", "в", "формате", "формат")

  private fun formats(word: String) = when (word) {
    in extensions -> setOf(word)
    "пдф" -> setOf("pdf")
    "word", "ворд" -> setOf("doc", "docx")
    "excel", "эксель" -> setOf("xls", "xlsx")
    "таблица", "таблицу" -> setOf("xls", "xlsx", "csv", "ods")
    "презентация", "презентацию", "powerpoint" -> setOf("ppt", "pptx")
    else -> emptySet()
  }

  private fun safe(name: String) = name.length in 1..219 && name == name.trim() &&
    !name.startsWith('.') && name.none { it in "/\\:" || it.isISOControl() ||
      it.category in hidden }

  fun validRoot(id: String): Boolean {
    if (id.length > 1024 || !volume.matches(id.substringBefore(':'))) return false
    val path = id.substringAfter(':', "")
    return !path.equals("Download", true) && !path.substringBefore('/').equals("Android", true) &&
      path.split('/').all(::safe)
  }

  data class Entry(val id: String, val name: String, val mime: String, val bytes: Long?,
                   val modified: Long?, val folder: Boolean = false)
  data class Hit(val entry: Entry, val match: Match)
  data class Result(val hits: List<Hit>, val limited: Boolean, val unchecked: Int)

  fun unchanged(root: String, chosen: Entry, current: Entry?): Boolean =
    chosen == current && !chosen.folder && chosen.mime in PhoneTools.supported &&
      chosen.id.startsWith(root + "/") && chosen.id.endsWith("/" + chosen.name) &&
      chosen.id.removePrefix(root + "/").split('/').all(::safe)

  private class Query(value: String, now: Long) {
    private val words = PhoneRequest.words(value).toMutableList()
    private val week = words.windowed(2).indexOf(listOf("за", "неделю"))
    private val date = when {
      words.remove("вчера") -> 1
      words.remove("сегодня") -> 0
      week >= 0 -> {
        repeat(2) { words.removeAt(week) }
        6
      }
      else -> null
    }
    private val start = Calendar.getInstance().apply {
      timeInMillis = now
      set(Calendar.HOUR_OF_DAY, 0)
      set(Calendar.MINUTE, 0)
      set(Calendar.SECOND, 0)
      set(Calendar.MILLISECOND, 0)
    }
    private val end = start.timeInMillis.takeIf { date == 1 } ?: (now + 1)
    private val since = start.apply { add(Calendar.DATE, -(date ?: 0)) }.timeInMillis
    private val types = (words.firstOrNull { it in extensions } ?: words.firstOrNull { formats(it).isNotEmpty() })
      ?.also { words.remove(it) }?.let(::formats).orEmpty()
    private val tokens = words.distinct().filterNot { it in glue || formats(it).any(types::contains) }
      .ifEmpty { if (types.isEmpty() && date == null) words else emptyList() }
    private val includeMonth = tokens.any { it in months }
    fun missing(file: Entry): String {
      val label = PhoneRequest.words(file.name).toMutableList()
      if (includeMonth && file.modified != null) {
        val date = Calendar.getInstance().apply { timeInMillis = file.modified }
        label.add(months[date.get(Calendar.MONTH)])
        label.add(date.get(Calendar.YEAR).toString())
      }
      return tokens.filterNot { token -> label.any { it.startsWith(token) } }.joinToString(" ")
    }
    fun accepts(file: Entry): Boolean =
      (date == null || (file.modified ?: 0) in since until end) &&
        (types.isEmpty() || file.name.substringAfterLast('.', "").lowercase() in types)
  }

  fun search(root: String, query: String, withText: Boolean, running: () -> Boolean,
             list: (String, Int) -> List<Entry>, scan: (Entry, String) -> Match,
             now: Long = System.currentTimeMillis()): Result {
    require(validRoot(root))
    val q = Query(query, now)
    val dirs = arrayListOf(root to 0)
    val visited = hashSetOf(root)
    val files = mutableListOf<Entry>()
    var rows = 0
    var limited = false
    var index = 0
    while (index < dirs.size && running() && rows < MAX_ROWS) {
      val (dir, depth) = dirs[index++]
      val children = try {
        list(dir, MAX_ROWS - rows)
      } catch (e: Exception) {
        if (dir == root || e is SecurityException) throw e
        limited = true
        continue
      }
      for (child in children) {
        if (rows >= MAX_ROWS || !running()) break
        rows++
        if (!safe(child.name) || child.id != dir + "/" + child.name || !visited.add(child.id)) continue
        if (child.folder) {
          if (depth < MAX_DEPTH && dirs.size < MAX_FOLDERS) dirs.add(child.id to depth + 1)
          else limited = true
        } else if (child.mime in PhoneTools.supported && q.accepts(child)) {
          files.add(child)
        }
      }
    }
    val hits = mutableListOf<Hit>()
    val pending = mutableListOf<Pair<Entry, String>>()
    for (file in files.sortedByDescending { it.modified }) {
      if (!running()) break
      val missing = q.missing(file)
      if (missing.isEmpty()) hits.add(Hit(file, Match.NAME))
      else if (withText) pending.add(file to missing)
    }
    var unchecked = 0
    var left = MAX_TOTAL
    var reads = 0
    for ((file, missing) in pending) {
      if (!running() || hits.size >= MAX_RESULTS || reads >= MAX_TEXT_FILES) {
        limited = true
        break
      }
      val cap = if (file.mime.startsWith("text/")) PhoneDocumentText.TEXT_BYTES else PhoneDocumentText.MAX_BYTES
      val size = file.bytes
      if (!PhoneDocumentText.supports(file.mime) || size == null || size !in 1L..minOf(left, cap).toLong()) {
        unchecked++
        continue
      }
      left -= size.toInt()
      reads++
      when (scan(file, missing)) {
        Match.CONTENT -> hits.add(Hit(file, Match.CONTENT))
        Match.UNCHECKED -> unchecked++
        else -> Unit
      }
    }
    return Result(hits.take(MAX_RESULTS), limited || rows >= MAX_ROWS || !running() ||
      hits.size > MAX_RESULTS, unchecked)
  }
}
