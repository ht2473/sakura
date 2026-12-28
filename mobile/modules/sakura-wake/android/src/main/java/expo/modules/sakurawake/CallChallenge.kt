package expo.modules.sakurawake

import java.security.SecureRandom

/** A single local attempt. Never accept a bare yes, a partial hypothesis or multiple alternatives. */
internal class CallChallenge(val code: String, private val issued: Long) {
  private var used = false
  val phrase get() = "Подтверждаю звонок " + code.toList().joinToString(" ")

  /** Only fixed vocabulary and digits. Neither contact text nor the approval phrase enters TTS. */
  fun announcement(contact: PhoneContact): String? {
    val number = contact.directTarget(contact, true, true) ?: return null
    fun read(digits: String) = digits.toList().joinToString(", ") { numbers[it - '0'] }
    return "Последние цифры номера: ${read(number.takeLast(4))}. Код: ${read(code)}."
  }

  fun accept(results: List<String>, now: Long, eligible: Boolean): Boolean {
    if (used) return false
    used = true
    if (!eligible || now - issued !in 0L until TTL || results.size != 1) return false
    val words = results.single().trim().trimEnd('.', '!').lowercase().split(Regex("\\s+"))
    if (words.take(2) != listOf("подтверждаю", "звонок")) return false
    val digits = words.drop(2).joinToString("") { word ->
      when {
        word in numbers -> numbers.indexOf(word).toString()
        word.all { it in '0'..'9' } -> word
        else -> "?"
      }
    }
    return digits == code
  }

  companion object {
    const val TTL = 15_000L
    private val numbers = listOf("ноль", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять")
    fun create(now: Long) = CallChallenge((1000 + SecureRandom().nextInt(9000)).toString(), now)
  }
}
