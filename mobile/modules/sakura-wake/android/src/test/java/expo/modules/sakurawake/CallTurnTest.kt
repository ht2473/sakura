package expo.modules.sakurawake

import org.junit.Assert.*
import org.junit.Test
import expo.modules.sakurawake.CallTurn.Result

class CallTurnTest {
  private val contact = PhoneContact(12, 41, "Подтверждаю звонок", "8 (999) 555-13-04", true)
  private val reply = listOf("Подтверждаю звонок один четыре два семь")
  private fun attempt() = CallTurn(CallChallenge("1427", 0), true)
  private fun listening(turn: CallTurn = attempt()): CallTurn {
    assertTrue(turn.finishedOutput(4000))
    assertTrue(turn.openMic(4000 + CallTurn.QUIET_MS))
    assertTrue(turn.ready(5000))
    assertTrue(turn.speech(5500))
    return turn
  }

  @Test fun motherAliasToLocalPromptAndSingleDecisionWithoutAndroidCalls() {
    val label = CallAliases.assign(emptySet(), contact, "мама")!!
    val request = PhoneRequest("job_1", "phone.dial", "Маме", 7, 100)
    val key = CallAliases.lookup(label, request.arg)
    assertTrue(contact.mayStartVoice(request, setOf(contact.promptKey()), 980, key, true, true))
    val turn = listening()
    val prompt = turn.challenge.announcement(contact)!!
    assertFalse(prompt.contains("подтверждаю", ignoreCase = true))
    assertFalse(prompt.contains("маме", ignoreCase = true))
    assertFalse(prompt.contains("999"))
    assertTrue(prompt.contains("один, три, ноль, четыре"))
    assertTrue(prompt.contains("один, четыре, два, семь"))
    assertNull(turn.challenge.announcement(contact.copy(mobile = false)))
    assertEquals(Result.ACCEPT, turn.finish(reply, 8200, true))
    assertEquals(Result.REJECT, turn.finish(reply, 8300, true))
    assertNull(contact.directTarget(contact.copy(number = "89995551305"), true, true))
  }

  @Test fun noEchoOrAmbiguousResultCanBeConsent() {
    val echo = attempt().challenge.announcement(contact)!!
    for (words in listOf(listOf(echo), listOf("код 1427"), listOf("1427"), listOf("да"),
      listOf("подтверждаю звонок 1428"), reply + "отмена", emptyList())) {
      val turn = listening()
      assertEquals(Result.REJECT, turn.finish(words, 8000, true))
      assertEquals(Result.REJECT, turn.finish(reply, 8100, true))
    }
    for (cancel in listOf("Отмени звонок", "Отмена!", "Не звони.", "Не набирай", "Стоп", "Отмени")) {
      val turn = listening()
      assertEquals(Result.DISMISS, turn.finish(listOf(cancel), 6000, true))
      assertEquals(Result.REJECT, turn.finish(reply, 7000, true))
    }
  }

  @Test fun microphoneRequiresCompletedOutputAndQuietPeriod() {
    val early = attempt()
    assertFalse(early.openMic(4000))
    assertFalse(early.finishedOutput(4200))
    val echo = attempt()
    assertTrue(echo.finishedOutput(4000))
    assertFalse(echo.openMic(4000 + CallTurn.QUIET_MS - 1))
    assertFalse(echo.openMic(6000))
    assertFalse(attempt().ready(4000))
    assertEquals(Result.REJECT, attempt().finish(reply, 4000, true))
    val missingSpeech = CallTurn(CallChallenge("1427", 0), false)
    assertTrue(missingSpeech.openMic(0))
    assertTrue(missingSpeech.ready(20))
    assertEquals(Result.REJECT, missingSpeech.finish(reply, 800, true))
  }

  @Test fun stalePlaybackFocusAndDeadlineAbortAttempt() {
    val cancelled = attempt()
    cancelled.close()
    assertFalse(cancelled.finishedOutput(5000))
    assertFalse(cancelled.openMic(6000))
    assertEquals(Result.REJECT, listening().finish(reply, 8000, false))
    assertEquals(Result.REJECT, listening().finish(reply, CallChallenge.TTL, true))
    assertEquals(Result.REJECT, listening().finish(reply, 4999, true))
    assertEquals(Result.REJECT, listening().finish(reply, 5499, true))
    val repeated = listening()
    assertFalse(repeated.ready(6000))
    assertEquals(Result.REJECT, repeated.finish(reply, 7000, true))
  }

  @Test fun existingSilentChallengeAlsoNeedsFreshSpeechAndOnlyOneFinalResult() {
    val turn = CallTurn(CallChallenge("1427", 0), false)
    assertTrue(turn.openMic(100))
    assertTrue(turn.ready(300))
    assertTrue(turn.speech(500))
    assertEquals(Result.ACCEPT, turn.finish(reply, 3000, true))
    assertEquals(Result.REJECT, turn.finish(reply, 3100, true))
    assertFalse(turn.openMic(3200))
  }

  @Test fun shortPhraseIsExclusiveAndNeverSpokenBySakura() {
    fun compact() = listening(CallTurn(CallChallenge("1427", 0, short = true), true))
    val echo = compact().challenge.announcement(contact)!!
    assertFalse(echo.contains("набирай", ignoreCase = true))
    for (answer in listOf("Набирай один четыре два семь!", "набирай 1427", "Набирай 1 4 2 7")) {
      assertEquals(Result.ACCEPT, compact().finish(listOf(answer), 6000, true))
      assertEquals(Result.REJECT, listening().finish(listOf(answer), 6000, true))
    }
    for (answer in listOf(echo, "Да", "Набирай", "код 1427", "1427", "Звони 1427", "Не набирай 1427",
      "Набирай 142", "Набирай 1428", "Подтверждаю звонок 1427", "Набирай 1427 отмена")) {
      assertEquals(Result.REJECT, compact().finish(listOf(answer), 6000, true))
    }
    assertEquals(Result.REJECT, compact().finish(listOf("Набирай 1427", "Отмена"), 6000, true))
    assertEquals(Result.DISMISS, compact().finish(listOf("Не звони"), 6000, true))
  }

  @Test fun explicitRepeatRevokesFirstCodeAndCanOnlyHappenOnce() {
    for (request in listOf("Повтори код", "Ещё раз!", "повтори", "еще раз")) {
      val first = listening()
      assertEquals(Result.REPEAT, first.finish(listOf(request), 6100, true))
      assertEquals(Result.REJECT, first.finish(reply, 6200, true))
      val replacement = CallChallenge.create(0, exclude = first.challenge.code)
      assertNotEquals(first.challenge.code, replacement.code)
      val next = listening(CallTurn(replacement, true, second = true))
      assertEquals(Result.REJECT, next.finish(reply, 6500, true))
      val last = listening(CallTurn(CallChallenge("5678", 0), true, second = true))
      assertEquals(Result.REJECT, last.finish(listOf(request), 6800, true))
    }
    val fresh = listening(CallTurn(CallChallenge("5678", 0, true), true, second = true))
    assertEquals(Result.ACCEPT, fresh.finish(listOf("Набирай 5678"), 6500, true))
  }

  @Test fun expiredUnfocusedOrAmbiguousSpeechCannotReopenMicrophone() {
    val request = listOf("Повтори код")
    assertEquals(Result.REJECT, listening().finish(request, 7000, false))
    assertEquals(Result.REJECT, listening().finish(request, CallChallenge.TTL, true))
    assertEquals(Result.REJECT, listening().finish(request + "Отмена", 7000, true))
    assertEquals(Result.REJECT, listening().finish(listOf("Не повтори код"), 7000, true))
    val cancelled = listening()
    cancelled.close()
    assertEquals(Result.REJECT, cancelled.finish(request, 7000, true))
  }

  @Test fun pendingContactReadCannotOutliveFocusTimeGrantsOrAudio() {
    val fresh = CallConsent(100, 8)
    assertTrue(fresh.current(100, 8, true, true, true))
    assertTrue(fresh.current(100 + CallConsent.TTL - 1, 8, true, true, true))
    assertFalse(fresh.current(100 + CallConsent.TTL, 8, true, true, true))
    assertFalse(CallConsent(100, 8).current(99, 8, true, true, true))
    for (condition in 0..3) {
      val approval = CallConsent(100, 8)
      assertFalse(approval.current(110, if (condition == 0) 9L else 8L,
        visible = condition != 1, allowed = condition != 2, audioFree = condition != 3))
      assertFalse(approval.current(120, 8, true, true, true))
    }
  }
}
