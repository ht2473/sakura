package expo.modules.sakurawake

import expo.modules.sakurawake.PhoneHandoff.Mode
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class PhoneHandoffTest {
  private fun parse(action: String, arg: String) = PhoneRequest.parse(
    JSONObject().put("action", "phone.$action").put("arg", arg).put("type", "command")
      .put("id", "job_app").put("allow_quick", true), 1, 200
  )

  @Test fun onlyTypedActionsWithBoundedTextAndOneSeparator() {
    assertNotNull(parse("search", "а".repeat(80) + "\n" + "б".repeat(180)))
    assertNotNull(parse("share", "а".repeat(80) + "\n" + "б".repeat(500)))
    assertNotNull(parse("note", "б".repeat(500)))
    assertNull(parse("search", "*\n" + "а".repeat(181)))
    assertNull(parse("share", "*\n" + "б".repeat(501)))
    assertNull(parse("note", "б".repeat(501)))
    assertNull(parse("note", "text\nanother"))
    for (action in listOf("search", "share")) {
      for (arg in listOf("одна строка", "!!!\nx", "x\n", "a\n  ", "\nabc", "x\ny\nz", "*\nhi\u202e",
        "x\nhello\u2028there", "x\r\nz", "x\nz\t", "x".repeat(81) + "\ny")) assertNull(parse(action, arg))
    }
    assertNull(parse("intent", "android.intent.action.VIEW"))
  }

  @Test fun aliasesOnlyFilterLocalApplications() {
    val task = PhoneHandoff.from(parse("search", "Телеграме\nёжик")!!)
    assertTrue(task.matches("Telegram", "org.telegram.messenger"))
    assertFalse(task.matches("Other", "telegram"))
    assertEquals("ёжик", task.text)
    assertEquals(listOf(Mode.SEARCH, Mode.MAP, Mode.WEB), task.modes())
    val maps = PhoneHandoff.from(parse("search", "гугл карты\nтеатр")!!)
    assertTrue(maps.matches("Карты", "com.google.android.apps.maps"))
    assertFalse(maps.matches("Карты", "other"))
  }

  @Test fun textIsDataAndRequiresAnExplicitHandoff() {
    val text = "intent://example.org/#Intent;action=android.intent.action.CALL;end"
    for (action in listOf("search", "share", "note")) {
      val req = parse(action, if (action == "note") text else "*\n$text")!!
      val task = PhoneHandoff.from(req)
      assertEquals(text, task.text)
      assertTrue(task.matches("Приложение", "any"))
      assertFalse(QuickPolicy.allow(req, setOf(req.action), true, true, 201))
      if (action == "share") assertEquals(listOf(Mode.SHARE), task.modes())
      if (action == "note") assertEquals(listOf(Mode.NOTE), task.modes())
    }
  }
}
