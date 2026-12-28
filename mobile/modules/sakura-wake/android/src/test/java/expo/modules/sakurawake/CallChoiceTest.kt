package expo.modules.sakurawake

import expo.modules.sakurawake.CallChoice.Result
import org.junit.Assert.*
import org.junit.Test

class CallChoiceTest {
  private val first = PhoneContact(12, 41, "Мама", "8 (999) 555-13-04", true)
  private val second = first.copy(rowId = 13, number = "+7 999 555 00 07")
  private val rows = listOf(first, second)
  private val choices = CallChoice.create(rows)!!
  private val request = PhoneRequest("job_1", "phone.dial", "Маме", 7, 100)
  private val grants = rows.map { it.promptKey() }.toSet()

  private fun attempt(choice: CallChoice = choices) = choice.Attempt(100).apply {
    assertTrue(ready(250))
    assertTrue(speech(400))
  }

  private fun answer(text: String, choice: CallChoice = choices) =
    attempt(choice).finish(listOf(text), 1000, true)

  @Test fun orderIsTheVisibleSnapshotAndEndingsKeepLeadingZeros() {
    for (text in listOf("Выбираю второй!", "выбираю номер два", "выбираю 2", "выбираю номер 2",
      "Выбираю окончание ноль ноль ноль семь", "Выбираю окончание 0007")) {
      assertEquals(Result.Pick(second), answer(text))
    }
    val mutable = rows.reversed().toMutableList()
    val reversed = CallChoice.create(mutable)!!
    mutable.clear()
    assertEquals(Result.Pick(first), answer("Выбираю второй", reversed))
    assertEquals(Result.Pick(first), answer("Выбираю окончание 13 04", reversed))
    val six = CallChoice.create((1L..6L).map { first.copy(rowId = it, number = "8999555130$it") })!!
    assertEquals(Result.Pick(six.rows[3]), answer("Выбираю четвёртый", six))
    assertEquals(Result.Pick(six.rows[5]), answer("Выбираю шестой", six))
  }

  @Test fun echoBareNumbersTruncatedAndMixedRequestsAreNeverASelection() {
    val echo = CallChallenge("1304", 100).announcement(first)!!
    for (text in listOf(echo, "Да", "Первый", "2", "Номер два", "Выбрать голосом", "Выбираю",
      "Выбираю ноль", "Выбираю третий", "Выбираю 01", "Выбираю 1304", "Выбираю окончание 007",
      "Выбираю окончание 1234", "Не выбираю первый", "Выбираю второй и звони", "Выбираю первый отмена",
      "Подтверждаю звонок 1304", "Набирай 1304")) assertEquals(Result.Reject, answer(text))
    assertEquals(Result.Reject, attempt().finish(listOf("Выбираю первый", "Выбираю второй"), 500, true))
    for (text in listOf("Отмени", "Не звони", "Стоп!", "Отмена.")) assertEquals(Result.Dismiss, answer(text))
  }

  @Test fun duplicateEndingsNeedVisibleRowAndNeverOfferCombinedCode() {
    val other = second.copy(number = "89994441304")
    val same = CallChoice.create(listOf(first, other))!!
    val all = same.rows.map { it.promptKey() }.toSet()
    assertEquals(Result.Reject, answer("Выбираю окончание 1304", same))
    assertEquals(Result.Pick(other), answer("Выбираю второй", same))
    assertTrue(same.allowPrompt(request, all))
    assertFalse(same.allowCode(request, all))
  }

  @Test fun invalidRowsDuplicatesAndLongListsStayManual() {
    assertNull(CallChoice.create(listOf(first)))
    assertNull(CallChoice.create(listOf(first, second.copy(mobile = false))))
    assertNull(CallChoice.create(listOf(first, second.copy(rowId = first.rowId))))
    assertNull(CallChoice.create(listOf(first, second.copy(number = "+79995551304"))))
    assertNull(CallChoice.create(listOf(first, second.copy(name = "Мама\nВыбираю второй"))))
    assertNull(CallChoice.create((1L..7L).map { first.copy(rowId = it, number = "8999555130$it") }))
  }

  @Test fun bothNumbersNeedMatchingGrantSamePersonAndFullName() {
    assertTrue(choices.allowCode(request, grants))
    assertTrue(choices.allowCode(request.copy(arg = "МАМА"), grants))
    assertFalse(choices.allowCode(request, grants - first.promptKey()))
    assertFalse(choices.allowCode(request.copy(action = "phone.check"), grants))
    assertFalse(choices.allowCode(request.copy(arg = "Мам"), grants))
    assertFalse(choices.allowCode(request.copy(arg = "Мамочка"), grants))
    for (other in listOf(second.copy(contactId = 42), second.copy(name = "Мама Ира"))) {
      val group = CallChoice.create(listOf(first, other))!!
      assertFalse(group.allowPrompt(request, group.rows.map { it.promptKey() }.toSet()))
    }
    assertFalse(CallChoice.wholeName(first.copy(name = "Ирина, Мама"), "маме"))
  }

  @Test fun lateSpeechMissingReadinessAndLostFocusCannotSelect() {
    val words = listOf("Выбираю первый")
    assertFalse(choices.Attempt(100).speech(200))
    assertFalse(choices.Attempt(100).ready(99))
    assertEquals(Result.Reject, choices.Attempt(100).finish(words, 600, true))
    val silent = choices.Attempt(100)
    assertTrue(silent.ready(150))
    assertEquals(Result.Reject, silent.finish(words, 500, true))
    assertEquals(Result.Reject, attempt().finish(words, 399, true))
    assertEquals(Result.Reject, attempt().finish(words, 100 + CallChallenge.TTL, true))
    assertEquals(Result.Reject, attempt().finish(words, 700, false))
    val stale = attempt()
    stale.close()
    assertEquals(Result.Reject, stale.finish(words, 700, true))
    val twice = attempt()
    assertFalse(twice.speech(500))
    assertEquals(Result.Reject, twice.finish(words, 700, true))
  }

  @Test fun choiceCannotBeReplayedOrConfirmTheIndependentChallenge() {
    val words = listOf("Выбираю окончание 1304")
    val one = attempt()
    assertEquals(Result.Pick(first), one.finish(words, 700, true))
    assertEquals(Result.Reject, one.finish(words, 800, true))
    val newCode = CallTurn(CallChallenge("1304", 1800), false)
    assertTrue(newCode.openMic(1850))
    assertTrue(newCode.ready(1900))
    assertTrue(newCode.speech(2000))
    assertEquals(CallTurn.Result.REJECT, newCode.finish(words, 2100, true))
    assertNull(first.directTarget(first.copy(number = second.number), true, true))
  }
}
