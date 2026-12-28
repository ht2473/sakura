package expo.modules.sakurawake

import java.net.URI
import java.net.URLDecoder
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class PhoneLinkTest {
  private fun parse(arg: String, action: String = "phone.route") = PhoneRequest.parse(
    JSONObject().put("action", action).put("arg", arg).put("type", "command")
      .put("id", "job_route").put("allow_quick", true), 1, 200
  )
  private fun request(app: String, query: String = "лето") =
    PhoneHandoff.from(parse("$app\n$query", "phone.search")!!)

  private fun params(link: PhoneLink) = URI(checkNotNull(link.url)).rawQuery.split('&').associate { item ->
    item.substringBefore('=') to URLDecoder.decode(item.substringAfter('='), "UTF-8")
  }

  @Test fun queriesStayWithinTheSelectedProviderAndCannotAddActions() {
    val term = "Москва #1 + 20% &dir_action=navigate?x=/abc"
    for ((app, host, param) in listOf(
        Triple("YouTube", "www.youtube.com", "search_query"),
        Triple("Яндекс Карты", "maps.yandex.ru", "text"),
        Triple("Google Maps", "www.google.com", "query"),
        Triple("Google Play", "play.google.com", "q"),
        Triple("Chrome", "www.google.com", "q"),
        Triple("Edge", "www.google.com", "q"),
        Triple("Firefox", "www.google.com", "q"),
        Triple("Яндекс Браузер", "yandex.ru", "text"))) {
      val task = request(app, term)
      assertEquals(listOf(PhoneHandoff.Mode.RESULTS), task.modes())
      val first = task.links!!.first()
      assertEquals(host, URI(first.url!!).host)
      assertNull(URI(first.url).fragment)
      assertEquals(term, params(first)[param])
      assertFalse("dir_action" in params(first))
      assertFalse(first.accepts("fake.package", "Launcher"))
    }
    assertEquals("apps", params(request("Google Play").links!!.first())["c"])
    assertNull(request("YouTube Plus").links)
    assertNull(request("*").links)
    assertNull(parse("YouTube\nмой пароль", "phone.search"))
    assertNull(PhoneHandoff.from(parse("Wikipedia\nслово", "phone.share")!!).links)
  }

  @Test fun wikipediaIsReadOnlyAndOnlyTargetsTheKnownSearchActivity() {
    val wiki = request("Википедии", "история").links!!
    val app = wiki.first()
    assertNull(app.url)
    assertTrue(app.accepts("org.wikipedia", "org.wikipedia.search.SearchActivity"))
    assertFalse(app.accepts("org.wikipedia", "org.wikipedia.other.Activity"))
    assertFalse(app.accepts("org.other", "org.wikipedia.search.SearchActivity"))
    for (other in wiki.drop(1)) {
      assertTrue(other.browserFallback && other.isBrowser)
      assertEquals("ru.wikipedia.org", URI(other.url!!).host)
      assertEquals("история", params(other)["search"])
    }
  }

  @Test fun browserFallbackRequiresManualSelectionAndNamedBrowsersStayPinned() {
    val options = request("Браузер").links!!
    assertEquals(4, options.map { it.pkg }.distinct().size)
    assertTrue(options.all { it.isBrowser && !it.browserFallback })
    assertEquals("com.android.chrome", request("хроме").links!!.single().pkg)
    assertEquals("com.microsoft.emmx", request("edge").links!!.single().pkg)
    assertEquals("org.mozilla.firefox", request("Mozilla Firefox").links!!.single().pkg)
    assertEquals("com.yandex.browser", request("Яндекс Браузер").links!!.single().pkg)
    val youtube = request("ютубе").links!!
    assertEquals("com.google.android.youtube", youtube.single { !it.browserFallback }.pkg)
    assertTrue(youtube.filter { it.browserFallback }.all { it.isBrowser && it.url == youtube.first().url })
  }

  @Test fun routePreviewNeverEnablesNavigationOrRequestsDeviceLocation() {
    val end = "Невский 1/2 &dir_action=navigate#test"
    for (mode in listOf("walking", "driving", "bicycling", "transit")) {
      val req = parse("$mode\n*\n$end")!!
      assertFalse(req.quick)
      val task = PhoneHandoff.from(req)
      assertTrue(task.text.contains("местоположению"))
      assertTrue(task.text.contains(end))
      for (link in task.links!!) {
        val uri = URI(link.url!!)
        assertEquals("https", uri.scheme)
        assertEquals("www.google.com", uri.host)
        assertEquals("/maps/dir/", uri.path)
        assertEquals(mapOf("api" to "1", "destination" to end, "travelmode" to mode), params(link))
      }
    }
  }

  @Test fun coordinateRoutesCanUseYandexOnlyWithSupportedModes() {
    val points = "55.7, 37.6\n59.9,30.2"
    for ((mode, kind) in mapOf("walking" to "pd", "driving" to "auto", "transit" to "mt")) {
      val links = PhoneHandoff.from(parse("$mode\n$points")!!).links!!
      val yandex = links.single { it.pkg == "ru.yandex.yandexmaps" }
      assertEquals("yandexmaps://maps.yandex.ru/?rtext=55.7,37.6~59.9,30.2&rtt=$kind", yandex.url)
      assertEquals("55.7, 37.6", params(links.first())["origin"])
    }
    for (value in listOf("bicycling\n$points", "walking\n91,12\n50,0", "driving\nМосква\nКазань")) {
      assertFalse(PhoneHandoff.from(parse(value)!!).links!!.any { it.pkg == "ru.yandex.yandexmaps" })
    }
  }

  @Test fun rejectInvalidOrSensitiveRoutes() {
    for (arg in listOf("Я\nx\ny", "navigate\n*\nкафе", "walking\n*\n*", "walking\n*\nвокзал\nbody",
        "walking\nадрес\nhttps://example.org", "walking\nname@test.org\nулица", "walking\n*\nкод 1234",
        "walking\n*\ncity\u202e", "walking\n \nABC", "walking\n*\n\tABC", "walking\n*\n" + "a".repeat(161),
        "walking\n" + "街".repeat(160) + "\n" + "街".repeat(160))) {
      assertNull(arg, parse(arg))
    }
    assertNotNull(parse("bicycling\n" + "я".repeat(160) + "\n" + "я".repeat(160)))
  }
}
