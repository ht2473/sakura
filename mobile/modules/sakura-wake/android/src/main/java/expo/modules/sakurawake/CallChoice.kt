package expo.modules.sakurawake

/** One local selection. This result can only identify a row for a separate confirmation screen. */
internal class CallChoice private constructor(val rows: List<PhoneContact>, private val endings: List<String>) {
  sealed class Result {
    object Reject : Result()
    object Dismiss : Result()
    data class Pick(val contact: PhoneContact) : Result()
  }

  /** Show the picker for one saved person. Never pick an arbitrary favourite among namesakes. */
  fun allowPrompt(request: PhoneRequest, saved: Set<String>) = request.action == "phone.dial" &&
    rows.all { it.contactId == rows.first().contactId && it.name == rows.first().name &&
      wholeName(it, request.arg) && it.promptKey() in saved }

  fun allowCode(request: PhoneRequest, listening: Set<String>) =
    endings.distinct().size == rows.size && allowPrompt(request, listening)

  inner class Attempt(private val started: Long) {
    private var readyAt: Long? = null
    private var speechAt: Long? = null
    private var closed = false

    fun current(now: Long) = !closed && now - started in 0L until CallChallenge.TTL
    fun close() { closed = true }

    fun ready(now: Long): Boolean {
      if (!current(now) || readyAt != null) return false.also { close() }
      readyAt = now
      return true
    }

    fun speech(now: Long): Boolean {
      if (!current(now) || now < (readyAt ?: Long.MAX_VALUE) || speechAt != null)
        return false.also { close() }
      speechAt = now
      return true
    }

    fun finish(options: List<String>, now: Long, eligible: Boolean): Result {
      val allowed = eligible && current(now) && now >= (speechAt ?: Long.MAX_VALUE)
      close()
      if (!allowed) return Result.Reject
      val text = options.singleOrNull()?.trim()?.trimEnd('.', '!')?.lowercase() ?: return Result.Reject
      if (text in CallTurn.cancellation) return Result.Dismiss
      val words = text.replace('ё', 'е').split(Regex("\\s+"))
      if (words.first() != "выбираю") return Result.Reject
      val index = when {
        words.size == 2 && words[1] in ordinals -> ordinals.indexOf(words[1])
        words.size == 3 && words[1] == "номер" -> position(words[2])
        words.size == 2 -> position(words[1])
        words.size in 3..6 && words[1] == "окончание" -> {
          val ending = CallChallenge.digits(words.drop(2))
          endings.indices.singleOrNull { endings[it] == ending } ?: return Result.Reject
        }
        else -> return Result.Reject
      }
      return rows.getOrNull(index)?.let { Result.Pick(it) } ?: Result.Reject
    }

    private fun position(word: String) = CallChallenge.digits(listOf(word)).singleOrNull()
      ?.takeIf { it in '1'..'6' }?.let { it - '1' } ?: -1
  }

  companion object {
    private val ordinals = listOf("первый", "второй", "третий", "четвертый", "пятый", "шестой")

    /** Known full forms such as «Мама» / «маме» apply only to the explicit selection flow. */
    fun wholeName(contact: PhoneContact, query: String) = contact.name.equals(query, true) ||
      (',' !in contact.name && query.lowercase().replace('ё', 'е') in CallAliases.variants(contact.name))

    fun create(contacts: List<PhoneContact>): CallChoice? {
      if (contacts.size !in 2..6 || contacts.distinctBy { it.rowId }.size != contacts.size) return null
      val numbers = contacts.map { it.directTarget(it, true, true) ?: return null }
      if (numbers.distinct().size != contacts.size) return null
      return CallChoice(contacts.toList(), numbers.map { it.takeLast(4) })
    }
  }
}
