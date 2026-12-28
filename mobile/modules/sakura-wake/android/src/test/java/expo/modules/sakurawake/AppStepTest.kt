package expo.modules.sakurawake

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class AppStepTest {
  private fun parse(arg: String) = PhoneRequest.parse(
    JSONObject().put("action", "phone.ui").put("id", "job_42").put("type", "command")
      .put("arg", arg).put("allow_quick", true), 1, 100
  )

  @Test fun onlyTwoApplicationsAndNamedOperations() {
    val youtube = parse("YouTube\nsearch\nролики о море")!!
    assertFalse(youtube.quick)
    assertFalse(QuickPolicy.allow(youtube, setOf("phone.ui"), true, true, 110))
    assertEquals("com.google.android.youtube", AppStep.parse(youtube.arg)?.app?.pkg)
    assertEquals("org.wikipedia", AppStep.parse("Википедии\ndown")?.app?.pkg)
    assertEquals(AppStep.Tab.HOME, AppStep.parse("Ютубе\ntab\nГлавная")?.tab)
    assertEquals(AppStep.Tab.SHORTS, AppStep.parse("ютюб\ntab\nShorts")?.tab)
    assertEquals(AppStep.Tab.EXPLORE, AppStep.parse("Wikipedia\ntab\nЛента")?.tab)
    assertEquals(AppStep.Tab.FIND, AppStep.parse("Википедия\ntab\nПоиск")?.tab)
    assertNotNull(parse("Wikipedia\nup"))
    for (arg in listOf("Telegram\nsearch\nтема", "com.android.settings\ndown", "YouTube\nclick\nHome",
        "*\nup", "YouTube\ndown\nmore", "YouTube\ntab\nПодписаться", "Wikipedia\ntab\nShorts",
        "Wikipedia\ntab\nHistory", "YouTube\nsearch", "YouTube\nsearch\nx\nup", "YouTube\ndown\n")) {
      assertNull(arg, parse(arg))
    }
  }

  @Test fun noCodesLinksOrUnrestrictedPayloads() {
    for (arg in listOf("Пароль банка", "код подтверждения", "secret token", "ПИН 12 34",
        "1 2 3 4 тест", "http://example.org", "123", "test@example.org", "a\u202eb",
        "тест\tпоиск", "x".repeat(101))) assertNull(parse("YouTube\nsearch\n$arg"))
    assertNotNull(parse("Wikipedia\nsearch\n" + "я".repeat(100)))
  }

  @Test fun oneButtonPressRequiresRecentWindowOfSelectedPackage() {
    val gate = StepWindow("org.wikipedia", 100)
    gate.observe("org.wikipedia", 7, 101)
    assertEquals(7, gate.take(102, true))
    assertNull(gate.take(103, true))
    gate.observe("org.wikipedia", 8, 104)
    assertNull(gate.take(105, true))
    for (wrong in listOf("com.android.settings", "com.google.android.youtube", "", null)) {
      val other = StepWindow("org.wikipedia", 100)
      other.observe(wrong, 5, 120)
      assertNull(other.take(121, true))
    }
  }

  @Test fun expiredConsentAndFailedPressCannotBeReused() {
    for ((at, unlocked) in listOf(110L to false, 99L to true, 30100L to true)) {
      val gate = StepWindow("org.wikipedia", 100)
      gate.observe("org.wikipedia", 7, 101)
      assertNull(gate.take(at, unlocked))
      assertNull(gate.take(111, true))
    }
    val gate = StepWindow("org.wikipedia", 100)
    gate.observe("org.wikipedia", 8, 99)
    assertNull(gate.take(110, true))
    gate.observe("org.wikipedia", 7, 120)
    assertNull(gate.take(121, true))
  }

  @Test fun onlyFocusedEmptySearchWithoutSensitiveInputTypes() {
    val step = AppStep.parse("YouTube\nsearch\nморе")!!
    assertTrue(step.acceptsSearchField(true, true, true, 0, 0, true))
    assertFalse(step.acceptsSearchField(false, true, true, 0, 0, true))
    assertFalse(step.acceptsSearchField(true, false, true, 0, 0, true))
    assertFalse(step.acceptsSearchField(true, true, false, 0, 0, true))
    assertFalse(step.acceptsSearchField(true, true, true, 0, 3, true))
    assertFalse(step.acceptsSearchField(true, true, true, -1, -1, true))
    assertFalse(step.acceptsSearchField(true, true, true, 0, 0, false))
    assertFalse(AppStep.parse("Wikipedia\ndown")!!.acceptsSearchField(true, true, true, 0, 0, true))
  }

  @Test fun searchOpenerRequiresBothTheFixedResourceAndItsCurrentAccessibilityLabel() {
    val yt = AppStep.parse("YouTube\nsearch\nморе")!!
    val wiki = AppStep.parse("Wikipedia\nsearch\nморе")!!
    val indexed = "com.google.android.youtube:id/menu_item_1"
    val dedicated = "org.wikipedia:id/search_container"
    assertTrue(yt.acceptsSearchButton(indexed, "Search"))
    assertTrue(yt.acceptsSearchButton(indexed, "Поиск"))
    assertTrue(wiki.acceptsSearchButton(dedicated, "Search Wikipedia"))
    assertTrue(wiki.acceptsSearchTab("org.wikipedia:id/main_nav_bar", "Поиск"))
    assertFalse(wiki.acceptsSearchTab("org.wikipedia:id/main_nav_bar", "Поиск по истории"))
    assertFalse(wiki.acceptsSearchTab("org.wikipedia:id/dialog", "Поиск"))
    assertFalse(yt.acceptsSearchTab("org.wikipedia:id/main_nav_bar", "Поиск"))
    for (label in listOf(null, "Search with voice", "Поиск в чате", "Отправить", "Search ", "search")) {
      assertFalse(yt.acceptsSearchButton(indexed, label))
    }
    assertFalse(wiki.acceptsSearchButton(indexed, "Search"))
    assertFalse(yt.acceptsSearchButton(dedicated, "Search"))
    assertFalse(yt.acceptsSearchButton("com.google.android.youtube:id/subscribe", "Search"))
    assertFalse(AppStep.parse("YouTube\ndown")!!.acceptsSearchButton(indexed, "Search"))
  }

  @Test fun onlyOneConfirmedSearchWindowCanReceiveText() {
    val flow = SearchTransition("org.wikipedia", 7, 100)
    assertTrue(flow.matches(7))
    assertEquals(SearchTransition.Decision.WAIT, flow.inspect(150, true, 7, true, false))
    flow.observe("org.wikipedia", 8, 99)
    flow.observe("other", 8, 180)
    assertFalse(flow.matches(8))
    assertEquals(SearchTransition.Decision.WAIT, flow.inspect(210, true, 8, true, true))
    flow.observe("org.wikipedia", 8, 230)
    assertFalse(flow.matches(7))
    assertEquals(SearchTransition.Decision.READY, flow.inspect(250, true, 8, true, true))
    assertEquals(SearchTransition.Decision.STOP, flow.inspect(251, true, 8, true, true))
    assertEquals(SearchTransition.Decision.READY,
      SearchTransition("org.wikipedia", 7, 100).inspect(140, true, 7, true, true))
  }

  @Test fun switchingAppsLosingConsentOrAnUnexpectedWindowAbortsSearch() {
    for ((now, same, active) in listOf(Triple(120L, false, true), Triple(120L, true, false),
        Triple(2500L, true, true), Triple(99L, true, true))) {
      val flow = SearchTransition("org.wikipedia", 7, 100)
      assertEquals(SearchTransition.Decision.STOP, flow.inspect(now, same, 7, active, true))
      assertEquals(SearchTransition.Decision.STOP, flow.inspect(300, true, 7, true, true))
    }
    val flow = SearchTransition("org.wikipedia", 7, 100)
    flow.observe("org.wikipedia", 8, 200)
    flow.observe("org.wikipedia", 9, 250)
    assertEquals(SearchTransition.Decision.STOP, flow.inspect(300, true, 9, true, true))
  }
}
