package expo.modules.sakurawake

import org.junit.Assert.*
import org.junit.Test

class PhoneContactTest {
  private val contact = PhoneContact(12, 41, "Максим", "8 (999) 000-00-00", true)

  @Test fun directCallRequiresSettingAndPermission() {
    assertEquals("+79990000000", contact.directTarget(contact, true, true))
    assertNull(contact.directTarget(contact, false, true))
    assertNull(contact.directTarget(contact, true, false))
    assertNull(contact.directTarget(null, true, true))
  }

  @Test fun changedContactRequiresReselection() {
    for (modified in listOf(contact.copy(rowId = 13), contact.copy(contactId = 1),
      contact.copy(name = "Макс"), contact.copy(number = "89990000001"),
      contact.copy(mobile = false))) {
      assertNull(contact.directTarget(modified, true, true))
    }
  }

  @Test fun shortInternationalServiceAndNonMobileNumbersNeverGoDirectly() {
    for (value in listOf("112", "101", "911", "*123#", "89990000000,123", "+74950000000",
      "88090000000", "+78000000000", "+19990000000", "9990000000", "+799900000000")) {
      val row = contact.copy(number = value)
      assertNull(value, row.directTarget(row, true, true))
    }
    val work = contact.copy(mobile = false)
    assertNull(work.directTarget(work, true, true))
    val spoofed = contact.copy(name = "Имя\nТелефон")
    assertNull(spoofed.directTarget(spoofed, true, true))
  }
}
