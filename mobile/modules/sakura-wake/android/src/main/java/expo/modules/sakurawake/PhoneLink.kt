package expo.modules.sakurawake

import java.net.URLEncoder

/** Only local templates define a provider, destination package, host and action. User text is data. */
internal class PhoneLink private constructor(
  val pkg: String,
  val provider: String,
  val url: String?,
  val browserFallback: Boolean = false
) {
  val isBrowser get() = pkg in browsers
  val title get() = if (isBrowser) "$provider в браузере" else provider

  fun accepts(packageName: String, activity: String): Boolean =
    packageName == pkg && (pkg != WIKI || activity == "org.wikipedia.search.SearchActivity")

  companion object {
    private const val YOUTUBE = "com.google.android.youtube"
    private const val WIKI = "org.wikipedia"
    private const val PLAY = "com.android.vending"
    private const val MAPS = "com.google.android.apps.maps"
    private const val YMAPS = "ru.yandex.yandexmaps"
    private const val CHROME = "com.android.chrome"
    private const val FIREFOX = "org.mozilla.firefox"
    private const val EDGE = "com.microsoft.emmx"
    private const val YBROWSER = "com.yandex.browser"
    private val browsers = listOf(CHROME, FIREFOX, EDGE, YBROWSER)
    private const val YANDEX_MAPS = "yandexmaps://maps.yandex.ru/?"

    private fun encode(value: String) = URLEncoder.encode(value, "UTF-8").replace("+", "%20")

    private fun web(pkg: String, query: String) = if (pkg == YBROWSER)
      PhoneLink(pkg, "Поиск Яндекса", "https://yandex.ru/search/?text=" + query)
    else PhoneLink(pkg, "Поиск Google", "https://www.google.com/search?q=" + query)

    /** Explicitly named browsers never fall back to a different browser. Other apps can offer
     * a clearly identified web version of the same provider after a separate local selection. */
    fun forSearch(app: String, text: String): List<PhoneLink>? {
      val query = encode(text)
      fun results(pkg: String, provider: String, mobile: String?, web: String = checkNotNull(mobile)) =
        listOf(PhoneLink(pkg, provider, mobile)) + browsers.map { PhoneLink(it, provider, web, true) }

      return when (app.lowercase().replace('ё', 'е')) {
        "youtube", "ютуб", "ютубе", "ютюб", "ютюбе" ->
          results(YOUTUBE, "Поиск YouTube", "https://www.youtube.com/results?search_query=" + query)
        "wikipedia", "википедия", "википедии" ->
          results(WIKI, "Поиск Википедии", null,
            "https://ru.wikipedia.org/w/index.php?title=Special%3ASearch&fulltext=1&search=" + query)
        "google play", "play market", "гугл плей", "плей маркет", "плей маркете" ->
          results(PLAY, "Приложения Google Play", "https://play.google.com/store/search?q=" + query + "&c=apps")
        "google maps", "гугл карты", "карты гугл", "гугл картах" ->
          results(MAPS, "Поиск в Google Картах", "https://www.google.com/maps/search/?api=1&query=" + query)
        "яндекс карты", "яндекс.карты", "яндекс картах", "yandex maps" ->
          results(YMAPS, "Поиск в Яндекс Картах", YANDEX_MAPS + "text=" + query, "https://yandex.ru/maps/?text=" + query)
        "chrome", "google chrome", "хром", "хроме" -> listOf(web(CHROME, query))
        "firefox", "mozilla firefox", "файрфокс", "файрфоксе" -> listOf(web(FIREFOX, query))
        "edge", "microsoft edge", "эдж", "эдже" -> listOf(web(EDGE, query))
        "яндекс браузер", "яндекс браузере", "яндекс.браузер", "yandex browser" -> listOf(web(YBROWSER, query))
        "браузер", "браузере", "browser" -> browsers.map { web(it, query) }
        else -> null
      }
    }

    private val coords = Regex("""(-?[0-9]{1,2}(?:\.[0-9]{1,9})?),\s*(-?[0-9]{1,3}(?:\.[0-9]{1,9})?)""")
    private fun coordinates(point: String): String? {
      val (lat, lon) = coords.matchEntire(point)?.destructured ?: return null
      if (lat.toDouble() !in -90.0..90.0 || lon.toDouble() !in -180.0..180.0) return null
      return "$lat,$lon"
    }

    fun route(mode: String, start: String, end: String): List<PhoneLink> {
      val origin = if (start == "*") "" else "&origin=" + encode(start)
      val url = "https://www.google.com/maps/dir/?api=1" + origin + "&destination=" + encode(end) +
        "&travelmode=" + encode(mode)
      if (url.length > 2048) return emptyList()
      val google = "Маршрут Google Карт"
      val result = mutableListOf(PhoneLink(MAPS, google, url))
      val from = coordinates(start)
      val to = coordinates(end)
      val type = when (mode) {
        "driving" -> "auto"
        "walking" -> "pd"
        "transit" -> "mt"
        else -> null
      }
      if (from != null && to != null && type != null) {
        result.add(PhoneLink(YMAPS, "Маршрут Яндекс Карт", YANDEX_MAPS + "rtext=$from~$to&rtt=$type"))
      }
      return result + browsers.map { PhoneLink(it, google, url) }
    }
  }
}

internal class PhoneRoute private constructor(val preview: String, val links: List<PhoneLink>) {
  companion object {
    private val modes = mapOf("walking" to "Пешком", "driving" to "На машине",
      "transit" to "На общественном транспорте", "bicycling" to "На велосипеде")

    private fun point(value: String) = value.length in 1..160 && value.trim() == value &&
      !value.contains("://") && !PhoneRequest.sensitive.containsMatchIn(value) &&
      value.any(Char::isLetterOrDigit) && value.none { it in "*|@" || it.isISOControl() || it.category == CharCategory.FORMAT ||
        it.category == CharCategory.LINE_SEPARATOR || it.category == CharCategory.PARAGRAPH_SEPARATOR }

    fun parse(raw: String): PhoneRoute? {
      if (raw.length !in 5..331) return null
      val parts = raw.split('\n')
      if (parts.size != 3) return null
      val (mode, start, end) = parts
      val label = modes[mode] ?: return null
      if ((start != "*" && !point(start)) || !point(end)) return null
      val links = PhoneLink.route(mode, start, end)
      if (links.isEmpty()) return null
      val origin = if (start == "*") "выберет приложение, возможно по местоположению" else start
      return PhoneRoute("$label\nОткуда — $origin\nКуда — $end", links)
    }
  }
}
