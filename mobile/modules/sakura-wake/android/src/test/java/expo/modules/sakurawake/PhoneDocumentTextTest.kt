package expo.modules.sakurawake

import expo.modules.sakurawake.PhoneDocumentText.Match
import java.io.ByteArrayOutputStream
import java.nio.charset.Charset
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream
import org.junit.Assert.*
import org.junit.Test

class PhoneDocumentTextTest {
  private val docx = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

  private fun zip(vararg entries: Pair<String, String>): ByteArray {
    val output = ByteArrayOutputStream()
    ZipOutputStream(output).use { writer ->
      for ((entry, text) in entries) {
        writer.putNextEntry(ZipEntry(entry))
        writer.write(text.toByteArray())
        writer.closeEntry()
      }
    }
    return output.toByteArray()
  }

  @Test fun plainTextSupport() {
    for (encoding in listOf(Charsets.UTF_8, Charsets.UTF_16, Charset.forName("windows-1251"))) {
      val bytes = "Отчёт за июнь".toByteArray(encoding)
      assertEquals(Match.CONTENT, PhoneDocumentText.scan(bytes.inputStream(), "text/plain", "июн отчет"))
      assertEquals(Match.NONE, PhoneDocumentText.scan(bytes.inputStream(), "text/plain", "отчёт июль"))
    }
  }

  @Test fun onlyDocumentTextIsMatched() {
    val bytes = zip("word/document.xml" to "<w:t format='зима'>Отчёт</w:t><w:t>Лето</w:t>",
      "word/hidden.xml" to "зима")
    assertEquals(Match.CONTENT, PhoneDocumentText.scan(bytes.inputStream(), docx, "отчет лето"))
    assertEquals(Match.NONE, PhoneDocumentText.scan(bytes.inputStream(), docx, "зима"))
    assertEquals(Match.UNCHECKED, PhoneDocumentText.scan(bytes.inputStream(), "application/pdf", "лето"))
  }

  @Test fun oversizedOrTruncatedFilesDoNotCountAsMisses() {
    val bytes = zip("word/document.xml" to "abc", "media/bin" to "x".repeat(PhoneDocumentText.MAX_BYTES))
    assertEquals(Match.UNCHECKED, PhoneDocumentText.scan(bytes.inputStream(), docx, "abc"))
    assertEquals(Match.UNCHECKED, PhoneDocumentText.scan("invalid".byteInputStream(), docx, "abc"))
    assertEquals(Match.UNCHECKED,
      PhoneDocumentText.scan(ByteArray(512 * 1024 + 1).inputStream(), "text/csv", "abc"))
  }
}
