package expo.modules.sakurawake

/** Snapshot exactly what was shown to the user. Re-reading this row before placing a call
 * prevents a contact edit or merge from silently changing the selected destination. */
internal data class PhoneContact(
  val rowId: Long,
  val contactId: Long,
  val name: String,
  val number: String,
  val mobile: Boolean
) {
  fun directTarget(current: PhoneContact?, enabled: Boolean, permission: Boolean): String? {
    if (!enabled || !permission || !mobile || current != this || rowId <= 0 || contactId <= 0) return null
    if (name.isBlank() || name.length > 100 ||
        name.any { it.isISOControl() || it.category == CharCategory.FORMAT }) return null
    return PhoneRequest.mobileNumber(number)
  }
}
