package expo.modules.sakurawake

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class CalendarDraftTest {
  private val zone = "America/New_York"
  private val sample = "2027-01-20\n15:30\n45\nВстреча"

  @Test fun onlyDraftMayBeOpenedAndRepeatedJobCannotBeConsumedAgain() {
    val cmd = JSONObject().put("action", "phone.event").put("arg", sample).put("type", "command")
      .put("id", "job_event").put("allow_quick", true)
    val req = PhoneRequest.parse(cmd, 3, 10)!!
    assertFalse(req.quick)
    assertTrue(req.event!!.current())
    assertEquals("Встреча", req.event.title)
    assertEquals(45 * 60_000L, req.event.end - req.event.start)
    assertEquals(listOf(PhoneHandoff.Mode.EVENT), PhoneHandoff.from(req).modes())
    val inbox = PhoneInbox()
    assertTrue(inbox.offer(req))
    assertSame(req, inbox.take(req.id))
    assertFalse(inbox.offer(req.copy(created = 20)))
    assertNull(inbox.take(req.id))
    assertNull(QuickPolicy.recent(QuickPolicy.recent("", req.id)!!, req.id))
  }

  @Test fun impossibleDatesUnknownZonesAndAmbiguousTimesFailClosed() {
    for (date in listOf("2027-02-29", "2024-02-30", "2027-13-02", "2027-04-31", "2027-01-00",
        "2027-1-2", "2100-01-02")) {
      assertNull(CalendarDraft.parse(sample.replace("2027-01-20", date), zone))
    }
    assertNotNull(CalendarDraft.parse(sample.replace("2027-01-20", "2028-02-29"), zone))
    assertNull(CalendarDraft.parse(sample, "Invalid/Zone"))
    assertNull(CalendarDraft.parse("2027-03-14\n02:30\n45\nВесна", zone))
    assertNull(CalendarDraft.parse("2027-11-07\n01:30\n45\nОсень", zone))
    assertNull(CalendarDraft.parse("2027-04-04\n01:45\n30\nВстреча", "Australia/Lord_Howe"))
  }

  @Test fun durationsRemainPhysicalMinutesAcrossClockChangesAndMidnight() {
    val item = CalendarDraft.parse("2027-03-14\n01:45\n45\nПереход", zone)!!
    assertEquals(45 * 60_000L, item.end - item.start)
    assertTrue(item.preview.contains("2027-03-14 01:45 -05:00"))
    assertTrue(item.preview.contains("2027-03-14 03:30 -04:00"))
    val day = CalendarDraft.parse("2027-12-31\n23:59\n1\nX", "UTC")!!
    assertTrue(day.preview.contains("2028-01-01 00:00 +00:00"))
    assertNotNull(CalendarDraft.parse("2027-01-01\n00:00\n1440\n" + "я".repeat(100), "UTC"))
  }

  @Test fun explicitTimeAndPlainBoundedTitleOnly() {
    for (clock in listOf("1:00", "24:00", "10:60", "00:00:00"))
      assertNull(CalendarDraft.parse(sample.replace("15:30", clock), zone))
    for (length in listOf("0", "005", "-1", "1441", "99999999999"))
      assertNull(CalendarDraft.parse(sample.replace("45", length), zone))
    for (title in listOf("", " ", "name\nother", "x\u202e", "a|b", "пароль 123", "x".repeat(101)))
      assertNull(CalendarDraft.parse(sample.replace("Встреча", title), zone))
  }
}
