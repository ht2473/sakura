package expo.modules.sakurawake

import java.security.SecureRandom

/** A single local attempt. Never accept a bare yes, a partial hypothesis or multiple alternatives. */
internal class CallChallenge(val code: String, private val issued: Long, val short: Boolean = false) {
  private var used = false
  private val prefix get() = if (short) "Набирай" else "Подтверждаю звонок"
  val phrase get() = prefix + " " + code.toList().joinToString(" ")

  fun current(now: Long) = !used && now - issued in 0L until TTL

  /** Only fixed vocabulary and digits. Neither contact text nor the approval phrase enters TTS. */
  fun announcement(contact: PhoneContact): String? {
    val number = contact.directTarget(contact, true, true) ?: return null
    fun read(digits: String) = digits.toList().joinToString(", ") { numbers[it - '0'] }
    return "Последние цифры номера: ${read(number.takeLast(4))}. Код: ${read(code)}."
  }

  fun accept(results: List<String>, now: Long, eligible: Boolean): Boolean {
    val active = current(now)
    used = true
    if (!eligible || !active || results.size != 1) return false
    val words = results.single().trim().trimEnd('.', '!').lowercase().split(Regex("\\s+"))
    val required = prefix.lowercase().split(" ")
    if (words.take(required.size) != required) return false
    return digits(words.drop(required.size)) == code
  }

  companion object {
    const val TTL = 15_000L
    private val numbers = listOf("ноль", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять")
    fun digits(words: List<String>) = words.joinToString("") { word ->
      when {
        word in numbers -> numbers.indexOf(word).toString()
        word.all { it in '0'..'9' } -> word
        else -> "?"
      }
    }
    fun create(now: Long, short: Boolean = false, exclude: String? = null): CallChallenge {
      val random = SecureRandom()
      var value: String
      do { value = (1000 + random.nextInt(9000)).toString() } while (value == exclude)
      return CallChallenge(value, now, short)
    }
  }
}
