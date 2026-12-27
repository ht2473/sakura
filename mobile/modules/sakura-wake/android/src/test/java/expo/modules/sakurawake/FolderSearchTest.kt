package expo.modules.sakurawake

import expo.modules.sakurawake.FolderSearch.Entry
import expo.modules.sakurawake.PhoneDocumentText.Match
import org.junit.Assert.*
import org.junit.Test

class FolderSearchTest {
  private val root = "primary:Documents/Работа"
  private val now = PhoneRequest.dayFormat().parse("2026-06-11")!!.time + 3600000
  private val day = 86400000L
  private fun file(name: String, dir: String = root) =
    Entry("$dir/$name", name, "text/plain", 10, now)
  private fun folder(name: String, dir: String = root) = file(name, dir).copy(folder = true)

  private fun find(q: String, entries: List<Entry>) = FolderSearch.search(root, q, false,
    { true }, { _, _ -> entries }, { _, _ -> error("metadata only") }, now)

  @Test fun onlyLocalSubdirectories() {
    listOf("primary:", "primary:Download", "primary:Android/data", "primary:Android/obb",
      "primary:/Documents", "primary:Docs/../Other", "primary:Docs/.ssh", "primary:Docs\\Other",
      "primary:Docs/xx\u202eyy", "cloud:Docs", "content://example.org").forEach {
      assertFalse(it, FolderSearch.validRoot(it))
    }
    assertTrue(FolderSearch.validRoot(root))
    assertTrue(FolderSearch.validRoot("1234-ABCD:Download/Работа"))
  }

  @Test fun traversalStaysInSelectedTreeAndIgnoresHiddenEntries() {
    val sub = folder("Отдел")
    val seen = mutableListOf<String>()
    val result = FolderSearch.search(root, "*", true, { true }, { dir, _ ->
      seen.add(dir)
      when (dir) {
        root -> listOf(sub, sub, folder(".hidden"), folder(".."), file("../вне.txt"),
          file("подмена.txt", "primary:Other"), file("скрыт\u202e.txt"), file(".ключи"),
          file("app.apk").copy(mime = "application/vnd.android.package-archive"))
        sub.id -> listOf(sub, file("файл.txt", dir))
        else -> error("unexpected directory")
      }
    }, { _, _ -> error("browse must not read text") })
    assertEquals(listOf(root, sub.id), seen)
    assertEquals("файл.txt", result.hits.single().entry.name)
    assertFalse(result.limited)
  }

  @Test fun dateTypeAndWordsAreCombinedInLocalTime() {
    val pdf = file("Отчёт весна.PDF").copy(mime = "application/pdf", modified = now - day)
    val today = file("Отчет.txt")
    val entries = listOf(today, pdf, file("Архив.pdf").copy(modified = now - 7 * day),
      file("архив.txt").copy(modified = null))
    assertEquals(pdf, find("pdf отчет вчера", entries).hits.single().entry)
    assertEquals(today, find("сегодня", entries).hits.single().entry)
    assertEquals(listOf(today, pdf), find("за неделю", entries).hits.map { it.entry })
    assertTrue(find("PDF сегодня", entries).hits.isEmpty())
    assertEquals(today, find("*", entries).hits.first().entry)
  }

  @Test fun acceptsSpokenTopicsFormatsAndRefinedMonth() {
    val table = file("ремонт.xlsx").copy(mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    val pdf = file("ремонт.pdf").copy(mime = "application/pdf", modified = now - 20 * day)
    val slides = file("ремонт.pptx").copy(mime = "application/vnd.openxmlformats-officedocument.presentationml.presentation")
    val entries = listOf(table, pdf, slides)
    assertEquals(table, find("таблица на тему ремонт", entries).hits.single().entry)
    assertEquals(table, find("таблица про ремонт в формате XLSX", entries).hits.single().entry)
    assertEquals(table, find("за неделю эксель про ремонт", entries).hits.single().entry)
    assertEquals(pdf, find("документ по теме ремонт в формате ПДФ за май", entries).hits.single().entry)
    assertEquals(slides, find("презентацию про ремонт", entries).hits.single().entry)
    assertTrue(find("ремонт PDF за июнь", entries).hits.isEmpty())
  }

  @Test fun nameHitsPrecedeContentAndOnlyEligibleFilesAreOpened() {
    val opened = mutableListOf<String>()
    val files = listOf(file("Отчёт.txt").copy(modified = now - day), file("другой.txt"),
      file("unknown.txt").copy(bytes = null), file("huge.txt").copy(bytes = 524289),
      file("old.pdf").copy(mime = "application/pdf"))
    val result = FolderSearch.search(root, "отчет", true, { true }, { _, _ -> files }, { entry, query ->
      opened.add(entry.name)
      PhoneDocumentText.scan("отчёт".byteInputStream(), entry.mime, query)
    })
    assertEquals(listOf("другой.txt"), opened)
    assertEquals(listOf(Match.NAME, Match.CONTENT), result.hits.map { it.match })
    assertEquals(3, result.unchecked)
  }

  @Test fun traversalHasBoundsOnDepthBreadthRowsAndResults() {
    var count = 0
    var result = FolderSearch.search(root, "*", false, { true }, { dir, _ ->
      count++
      listOf(folder("sub", dir))
    }, { _, _ -> error("unexpected scan") })
    assertTrue(result.limited)
    assertEquals(FolderSearch.MAX_DEPTH + 1, count)
    count = 0
    result = FolderSearch.search(root, "*", false, { true }, { dir, _ ->
      count++
      if (dir == root) (1..100).map { folder("sub$it") } else emptyList()
    }, { _, _ -> error("unexpected scan") })
    assertTrue(result.limited)
    assertEquals(FolderSearch.MAX_FOLDERS, count)
    val many = (1..FolderSearch.MAX_ROWS).map { file("файл$it.txt") }
    assertTrue(find("вне", many + file("вне.txt")).hits.isEmpty())
    assertEquals(FolderSearch.MAX_RESULTS, find("*", many).hits.size)
    assertTrue(find("*", many).limited)
  }

  @Test fun textReadsHaveIndependentCountAndByteBudgets() {
    for (size in listOf(10L, PhoneDocumentText.TEXT_BYTES.toLong())) {
      var reads = 0
      val files = (1..40).map { file("$it.txt").copy(bytes = size) }
      val result = FolderSearch.search(root, "слово", true, { true }, { _, _ -> files },
        { _, _ -> reads++; Match.NONE })
      assertEquals(minOf(20, (FolderSearch.MAX_TOTAL / size).toInt()), reads)
      assertTrue(result.limited || result.unchecked > 0)
    }
  }

  @Test fun termsCanBeSplitAcrossNameAndContent() {
    val selected = file("Отчёт.txt")
    val result = FolderSearch.search(root, "отчет Иванов TXT сегодня", true, { true },
      { _, _ -> listOf(selected) }, { entry, query ->
        assertEquals("иванов", query)
        PhoneDocumentText.scan("Иванова А.".byteInputStream(), entry.mime, query)
      }, now)
    assertEquals(Match.CONTENT, result.hits.single().match)
  }

  @Test fun deliveryRequiresFreshMetadataAndAFileInsideTheSameTree() {
    val original = file("Отчёт.txt")
    assertTrue(FolderSearch.unchanged(root, original, original))
    for (changed in listOf(null, original.copy(id = "primary:Other/Отчёт.txt"),
        original.copy(name = "другой.txt"), original.copy(folder = true), original.copy(bytes = 11),
        original.copy(modified = null), original.copy(mime = "application/pdf"))) {
      assertFalse(FolderSearch.unchanged(root, original, changed))
    }
    val outside = file("Отчёт.txt", root + "/../Other")
    assertFalse(FolderSearch.unchanged(root, outside, outside))
    assertFalse(FolderSearch.unchanged(root + "2", original, original))
  }

  @Test fun revokedPermissionAndCancellationDoNotContinue() {
    var active = true
    val entries = listOf(file("one.txt"), file("two.txt"))
    var reads = 0
    val result = FolderSearch.search(root, "запрос", true, { active }, { _, _ -> entries },
      { _, _ -> active = false; reads++; Match.NONE })
    assertEquals(1, reads)
    assertTrue(result.limited)
    assertThrows(SecurityException::class.java) {
      FolderSearch.search(root, "*", false, { true }, { _, _ -> throw SecurityException() },
        { _, _ -> error("unexpected scan") })
    }
    val stream = "secret".byteInputStream()
    assertEquals(Match.UNCHECKED, PhoneDocumentText.scan(stream, "text/plain", "secret") { false })
    assertEquals(6, stream.available())
    assertEquals(Match.UNCHECKED, PhoneDocumentText.scan(stream, "text/plain", "secret", 3))
  }
}
