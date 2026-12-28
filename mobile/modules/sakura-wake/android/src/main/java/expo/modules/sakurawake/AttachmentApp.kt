package expo.modules.sakurawake

/** The server can name a destination but never supplies a package, URI, recipient or intent. */
internal enum class AttachmentApp(val app: String, vararg val packages: String) {
  TELEGRAM("Telegram", "org.telegram.messenger", "org.telegram.messenger.web"),
  WHATSAPP("WhatsApp", "com.whatsapp"),
  GMAIL("Gmail", "com.google.android.gm"),
  OUTLOOK("Outlook", "com.microsoft.office.outlook"),
  CHOOSER("*");

  val title get() = if (this == CHOOSER) "Выбор приложения в Android" else app

  companion object {
    val formats = mapOf(
      "text/plain" to setOf("txt", "md", "csv"), "text/csv" to setOf("csv"), "text/markdown" to setOf("md"),
      "application/pdf" to setOf("pdf"), "application/msword" to setOf("doc"),
      "application/vnd.ms-powerpoint" to setOf("ppt"), "application/vnd.ms-excel" to setOf("xls"),
      "application/vnd.openxmlformats-officedocument.wordprocessingml.document" to setOf("docx"),
      "application/vnd.openxmlformats-officedocument.presentationml.presentation" to setOf("pptx"),
      "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" to setOf("xlsx"),
      "application/vnd.oasis.opendocument.text" to setOf("odt"),
      "application/vnd.oasis.opendocument.spreadsheet" to setOf("ods")
    )

    fun validDocument(name: String, mime: String) = name.length in 1..219 && name.trim() == name &&
      !name.startsWith('.') && name.substringAfterLast('.', "").lowercase() in formats[mime].orEmpty() &&
      name.none { it in "/\\:" || it.isISOControl() || it.category == CharCategory.FORMAT ||
        it.category == CharCategory.LINE_SEPARATOR || it.category == CharCategory.PARAGRAPH_SEPARATOR }

    fun parse(raw: String): Pair<AttachmentApp, String>? {
      if (raw.length !in 3..189) return null
      val target = values().firstOrNull { it.app == raw.substringBefore('\n') } ?: return null
      val query = raw.substringAfter('\n', "")
      if (query.length !in 1..180 || query.trim() != query || PhoneRequest.words(query).isEmpty() ||
          PhoneRequest.sensitive.containsMatchIn(query) || query.any {
            it in "/\\|@" || it.isISOControl() || it.category == CharCategory.FORMAT ||
              it.category == CharCategory.LINE_SEPARATOR || it.category == CharCategory.PARAGRAPH_SEPARATOR
          }) return null
      return target to query
    }
  }
}
