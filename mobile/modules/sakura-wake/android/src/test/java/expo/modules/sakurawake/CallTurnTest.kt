package expo.modules.sakurawake

import org.junit.Assert.*
import org.junit.Test
import expo.modules.sakurawake.CallTurn.Result

class CallTurnTest {
  private val contact = PhoneContact(12, 41, "Подтверждаю звонок", "8 (999) 555-13-04", true)
  private val reply = listOf("Подтверждаю звонок один четыре два семь")
  private fun attempt() = CallTurn(CallChallenge("1427", 0), true)
  private fun listening(): CallTurn {
    val turn = attempt()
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
    for (cancel in listOf("Отмени звонок", "Отмена!", "Не звони.")) {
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
}
