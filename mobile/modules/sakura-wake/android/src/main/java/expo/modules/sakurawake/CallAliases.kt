package expo.modules.sakurawake

import java.security.MessageDigest
import java.util.Locale

/** One local alias per selected number. Persist only the row key and digests of the approved forms. */
internal object CallAliases {
  private val label = Regex("[а-яa-z]{2,24}(?:[ -][а-яa-z]{2,24}){0,2}")
  private val forms = listOf(
    "мама маме", "мамочка мамочке", "мать матери", "папа папе", "папочка папочке", "отец отцу",
    "бабушка бабушке", "дедушка дедушке", "сын сыну", "дочь дочери", "брат брату", "сестра сестре",
    "муж мужу", "жена жене", "тетя тете", "дядя дяде"
  ).map { it.split(' ') }

  private fun normalized(raw: String): String? {
    if (raw.length !in 2..40 || raw.any { it.isISOControl() }) return null
    val value = raw.lowercase(Locale.ROOT).replace('ё', 'е').trim().replace(Regex(" +"), " ")
    if (!label.matches(value) || (value.any { it in 'a'..'z' } && value.any { it in 'а'..'я' })) return null
    return value
  }

  /** Show exactly these spellings before saving. No fuzzy matching or inflection guesses. */
  fun variants(raw: String): List<String> {
    val value = normalized(raw) ?: return emptyList()
    return forms.firstOrNull { value in it } ?: listOf(value)
  }

  private fun digest(word: String) = MessageDigest.getInstance("SHA-256")
    .digest("sakura.call.alias:$word".toByteArray()).joinToString("") {
      (it.toInt() and 255).toString(16).padStart(2, '0')
    }

  fun without(entries: Set<String>, keys: Set<String>) =
    entries.filterNot { it.substringBefore('|') in keys }.toSet()

  /** null means no alias. An ambiguous entry must never fall back to a similarly named contact. */
  fun lookup(entries: Set<String>, raw: String): String? {
    if (entries.isEmpty()) return null
    val token = digest(normalized(raw) ?: return null)
    val matches = entries.filter { token in it.substringAfter('|', "").split(',') }
    if (matches.isEmpty()) return null
    return matches.singleOrNull()?.substringBefore('|').orEmpty()
  }

  fun assign(entries: Set<String>, contact: PhoneContact, label: String): Set<String>? {
    if (contact.directTarget(contact, true, true) == null) return null
    val key = contact.promptKey()
    val others = without(entries, setOf(key))
    val words = variants(label)
    if (words.isEmpty() || others.size >= 24 || words.any { lookup(others, it) != null }) return null
    return others + (key + "|" + words.joinToString(",") { digest(it) })
  }
}
