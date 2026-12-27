package expo.modules.sakurawake

import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.InputStream
import java.nio.charset.Charset
import java.util.zip.ZipInputStream

/** No temporary extraction, XML parser, external links or macros. */
internal object PhoneDocumentText {
  const val MAX_BYTES = 2 * 1024 * 1024
  const val TEXT_BYTES = 512 * 1024
  private const val MAX_ENTRIES = 128
  private val section = Regex("word/document\\.xml|xl/(?:sharedStrings|worksheets/sheet[0-9]+)\\.xml|" +
    "ppt/slides/slide[0-9]+\\.xml|content\\.xml")
  private val words = Regex("[\\p{L}0-9]+")

  enum class Match { NAME, CONTENT, NONE, UNCHECKED }

  fun supports(mime: String) = mime.startsWith("text/") ||
    mime.startsWith("application/vnd.openxmlformats-officedocument.") ||
    mime.startsWith("application/vnd.oasis.opendocument.")

  private fun bytes(stream: InputStream, limit: Int, running: () -> Boolean): ByteArray? {
    val out = ByteArrayOutputStream()
    val buffer = ByteArray(8192)
    while (true) {
      if (!running()) return null
      val read = stream.read(buffer, 0, minOf(buffer.size, limit - out.size() + 1))
      if (read == -1) return out.toByteArray()
      if (read <= 0 || read > limit - out.size()) return null
      out.write(buffer, 0, read)
    }
  }

  private fun text(data: ByteArray): String {
    if (data.size >= 2 && ((data[0].toInt() == -1 && data[1].toInt() == -2) ||
        (data[0].toInt() == -2 && data[1].toInt() == -1))) return String(data, Charsets.UTF_16)
    val decoded = String(data, Charsets.UTF_8)
    return if ('\uFFFD' in decoded) String(data, Charset.forName("windows-1251")) else decoded
  }

  private fun matches(value: String, query: String, running: () -> Boolean): Boolean {
    val needed = words.findAll(query.lowercase().replace('ё', 'е')).map { it.value }.toMutableSet()
    if (needed.isEmpty()) return false
    var count = 0
    for (match in words.findAll(value.lowercase().replace('ё', 'е'))) {
      if (++count % 512 == 0 && !running()) return false
      val word = match.value
      needed.removeAll { word.startsWith(it) }
      if (needed.isEmpty()) return true
    }
    return false
  }

  private fun office(data: ByteArray, running: () -> Boolean): String? {
    val out = StringBuilder()
    var budget = MAX_BYTES
    ZipInputStream(ByteArrayInputStream(data)).use { zip ->
      var entries = 0
      while (true) {
        val entry = zip.nextEntry ?: break
        if (++entries > MAX_ENTRIES) return null
        val value = bytes(zip, budget, running) ?: return null
        budget -= value.size
        if (!section.matches(entry.name)) continue
        var tag = false
        for (c in String(value, Charsets.UTF_8)) {
          when (c) {
            '<' -> tag = true
            '>' -> {
              tag = false
              if (out.isNotEmpty() && out.last() != ' ') out.append(' ')
            }
            else -> if (!tag) out.append(c)
          }
          if (out.length > TEXT_BYTES) return null
        }
      }
    }
    return out.toString().takeIf { it.isNotBlank() }
  }

  fun scan(stream: InputStream, mime: String, query: String, maxBytes: Int = MAX_BYTES,
           running: () -> Boolean = { true }): Match {
    if (!supports(mime)) return Match.UNCHECKED
    return try {
      val limit = if (mime.startsWith("text/")) TEXT_BYTES else MAX_BYTES
      val raw = bytes(stream, minOf(limit, maxBytes.coerceAtLeast(0)), running)
        ?: return Match.UNCHECKED
      val value = if (mime.startsWith("text/")) text(raw) else office(raw, running) ?: return Match.UNCHECKED
      if (matches(value, query, running)) Match.CONTENT else if (running()) Match.NONE else Match.UNCHECKED
    } catch (_: Exception) {
      Match.UNCHECKED
    }
  }
}
