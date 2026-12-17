package expo.modules.sakurawake

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class DesktopWakeTest {
  private fun device(online: Boolean, presence: String?) = JSONObject().put("online", online)
    .put("stats", JSONObject().put("presence", presence))

  @Test fun automaticDesktopRequiresPresenceOnTheCorrectMachine() {
    val gesture = JSONObject().put("targetMic", "pc")
    val desk = device(true, "AT_DESK")
    assertNull(DesktopWake.target(gesture, "auto", mapOf("laptop" to desk)))
    for (pc in listOf(device(false, "AT_DESK"), device(true, "AWAY"), device(true, null))) {
      assertNull(DesktopWake.target(gesture, "auto", mapOf("pc" to pc)))
    }
    assertEquals("pc", DesktopWake.target(gesture, "auto", mapOf("pc" to desk)))
    assertNull(DesktopWake.target(gesture, "phone", mapOf("pc" to desk)))
  }

  @Test fun explicitChoiceNeverRedirectsAndMayOverridePhonePreference() {
    val devices = mapOf("pc" to device(true, "AWAY"))
    val gesture = JSONObject().put("targetMic", "pc").put("routeMode", "pc")
    assertEquals("pc", DesktopWake.target(gesture, "phone", devices))
    for (target in listOf("phone", "watch", "mostech", "other")) {
      assertNull(DesktopWake.target(gesture.put("targetMic", target), "auto", devices))
    }
  }

  @Test fun onlyMatchingFinalResultConsumesWake() {
    val state = DesktopWake()
    val first = DesktopWake.Request("r1", "w1", "pc")
    val second = DesktopWake.Request("r2", "w2", "pc")
    assertTrue(state.begin(first))
    assertFalse(state.begin(second))
    assertNull(state.take("r2"))
    assertEquals(first, state.take("r1"))
    assertNull(state.take("r1"))
    assertTrue(state.begin(second))
    assertEquals(second, state.reset())
    assertNull(state.take("r2"))
  }

  @Test fun oldServerReceiptAndNoopCannotConfirmAudio() {
    val reply = JSONObject().put("type", "remote_command_ok").put("target", "pc")
    assertFalse(DesktopWake.confirmed(reply, "pc"))
    reply.put("ok", true).put("status", "noop")
    assertFalse(DesktopWake.confirmed(reply, "pc"))
    reply.put("status", "done")
    assertTrue(DesktopWake.confirmed(reply, "pc"))
    assertFalse(DesktopWake.confirmed(reply, "laptop"))
    assertFalse(DesktopWake.confirmed(reply.put("type", "error"), "pc"))
  }

  @Test fun wifiToMobileIgnoresDelayedLossAndRepeatedCallbacks() {
    val net = DefaultNetwork<String>()
    assertTrue(net.available("wifi"))
    assertFalse(net.available("wifi"))
    assertTrue(net.available("cell"))
    assertFalse(net.lost("wifi"))
    assertFalse(net.available("cell"))
    assertTrue(net.lost("cell"))
    assertFalse(net.lost("cell"))
    assertTrue(net.available("wifi"))
  }
}
