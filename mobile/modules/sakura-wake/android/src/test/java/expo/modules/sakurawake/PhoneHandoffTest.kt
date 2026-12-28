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
    assertTrue(task.namedExactly("Telegram"))
    assertFalse(task.namedExactly("Telegram Plus"))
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

  @Test fun mailHasOneOptionalRecipientAndNoImplicitShareOrQuickFallback() {
    val req = parse("mail", "*\nПроект\nВстреча в пять")!!
    val task = PhoneHandoff.from(req)
    assertFalse(req.quick)
    assertEquals(listOf(Mode.MAIL), task.modes())
    assertFalse(task.namedExactly("Mail"))
    assertNull(task.draft!!.recipient)
    assertEquals("Проект", task.draft.subject)
    assertEquals("Встреча в пять", task.draft.body)
    val to = "work.me+home@example.org"
    val selected = PhoneHandoff.from(parse("mail", "$to\nТема\nТекст | два")!!)
    assertEquals(to, selected.draft!!.recipient)
    assertTrue(selected.text.contains(to))
    assertEquals("Текст | два", selected.draft.body)
    assertNotNull(parse("mail", "$to\n" + "а".repeat(100) + "\n" + "б".repeat(500)))
  }

  @Test fun mailRejectsInjectedAddressesHeadersOrControlCharacters() {
    for (to in listOf("mailto:a@site.org", "a@b.org?cc=x@y.org", "a@@site.com", "x", "abc@example",
        "a@b.org,c@d.org", "a@b.org;c@d.org", "x%0aBcc@example.org", ".a@example.org", "a..b@example.org",
        "a@-b.corp", "a@x-.org", "a@b.c", "а@site.org", "x".repeat(65) + "@example.org")) {
      assertNull(to, parse("mail", "$to\nSubject\nBody"))
    }
    for (payload in listOf("*\n\nТекст", "*\nТема\n ", "*\nТема\nТекст\nBcc: other", "*\nТема\r\nBody",
        "*\nТема\n\u202eabc", "*\n" + "x".repeat(101) + "\ny", "*\nx\n" + "x".repeat(501))) {
      assertNull(parse("mail", payload))
    }
  }
}
