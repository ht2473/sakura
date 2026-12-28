package expo.modules.sakurawake

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class PhoneRequestTest {
  private fun msg(arg: Any, action: String = "phone.dial", id: String = "job_42") =
    JSONObject().put("type", "command").put("action", action).put("id", id).put("arg", arg)
  private fun parse(json: JSONObject) = PhoneRequest.parse(json, 3, 100)

  @Test fun diagnosticsRequireAnEmptyTypedJobAndExposeOnlyCapabilities() {
    val check = parse(msg("", "phone.check").put("allow_quick", true))!!
    assertFalse(check.quick)
    assertTrue("phone.check" in PhoneRequest.features)
    assertFalse("phone.check" in PhoneRequest.titles)
    assertNull(parse(msg("", "phone.check", "bad")))
    for (text in listOf(" ", "\n", "READ_CONTACTS", "*")) assertNull(parse(msg(text, "phone.check")))
    assertNull(parse(msg("", "phone.app")))
    val diagnostics = PhoneActions.diagnostics(false, true, false, calendar = true, maps = false,
      browser = true, ui = false, voice = true)
    assertEquals(setOf("folder", "notifications", "calls", "handoff", "calendar", "maps", "browser", "ui", "voice"),
      diagnostics.keySet())
    assertTrue(diagnostics.keySet().all { diagnostics.get(it) is Boolean })
    assertFalse(diagnostics.getBoolean("folder"))
    assertTrue(diagnostics.getBoolean("notifications"))
    assertFalse(diagnostics.getBoolean("calls"))
    assertTrue(diagnostics.getBoolean("handoff"))
    assertTrue(diagnostics.getBoolean("calendar"))
    assertFalse(diagnostics.getBoolean("maps"))
    assertTrue(diagnostics.getBoolean("browser"))
    assertFalse(diagnostics.getBoolean("ui"))
    assertTrue(diagnostics.getBoolean("voice"))
  }

  @Test fun onlyTypedAndSupportedJobCommands() {
    assertNotNull(parse(msg("Максим")))
    assertNull(parse(msg("Оля", id = "other")))
    assertNull(parse(msg(42)))
    assertNull(parse(msg("Оля").put("type", "reply")))
    assertNull(parse(msg("Оля", "phone.call")))
    assertNull(parse(msg("Оля\nМаксим")))
    assertNull(parse(msg("Иван\u202e")))
    assertNull(parse(msg("", "phone.navigate")))
    assertNull(parse(msg("Я".repeat(201), "phone.navigate")))
    assertNotNull(parse(msg("ул. Ленина, 4", "phone.navigate")))
  }

  @Test fun onlySimpleNumbersWithoutControlCodes() {
    assertEquals("+79990000000", PhoneRequest.number("+7 (999) 000-00-00"))
    listOf("tel:5551234", "*100#", "12", "555,123", "555;123", "123+4", "+".repeat(5)).forEach {
      assertNull(PhoneRequest.number(it))
      assertNull(parse(msg(it)))
    }
  }

  @Test fun timeMustBeValid() {
    listOf("00:00", "23:59").forEach { assertNotNull(parse(msg(it, "phone.alarm"))) }
    listOf("25:10", "20:60", "24:00", "1234", "9:5").forEach { assertNull(parse(msg(it, "phone.alarm"))) }
  }

  @Test fun settingsAndPlaybackAreAllowlisted() {
    listOf("wifi", "bluetooth", "notifications", "sound", "battery", "storage", "apps", "display", "location").forEach {
      assertNotNull(parse(msg(it, "phone.settings")))
      assertNull(parse(msg(it, "phone.media")))
    }
    listOf("pause", "play", "previous", "next").forEach {
      assertNotNull(parse(msg(it, "phone.media")))
    }
    assertNull(parse(msg("android.settings.SECURITY_SETTINGS", "phone.settings")))
    assertNull(parse(msg("CALL", "phone.media")))
  }

  @Test fun validateTimerCalendarVolumeAndSearch() {
    listOf("1", "86400").forEach { assertNotNull(parse(msg(it, "phone.timer"))) }
    listOf("0", "-1", "86401", "30с", "9223372036854775807").forEach {
      assertNull(parse(msg(it, "phone.timer")))
    }
    listOf("0", "1", "100").forEach { assertNotNull(parse(msg(it, "phone.volume"))) }
    listOf("-1", "101", "100%", "1.5").forEach { assertNull(parse(msg(it, "phone.volume"))) }
    assertNotNull(parse(msg("2024-02-29", "phone.calendar")))
    assertNull(parse(msg("2023-02-29", "phone.calendar")))
    assertNotNull(parse(msg("*", "phone.file")))
    assertNotNull(parse(msg("Яндекс Музыка", "phone.app")))
    assertNull(parse(msg("*", "phone.app")))
    assertNull(parse(msg("Я".repeat(81), "phone.app")))
    assertNull(parse(msg("Я".repeat(181), "phone.file")))
  }

  @Test fun localLabelsRequireEveryPartOfQuery() {
    assertTrue(PhoneRequest.matchesApp("телеграм", "Telegram"))
    assertTrue(PhoneRequest.matchesApp("ютуб", "YouTube"))
    assertFalse(PhoneRequest.matchesApp("Сбербанк", "Telegram"))
    assertTrue(PhoneRequest.matchesLabel("июн отчет", "Отчёт_июнь-2026.pdf"))
    assertTrue(PhoneRequest.matchesLabel("телег", "Телеграм"))
    assertFalse(PhoneRequest.matchesLabel("отчет июль", "Отчёт_июнь-2026.pdf"))
    assertFalse(PhoneRequest.matchesLabel("...", "Фото"))
  }

  @Test fun smsHasOneRecipientAndBoundedText() {
    assertNotNull(parse(msg("+7 (999) 000-00-00\nДо завтра!", "phone.message")))
    listOf("Оля\nПривет", "123", "*123#\nТест", "123\n   ", "123;456\nтекст", "123\nA\nB",
      "123\n" + "я".repeat(501)).forEach { assertNull(parse(msg(it, "phone.message"))) }
  }

  @Test fun onlyCalendarDatesAccepted() {
    assertNotNull(parse(msg("2024-02-29", "phone.photo")))
    listOf("2025-02-29", "2024-02-31", "2024-00-10", "2024-03-1", "вчера").forEach {
      assertNull(parse(msg(it, "phone.photo")))
    }
  }

  @Test fun suggestsAllRelevantContacts() {
    val matches = PhoneRequest.contactFilter("Максиму")
    assertTrue(matches("Иванов Максим"))
    assertTrue(matches("МАКСИМ Петров"))
    assertFalse(matches("Максимилиан"))
    assertTrue(PhoneRequest.contactFilter("маме")("Мама"))
    assertTrue(PhoneRequest.contactFilter("маме 2")("Мама 2"))
    assertFalse(PhoneRequest.contactFilter("маме 2")("Мама 1"))
    assertTrue(PhoneRequest.contactFilter("Леше")("Лёша"))
    assertFalse(PhoneRequest.contactFilter("Иван Петров")("Иван Сидоров"))
  }

  @Test fun spokenContactFormsMatchLocally() {
    val names = mapOf("маме" to "Мама", "папе" to "Папа", "Саше" to "Саша",
      "Лёше" to "Леша", "Андрею" to "Андрей", "Игорю" to "Игорь",
      "Ане" to "Аня", "Анастасии" to "Анастасия", "Артёму" to "Артем")
    for ((arg, expected) in names) {
      val request = parse(msg(arg))!!
      val matches = PhoneRequest.contactFilter(request.arg)
      assertTrue(arg, matches(expected))
      assertFalse(arg, matches("Посторонний контакт"))
    }
  }

  @Test fun requestCannotSurviveTimeoutDisconnectOrSecondTap() {
    val inbox = PhoneInbox()
    val request = parse(msg("Максим"))!!
    assertTrue(inbox.offer(request))
    assertTrue(request.current(3, 101))
    assertFalse(request.current(4, 101))
    assertFalse(request.current(3, 99))
    assertFalse(request.current(3, 120100))
    assertFalse(inbox.offer(request))
    assertEquals(request, inbox.take(request.id))
    assertNull(inbox.take(request.id))
    assertFalse(inbox.offer(request))
    assertTrue(inbox.offer(request.copy(id = "job_b")))
    inbox.clear()
    assertNull(inbox.take("job_b"))
  }

  @Test fun pendingRequestsBounded() {
    val inbox = PhoneInbox()
    val request = parse(msg("Никита"))!!
    repeat(8) { assertTrue(inbox.offer(request.copy(id = "job_q$it"))) }
    assertFalse(inbox.offer(request))
    assertTrue(inbox.offer(request.copy(created = request.created + PhoneRequest.TTL_MS)))
    assertNull(inbox.take("job_q1"))
  }
}
