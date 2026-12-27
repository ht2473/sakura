package expo.modules.sakurawake

import org.junit.Assert.*
import org.junit.Test

class CallChallengeTest {
  private val phrase = "Подтверждаю звонок 1 4 2 7"
  private fun attempt() = CallChallenge("1427", 100)

  @Test fun onlyExactFinalPhraseOnce() {
    for (text in listOf(phrase, "подтверждаю звонок 1427.", "Подтверждаю звонок один четыре два семь")) {
      val ticket = attempt()
      assertTrue(ticket.accept(listOf(text), 150, true))
      assertFalse(ticket.accept(listOf(text), 151, true))
    }
  }

  @Test fun wrongOrAmbiguousPhraseConsumesChallenge() {
    for (results in listOf(listOf("Да"), listOf("1427"), listOf("Не $phrase"), listOf("$phrase нет"),
      listOf("подтверждаю звонок 1428"), listOf(phrase, "Другая фраза"), emptyList())) {
      val ticket = attempt()
      assertFalse(ticket.accept(results, 150, true))
      assertFalse(ticket.accept(listOf(phrase), 151, true))
    }
  }

  @Test fun lateOrBackgroundResultCannotApprove() {
    assertFalse(attempt().accept(listOf(phrase), 99, true))
    assertFalse(attempt().accept(listOf(phrase), CallChallenge.TTL + 100, true))
    assertFalse(attempt().accept(listOf(phrase), 150, false))
  }

  @Test fun permissionIsBoundToSelectedContact() {
    val row = PhoneContact(12, 4, "Мама", "+79990000000", true)
    assertEquals(row.voiceKey(), row.copy().voiceKey())
    for (other in listOf(row.copy(rowId = 11), row.copy(contactId = 9), row.copy(name = "Мама 2"),
      row.copy(number = "+79990000001"), row.copy(mobile = false))) {
      assertNotEquals(row.voiceKey(), other.voiceKey())
    }
  }
}
