package expo.modules.sakurawake

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class QuickPolicyTest {
  private val request = PhoneRequest("job_1", "phone.volume", "40", 3, 10, true)
  private val grants = setOf("phone.volume", "phone.media", "app:org.example/Main:123:456")

  @Test fun onlyExplicitBooleanEnablesQuickRequest() {
    val msg = JSONObject().put("type", "command").put("id", "job_2")
      .put("action", "phone.volume").put("arg", "40")
    assertFalse(PhoneRequest.parse(msg, 1, 0)!!.quick)
    for (flag in listOf("true", 1, false, JSONObject.NULL)) {
      assertFalse(PhoneRequest.parse(msg.put("allow_quick", flag), 1, 0)!!.quick)
    }
    assertTrue(PhoneRequest.parse(msg.put("allow_quick", true), 1, 0)!!.quick)
  }

  @Test fun requiresLocalAndRemoteConsentUnlockedAndFreshSession() {
    assertTrue(QuickPolicy.allow(request, grants, true, true, 10))
    assertFalse(QuickPolicy.allow(request.copy(quick = false), grants, true, true, 10))
    assertFalse(QuickPolicy.allow(request, emptySet(), true, true, 10))
    assertFalse(QuickPolicy.allow(request, grants, false, true, 10))
    assertFalse(QuickPolicy.allow(request, grants, true, false, 10))
    assertFalse(QuickPolicy.allow(request, grants, true, true, 10 + QuickPolicy.MAX_AGE_MS))
    assertFalse(QuickPolicy.allow(request, grants, true, true, 9))
  }

  @Test fun onlyApprovedActionsCanRunWithoutPrompt() {
    val media = request.copy(action = "phone.media", arg = "pause")
    assertTrue(QuickPolicy.allow(media, grants, true, true, 10))
    assertFalse(QuickPolicy.allow(media.copy(arg = "dial"), grants, true, true, 10))
    for (action in PhoneRequest.features - setOf("phone.volume", "phone.media", "phone.app")) {
      assertFalse(QuickPolicy.allow(request.copy(action = action), grants + action, true, true, 10))
    }
  }

  @Test fun volumeCannotExceedHalfEvenWhenRounding() {
    assertFalse(QuickPolicy.allow(request.copy(arg = "51"), grants, true, true, 10))
    for (max in 1..128) for (value in 0..50) {
      assertTrue(QuickPolicy.volumeIndex(max, value) in 0..max / 2)
    }
  }

  @Test fun appMustBeExplicitlySelectedAndUnchanged() {
    val app = request.copy(action = "phone.app", arg = "Telegram")
    fun allowed(key: String?) = QuickPolicy.allow(app, grants, true, true, 10, key)
    assertTrue(allowed("app:org.example/Main:123:456"))
    assertFalse(allowed("app:org.example/Main:123:457"))
    assertFalse(allowed("app:org.other/Main:123:456"))
    assertFalse(allowed(null))
    assertTrue(PhoneRequest.exactApp("Телеграм", "Telegram"))
    assertFalse(PhoneRequest.exactApp("Телеграм", "Telegram Test"))
    assertFalse(PhoneRequest.exactApp("Tel", "Telegram"))
  }

  @Test fun durableReplayWindowIsBounded() {
    var ids = ""
    repeat(220) { ids = QuickPolicy.recent(ids, "job_$it")!! }
    assertEquals(128, ids.split('|').size)
    assertNull(QuickPolicy.recent(ids, "job_219"))
    assertNotNull(QuickPolicy.recent(ids, "job_2"))
  }
}
