package expo.modules.sakurawake

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class AttachmentAppTest {
  private fun request(arg: String, id: String = "job_file") = PhoneRequest.parse(
    JSONObject().put("type", "command").put("action", "phone.sendfile").put("id", id)
      .put("arg", arg).put("allow_quick", true), 4, 1000)

  @Test fun targetSeparatedFromSearchAndQuickExecutionNeverAllowed() {
    assertTrue("phone.sendfile" in PhoneRequest.features)
    val req = request("Telegram\nотчёт 2025")!!
    assertEquals("отчёт 2025", req.arg)
    assertTrue(req.isFile)
    assertFalse(req.quick)
    assertEquals(AttachmentApp.TELEGRAM, req.attachment)
    assertTrue(req.current(4, 1001))
    assertFalse(req.current(3, 1001))
    assertFalse(req.current(4, 1000 + PhoneRequest.TTL_MS))
    assertNull(request("Telegram\nотчёт", "file"))
    assertNull(request("Telegram\nотчёт", "job_"))
    val inbox = PhoneInbox()
    assertTrue(inbox.offer(req))
    assertEquals(req, inbox.take(req.id))
    assertFalse(inbox.offer(request("Gmail\nсмета")!!))
  }

  @Test fun onlyExplicitDestinationsAndOnlyOneQuery() {
    assertEquals(AttachmentApp.CHOOSER, request("*\nотчёт")!!.attachment)
    assertTrue(AttachmentApp.CHOOSER.packages.isEmpty())
    for (app in listOf("Telegram", "WhatsApp", "Gmail", "Outlook")) {
      val req = request(app + "\n" + "я".repeat(180))!!
      assertEquals(app, req.attachment!!.app)
      assertTrue(req.attachment.packages.isNotEmpty())
    }
    for (name in listOf("", "Tele", "org.telegram.messenger", "intent:", "Telegram X", "Telegram ", "Gmail\nuser"))
      assertNull(request(name + "\nотчёт"))
    for (query in listOf("", " ", "*", "password", "пароль 1", "документ|имя", "file://secret", "a\\b", "а@б",
        "смета\nчужая", "смета\u202e", "смета\u2028итог", "x".repeat(181))) assertNull(request("Telegram\n" + query))
  }

  @Test fun safeDocumentNamesAndMatchingMimeRequired() {
    assertTrue(AttachmentApp.validDocument("Отчёт 2025.PDF", "application/pdf"))
    for ((mime, extensions) in AttachmentApp.formats)
      for (ext in extensions) assertTrue(AttachmentApp.validDocument("Отчёт." + ext, mime))
    assertFalse(AttachmentApp.validDocument("notes.txt", "application/pdf"))
    assertFalse(AttachmentApp.validDocument("смета.pdf", "*/*"))
    for (file in listOf("file", ".pdf", ".tmp.pdf", "dir/a.pdf", "..\\a.pdf", "x\u202e.pdf", "x\n.pdf", " a.pdf",
        "отчёт.pdf.apk", "a.pdf ", "x".repeat(216) + ".pdf"))
      assertFalse(AttachmentApp.validDocument(file, "application/pdf"))
  }
}
