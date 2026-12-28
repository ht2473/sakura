package expo.modules.sakurawake

import java.security.MessageDigest

/** Snapshot exactly what was shown to the user. Re-reading this row before placing a call
 * prevents a contact edit or merge from silently changing the selected destination. */
internal data class PhoneContact(
  val rowId: Long,
  val contactId: Long,
  val name: String,
  val number: String,
  val mobile: Boolean
) {
  /** Local permission changes with any selected contact field. Do not store a name or number. */
  fun voiceKey(): String {
    val key = listOf(rowId, contactId, name, number, mobile).joinToString("\u0000")
    return MessageDigest.getInstance("SHA-256").digest(key.toByteArray()).joinToString("") {
      (it.toInt() and 255).toString(16).padStart(2, '0')
    }
  }

  fun promptKey() = "$rowId:${voiceKey()}"

  /** A shortcut is only allowed to display a confirmation, never to place the call. */
  fun matchesPrompt(req: PhoneRequest, allowed: Set<String>, now: Long, alias: String? = null): Boolean =
    req.action == "phone.dial" && now - req.created in 0L until 5000L &&
      PhoneRequest.number(req.arg) == null && directTarget(this, true, true) != null &&
      promptKey() in allowed && (alias?.let { it == promptKey() } ?: PhoneRequest.contactFilter(req.arg)(name))

  /** An ordinary contact prefix may suggest a number but cannot open the microphone. */
  fun mayStartVoice(req: PhoneRequest, allowed: Set<String>, now: Long, alias: String?,
                    beforeOpen: Boolean, stillEnabled: Boolean): Boolean =
    beforeOpen && stillEnabled && matchesPrompt(req, allowed, now, alias) &&
      (alias != null || name.equals(req.arg, ignoreCase = true))

  fun directTarget(current: PhoneContact?, enabled: Boolean, permission: Boolean): String? {
    if (!enabled || !permission || !mobile || current != this || rowId <= 0 || contactId <= 0) return null
    if (name.isBlank() || name.length > 100 ||
        name.any { it.isISOControl() || it.category == CharCategory.FORMAT ||
          it.category == CharCategory.LINE_SEPARATOR || it.category == CharCategory.PARAGRAPH_SEPARATOR }) return null
    return PhoneRequest.mobileNumber(number)
  }
}
