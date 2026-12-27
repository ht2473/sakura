package expo.modules.sakurawake

import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.Locale

/** A request is only a local invitation. No number from Contacts goes back over the socket. */
internal data class PhoneRequest(
  val id: String, val action: String, val arg: String, val session: Int, val created: Long
) {
  fun current(session: Int, now: Long) =
    this.session == session && now - created in 0L until TTL_MS

  companion object {
    const val TTL_MS = 120_000L
    val features = setOf("phone.dial", "phone.navigate", "phone.alarm", "phone.message", "phone.photo")
    private val job = Regex("job_[A-Za-z0-9._:-]{1,120}")
    private val clock = Regex("(?:[01][0-9]|2[0-3]):[0-5][0-9]")
    private val name = Regex("[\\p{L}][\\p{L}0-9 .’'\\-]{0,79}")
    private val digits = Regex("\\+?[0-9]{3,15}")
    private val date = Regex("(?:19|20)[0-9]{2}-[0-9]{2}-[0-9]{2}")

    fun dayFormat() = SimpleDateFormat("yyyy-MM-dd", Locale.ROOT).apply { isLenient = false }

    fun number(text: String): String? =
      text.filterNot { it in " ()-\u00a0" }.takeIf(digits::matches)

    fun parse(msg: JSONObject, session: Int, now: Long): PhoneRequest? {
      if (msg.opt("type") != "command") return null
      val action = msg.opt("action") as? String ?: return null
      val id = msg.opt("id") as? String ?: return null
      val raw = msg.opt("arg") as? String ?: return null
      if (!job.matches(id) || raw.length !in 1..540) return null
      val arg = raw.trim()
      if (arg.isEmpty() || (action != "phone.message" && arg.length > 200) ||
          arg.any { (it.isISOControl() && !(action == "phone.message" && it == '\n')) ||
            it.category == CharCategory.FORMAT }) return null
      when (action) {
        "phone.dial" -> if (!name.matches(arg) && number(arg) == null) return null
        "phone.alarm" -> if (!clock.matches(arg)) return null
        "phone.navigate" -> if (arg.none { it.isLetterOrDigit() }) return null
        "phone.message" -> if (arg.count { it == '\n' } != 1 ||
          arg.substringAfter('\n').length !in 1..500 ||
          number(arg.substringBefore('\n')) == null) return null
        "phone.photo" -> if (!date.matches(arg) ||
          runCatching { dayFormat().parse(arg) }.getOrNull() == null) return null
        else -> return null
      }
      return PhoneRequest(id, action, arg, session, now)
    }

    private val separator = Regex("[^\\p{L}0-9]+")
    private fun words(value: String) =
      value.lowercase().replace('ё', 'е').split(separator).filter(String::isNotEmpty)

    /** Declensions only affect the suggestions. The owner always picks the actual number. */
    fun contactFilter(query: String): (String) -> Boolean {
      val tokens = words(query).map { token ->
        if (token.length >= 4 && token.last() in "уюе")
          listOf("", "а", "я", "ь", "й").map { token.dropLast(1) + it }.toSet() + token
        else setOf(token)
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
