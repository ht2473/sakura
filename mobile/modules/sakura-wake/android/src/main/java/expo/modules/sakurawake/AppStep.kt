package expo.modules.sakurawake

/** Commands select fixed operations, never arbitrary view IDs, labels, packages or coordinates. */
internal class AppStep private constructor(val app: App, val action: Action, val query: String, val tab: Tab?) {
  enum class App(val pkg: String, val title: String, val search: Set<String>, val lists: Set<String>, val bar: String) {
    YOUTUBE("com.google.android.youtube", "YouTube", setOf("search_edit_text"),
      setOf("results", "search_results"), "pivot_bar"),
    WIKI("org.wikipedia", "Википедия", setOf("search_src_text"),
      setOf("search_results_list", "search_results", "feed_view", "feed_list"), "main_nav_bar")
  }

  enum class Action { SEARCH, DOWN, UP, TAB }
  enum class Tab(val app: App, val id: String, val labels: List<String>) {
    HOME(App.YOUTUBE, "pivot_home", listOf("Главная", "Home")),
    SHORTS(App.YOUTUBE, "pivot_shorts", listOf("Shorts", "Шортс")),
    EXPLORE(App.WIKI, "nav_tab_explore", listOf("Лента", "Explore", "Главная", "Обзор")),
    FIND(App.WIKI, "nav_tab_search", listOf("Поиск", "Search"))
  }

  val description: String get() = when (action) {
    Action.SEARCH -> "Открыть поиск и заполнить пустую строку текстом «$query». Приложение может искать в интернете уже при вводе."
    Action.DOWN -> "Прокрутить видимый список вниз на один шаг."
    Action.UP -> "Прокрутить видимый список вверх на один шаг."
    Action.TAB -> "Открыть вкладку «" + checkNotNull(tab).labels.first() + "»."
  }

  fun acceptsSearchField(focused: Boolean, editable: Boolean, showingHint: Boolean, start: Int, end: Int,
                         normalText: Boolean) = action == Action.SEARCH && focused && editable &&
    showingHint && start == 0 && end == 0 && normalText

  // An indexed YouTube toolbar icon can change purpose. Its exact search label is also mandatory.
  val searchButtons: Set<String> get() = when (app) {
    App.YOUTUBE -> setOf("search_button", "menu_search", "menu_item_0", "menu_item_1", "menu_item_2", "menu_item_3")
    App.WIKI -> setOf("search_container", "search_button", "menu_search", "nav_tab_search")
  }

  fun acceptsSearchButton(id: String?, label: CharSequence?): Boolean {
    if (action != Action.SEARCH || label == null || label.length !in 1..36 ||
        searchButtons.none { id == app.pkg + ":id/" + it }) return false
    val labels = when (app) {
      App.YOUTUBE -> listOf("Search", "Поиск", "Найти", "Search YouTube", "Поиск на YouTube")
      App.WIKI -> listOf("Search", "Поиск", "Search Wikipedia", "Поиск по Википедии", "Искать в Википедии")
    }
    return labels.any { it.contentEquals(label) }
  }

  fun acceptsSearchTab(barId: String?, label: CharSequence?) =
    action == Action.SEARCH && app == App.WIKI && barId == app.pkg + ":id/" + app.bar &&
      label != null && Tab.FIND.labels.any { it.contentEquals(label) }

  companion object {
    const val TTL = 30_000L
    private val phrase = Regex("[\\p{L}0-9 ,?!'’()-]{1,100}")
    private val secret = Regex("парол|секрет|одноразов|подтверждени|password|passcode|secret|token|otp|\\b(pin|код|пин)\\b",
      RegexOption.IGNORE_CASE)

    fun parse(raw: String): AppStep? {
      if (raw.length !in 1..160) return null
      val fields = raw.split('\n')
      if (fields.size !in 2..3 || fields.any { it.isBlank() || it != it.trim() }) return null
      val app = when (fields[0].lowercase()) {
        "youtube", "ютуб", "ютубе", "ютюб", "ютюбе" -> App.YOUTUBE
        "википедия", "википедии", "wikipedia" -> App.WIKI
        else -> return null
      }
      val action = when (fields[1]) {
        "search" -> Action.SEARCH
        "tab" -> Action.TAB
        "down" -> Action.DOWN
        "up" -> Action.UP
        else -> return null
      }
      val value = fields.getOrNull(2).orEmpty()
      if (action == Action.SEARCH) {
        if (!phrase.matches(value) || value.none(Char::isLetter) || value.count(Char::isDigit) >= 4 ||
            secret.containsMatchIn(value)) return null
        return AppStep(app, action, value, null)
      }
      if (action == Action.TAB) {
        val tab = Tab.values().singleOrNull { it.app == app && it.labels.any { n -> n.equals(value, true) } }
          ?: return null
        return AppStep(app, action, "", tab)
      }
      return if (fields.size == 2) AppStep(app, action, "", null) else null
    }
  }
}

/** After the one approved search icon press, only an empty search editor can be filled.
 * A transition to a new window must be corroborated by the same app's Android event. */
internal class SearchTransition(private val pkg: String, private val initial: Int, private val started: Long) {
  enum class Decision { WAIT, READY, STOP }

  private var current = initial
  private var ended = false

  fun matches(window: Int) = !ended && current == window

  fun observe(name: String, window: Int, at: Long) {
    if (ended || name != pkg || at < started || window == current) return
    if (window < 0 || current != initial) ended = true else current = window
  }

  fun inspect(now: Long, samePackage: Boolean, window: Int, active: Boolean, ready: Boolean): Decision {
    if (ended || !active || now - started !in 0L until 2400 || !samePackage || window < 0) {
      ended = true
      return Decision.STOP
    }
    if (current != window || !ready) return Decision.WAIT
    ended = true
    return Decision.READY
  }
}

/** A button press spends the local consent even if the screen is wrong or no widget is found. */
internal class StepWindow(private val pkg: String, private val started: Long) {
  private var window: Int? = null
  var spent = false
    private set

  fun observe(name: String?, id: Int, at: Long) {
    if (!spent && name == pkg && id >= 0 && at >= started) window = id
  }

  fun valid(now: Long) = now - started in 0L until AppStep.TTL

  fun take(now: Long, active: Boolean): Int? {
    if (spent) return null
    spent = true
    return window.takeIf { active && valid(now) }
  }
}
