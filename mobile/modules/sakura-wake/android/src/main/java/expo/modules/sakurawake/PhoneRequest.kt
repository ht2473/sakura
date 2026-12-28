package expo.modules.sakurawake

import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.Locale

/** Only explicit server and local opt-ins can bypass the notification for low-risk actions. */
internal data class PhoneRequest(
  val id: String, val action: String, val arg: String, val session: Int, val created: Long,
  val quick: Boolean = false, val event: CalendarDraft? = null, val attachment: AttachmentApp? = null
) {
  val isFile get() = action == "phone.file" || (action == "phone.sendfile" && attachment != null)

  fun current(session: Int, now: Long) =
    this.session == session && now - created in 0L until TTL_MS

  companion object {
    const val TTL_MS = 120_000L
    val titles = mapOf(
      "phone.dial" to "Выбрать номер для звонка",
      "phone.navigate" to "Показать адрес на карте",
      "phone.alarm" to "Настроить будильник",
      "phone.message" to "Открыть черновик SMS",
      "phone.photo" to "Сверить дату съёмки",
      "phone.app" to "Открыть приложение",
      "phone.search" to "Найти в приложении",
      "phone.share" to "Передать текст приложению",
      "phone.note" to "Подготовить заметку",
      "phone.ui" to "Подтвердить шаг в приложении",
      "phone.mail" to "Выбрать почтовое приложение",
      "phone.route" to "Посмотреть маршрут",
      "phone.event" to "Выбрать календарь",
      "phone.event_place" to "Проверить место и время встречи",
      "phone.file" to "Найти или выбрать документ",
      "phone.sendfile" to "Проверить документ и приложение",
      "phone.volume" to "Настроить громкость",
      "phone.media" to "Управление воспроизведением",
      "phone.settings" to "Открыть настройки телефона",
      "phone.timer" to "Настроить таймер",
      "phone.calendar" to "Открыть календарь"
    )
    val features = titles.keys + "phone.check"
    fun supported(action: String, sdk: Int) = when (action) {
      "phone.ui" -> sdk >= 33
      "phone.event", "phone.event_place" -> sdk >= 26
      else -> action in features
    }
    val settings = mapOf("wifi" to "Wi-Fi", "bluetooth" to "Bluetooth",
      "notifications" to "Уведомления", "sound" to "Звук", "battery" to "Батарея",
      "storage" to "Хранилище", "apps" to "Приложения", "display" to "Экран", "location" to "Местоположение")
    val media = mapOf("play" to "Воспроизвести", "pause" to "Пауза",
      "next" to "Следующий трек", "previous" to "Предыдущий трек")
    private val job = Regex("job_[A-Za-z0-9._:-]{1,120}")
    val sensitive = Regex("парол|секрет|одноразов|подтверждени|password|passcode|secret|token|otp|\\b(pin|код|пин)\\b",
      RegexOption.IGNORE_CASE)
    private val clock = Regex("(?:[01][0-9]|2[0-3]):[0-5][0-9]")
    private val name = Regex("[\\p{L}][\\p{L}0-9 .’'\\-]{0,79}")
    private val digits = Regex("\\+?[0-9]{3,15}")
    private val date = Regex("(?:19|20)[0-9]{2}-[0-9]{2}-[0-9]{2}")

    fun dayFormat() = SimpleDateFormat("yyyy-MM-dd", Locale.ROOT).apply { isLenient = false }

    fun number(text: String): String? =
      text.filterNot { it in " ()-\u00a0" }.takeIf(digits::matches)

    // Only numbers from a locally selected address book entry are eligible for a direct call.
    fun mobileNumber(text: String): String? {
      val value = number(text) ?: return null
      return if (Regex("(?:\\+7|8)9[0-9]{9}").matches(value)) "+7" + value.takeLast(10) else null
    }

    fun matchesLabel(query: String, label: String): Boolean {
      val parts = words(query)
      val actual = words(label)
      return parts.isNotEmpty() && parts.all { part -> actual.any { it.startsWith(part) } }
    }

    private fun appAlias(query: String): String? =
      when (words(query).joinToString(" ")) {
        "телеграм", "телеграмм", "телегу" -> "telegram"
        "ватсап", "вотсап" -> "whatsapp"
        "ютуб", "ютюб" -> "youtube"
        "дискорд" -> "discord"
        "хром" -> "chrome"
        "карты гугл", "гугл карты", "гугл картах" -> "google maps"
        "ютубе" -> "youtube"
        "телеграме", "телеграмме" -> "telegram"
        "вк", "вконтакте" -> "vk"
        else -> null
      }

    fun matchesApp(query: String, label: String): Boolean = matchesLabel(query, label) ||
      appAlias(query)?.let { matchesLabel(it, label) } == true

    fun exactApp(query: String, label: String): Boolean =
      query.equals(label, ignoreCase = true) || appAlias(query)?.equals(label, ignoreCase = true) == true

    fun parse(msg: JSONObject, session: Int, now: Long): PhoneRequest? {
      if (msg.opt("type") != "command") return null
      val action = msg.opt("action") as? String ?: return null
      val id = msg.opt("id") as? String ?: return null
      val raw = msg.opt("arg") as? String ?: return null
      if (!job.matches(id)) return null
      if (action == "phone.check") return if (raw.isEmpty()) PhoneRequest(id, action, "", session, now) else null
      if (action == "phone.ui") return AppStep.parse(raw)?.let { PhoneRequest(id, action, raw, session, now) }
      if (action == "phone.mail") return MailDraft.parse(raw)?.let { PhoneRequest(id, action, raw, session, now) }
      if (action == "phone.route") return PhoneRoute.parse(raw)?.let { PhoneRequest(id, action, raw, session, now) }
      if (action == "phone.sendfile") return AttachmentApp.parse(raw)?.let { (app, query) ->
        PhoneRequest(id, action, query, session, now, attachment = app)
      }
      if (action == "phone.event" || action == "phone.event_place") {
        val event = CalendarDraft.parse(raw, withPlace = action == "phone.event_place") ?: return null
        return PhoneRequest(id, action, raw, session, now, event = event)
      }
      if (raw.length !in 1..581) return null
      val arg = raw.trim()
      val appText = action == "phone.search" || action == "phone.share"
      val multi = appText || action == "phone.message"
      if (arg.isEmpty() || (!multi && action != "phone.note" && arg.length > 200) ||
          raw.any { (it.isISOControl() && !(multi && it == '\n')) ||
            it.category == CharCategory.FORMAT || it.category == CharCategory.LINE_SEPARATOR ||
            it.category == CharCategory.PARAGRAPH_SEPARATOR } || (multi && raw.count { it == '\n' } != 1)) return null
      when (action) {
        "phone.dial" -> if (!name.matches(arg) && number(arg) == null) return null
        "phone.alarm" -> if (!clock.matches(arg)) return null
        "phone.navigate" -> if (arg.none { it.isLetterOrDigit() }) return null
        "phone.message" -> if (arg.count { it == '\n' } != 1 ||
          arg.substringAfter('\n').length !in 1..500 ||
          number(arg.substringBefore('\n')) == null) return null
        "phone.photo", "phone.calendar" -> if (!date.matches(arg) ||
          runCatching { dayFormat().parse(arg) }.getOrNull() == null) return null
        "phone.app" -> if (arg.length > 80 || words(arg).isEmpty()) return null
        "phone.search", "phone.share" -> {
          val label = arg.substringBefore('\n').trim()
          val body = arg.substringAfter('\n', "").trim()
          val limit = if (action == "phone.search") 180 else 500
          if (label.length !in 1..80 || (label != "*" && words(label).isEmpty()) ||
              body.length !in 1..limit || (action == "phone.search" && sensitive.containsMatchIn(body))) return null
        }
        "phone.note" -> if (arg.length > 500) return null
        "phone.file" -> if (arg.length > 180 || (arg != "*" && words(arg).isEmpty())) return null
        "phone.volume" -> if (!arg.matches(Regex("[0-9]{1,3}")) || arg.toInt() !in 0..100) return null
        "phone.timer" -> if (!arg.matches(Regex("[0-9]{1,5}")) || arg.toInt() !in 1..86400) return null
        "phone.media" -> if (arg !in media) return null
        "phone.settings" -> if (arg !in settings) return null
        else -> return null
      }
      return PhoneRequest(id, action, arg, session, now, msg.opt("allow_quick") == true)
    }

    private val separator = Regex("[^\\p{L}0-9]+")
    internal fun words(value: String) =
      value.lowercase().replace('ё', 'е').split(separator).filter(String::isNotEmpty)

    /** Declensions only affect the suggestions. The owner always picks the actual number. */
    fun contactFilter(query: String): (String) -> Boolean {
      val tokens = words(query).map { token ->
        when {
          token.length >= 4 && token.endsWith("ии") -> setOf(token, token.dropLast(1) + "я")
          token.length >= 3 && token.last() in "уюе" ->
            listOf("", "а", "я", "ь", "й").map { token.dropLast(1) + it }.toSet() + token
          else -> setOf(token)
        }
      }
      return { display ->
        val actual = words(display)
        tokens.isNotEmpty() && tokens.all { variants -> actual.any { it in variants } }
      }
    }
  }
}

/** Keep only ids after a request has been opened. Rotation, replays and stale notifications
 * cannot trigger a second handoff. Lifetime is deliberately limited to the running process. */
internal class PhoneInbox {
  private val recent = LinkedHashSet<String>()
  private val pending = mutableMapOf<String, PhoneRequest>()

  @Synchronized fun offer(req: PhoneRequest): Boolean {
    pending.values.removeAll { req.created - it.created >= PhoneRequest.TTL_MS }
    if (pending.size >= 8 || !recent.add(req.id)) return false
    if (recent.size > 256) recent.remove(recent.first())
    pending[req.id] = req
    return true
  }

  @Synchronized fun take(id: String): PhoneRequest? = pending.remove(id)
  @Synchronized fun clear() = pending.clear()
}
