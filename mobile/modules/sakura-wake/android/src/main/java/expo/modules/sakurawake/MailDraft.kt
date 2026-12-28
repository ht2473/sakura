package expo.modules.sakurawake

/** Exactly one optional mailbox. Never parse mailto links, headers or a comma-separated list. */
internal class MailDraft private constructor(val recipient: String?, val subject: String, val body: String) {
  val preview: String get() = "Кому — " + (recipient ?: "выберите в почтовом приложении") +
    "\nТема — " + subject + "\n\n" + body

  companion object {
    private val local = Regex("[A-Za-z0-9_+-]+")
    private val label = Regex("[A-Za-z0-9-]{1,63}")
    private val suffix = Regex("[A-Za-z]{2,63}")

    private fun validMailbox(value: String): Boolean {
      if (value.length > 120 || value.count { it == '@' } != 1) return false
      val name = value.substringBefore('@')
      val parts = value.substringAfter('@').split('.')
      return name.length in 1..64 && name.split('.').all(local::matches) &&
        parts.size >= 2 && parts.all { label.matches(it) && it.first() != '-' && it.last() != '-' } &&
        suffix.matches(parts.last())
    }

    fun parse(raw: String): MailDraft? {
      if (raw.length !in 5..722) return null
      val parts = raw.split('\n')
      if (parts.size != 3 || parts.any { field ->
          field.isBlank() || field.trim() != field || field.any { it.isISOControl() ||
            it.category == CharCategory.FORMAT || it.category == CharCategory.LINE_SEPARATOR ||
            it.category == CharCategory.PARAGRAPH_SEPARATOR }
        }) return null
      val (to, subject, body) = parts
      if ((to != "*" && !validMailbox(to)) || subject.length > 100 || body.length > 500) return null
      return MailDraft(to.takeUnless { it == "*" }, subject, body)
    }
  }
}
