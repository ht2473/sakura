package ru.sakura.mobile.wear

import org.junit.Assert.*
import org.junit.Test

class WatchDeliveryTest {
  @Test fun manualWatchModeOverridesPhoneAndAutoHonorsIt() {
    val desk = ClanTelemetry(btConnected = true, pcOnline = true, pcPresence = "AT_DESK",
      phoneRoute = MicRouteMode.PHONE, phoneOnline = true, phoneMicReady = true)
    assertEquals("phone", desk.resolveEffectiveMic(MicRouteMode.AUTO, 1000))
    assertEquals("pc", desk.resolveEffectiveMic(MicRouteMode.PC, 1000))
    assertEquals("watch", desk.copy(phoneMicReady = false).resolveEffectiveMic(MicRouteMode.AUTO, 1000))
    assertEquals("watch", desk.copy(phoneRoute = MicRouteMode.WATCH).resolveEffectiveMic(MicRouteMode.AUTO, 1000))
  }

  @Test fun listeningAlsoProvesReceiptIfFirstAckWasLost() {
    val ack = WatchAck()
    ack.complete("listening")
    assertEquals(true, ack.await(0))
  }

  @Test fun errorDoesNotBecomeSuccessOrCauseSecondAttempt() {
    val ack = WatchAck()
    assertNull(ack.await(0))
    ack.complete("rejected")
    ack.complete("accepted")
    assertEquals(false, ack.await(0))
  }

  @Test fun delayedReceiptSurvivesFirstTimeout() {
    val ack = WatchAck()
    assertNull(ack.await(1))
    ack.complete("accepted")
    assertEquals(true, ack.await(0))
  }

  @Test fun alertsNeverInterruptRecordingThinkingSpeakingOrAmbient() {
    val cards = WatchCards()
    cards.offer("Проверить почту", 0)
    cards.offer("Проверить почту", 10)
    for (state in listOf(CoreState.LISTENING, CoreState.THINKING, CoreState.SPEAKING, CoreState.ALERT, CoreState.AOD))
      assertNull(cards.take(1000, true, state))
    assertNull(cards.take(1200, false, CoreState.IDLE))
    assertEquals("Проверить почту", cards.take(1400, true, CoreState.IDLE))
    cards.offer("Проверить почту", 1600)
    assertNull(cards.take(1700, true, CoreState.IDLE))
  }

  @Test fun backlogIsBoundedAndExpires() {
    val cards = WatchCards()
    repeat(4) { cards.offer("alert $it", it.toLong()) }
    assertEquals("alert 1", cards.take(4, true, CoreState.WAITING))
    assertNull(cards.take(120004, true, CoreState.IDLE))
  }

  @Test fun phoneInBackgroundCannotWakeDesktopWhileWalking() {
    val walking = ClanTelemetry(btConnected = true, phoneOnline = true,
      phoneMicReady = false, headphonesConnected = true, pcOnline = true,
      pcPresence = "AT_DESK", lastStepDetectedAtMs = 300)
    assertEquals("watch", walking.resolveEffectiveMic(MicRouteMode.AUTO, 1000))
    assertEquals("watch", walking.resolveEffectiveMic(MicRouteMode.PHONE, 1000))
    assertEquals("pc", walking.resolveEffectiveMic(MicRouteMode.AUTO, 11000))
  }
}
