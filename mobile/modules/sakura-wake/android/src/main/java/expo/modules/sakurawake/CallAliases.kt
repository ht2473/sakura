package expo.modules.sakurawake

import java.security.MessageDigest
import java.util.Locale

/** A local group of exact aliases. Persist only the row key and digests of the approved forms. */
internal object CallAliases {
  private val label = Regex("[а-яa-z]{2,24}(?:[ -][а-яa-z]{2,24}){0,2}")
  private val forms = listOf(
    "мама маме", "мамочка мамочке", "мать матери", "папа папе", "папочка папочке", "отец отцу",
    "бабушка бабушке", "дедушка дедушке", "сын сыну", "дочь дочери", "брат брату", "сестра сестре",
    "муж мужу", "жена жене", "тетя тете", "дядя дяде", "друг другу", "подруга подруге",
    "максим максиму", "макс максу", "сергей сергею", "алексей алексею", "андрей андрею",
    "александр александру", "александра александре", "дмитрий дмитрию", "дима диме",
    "михаил михаилу", "миша мише", "николай николаю", "коля коле", "иван ивану", "ваня ване",
    "артем артему", "антоний антонию", "антон антону", "евгений евгению",
    "владимир владимиру", "вова вове", "олег олегу", "павел павлу", "паша паше",
    "петр петру", "петя пете", "илья илье", "егор егору", "роман роману", "рома роме",
    "саша саше", "леша леше", "ирина ирине", "ира ире", "ольга ольге", "оля оле",
    "елена елене", "лена лене", "мария марии", "маша маше", "анна анне", "аня ане",
    "екатерина екатерине", "катя кате", "татьяна татьяне", "таня тане", "юлия юлии",
    "юля юле", "дарья дарье", "даша даше", "алена алене", "светлана светлане",
    "наталья наталье", "наташа наташе", "настя насте", "анастасия анастасии"
  ).map { it.split(' ') }

  private fun normalized(raw: String): String? {
    if (raw.length !in 2..40 || raw.any { it.isISOControl() }) return null
    val value = raw.lowercase(Locale.ROOT).replace('ё', 'е').trim().replace(Regex(" +"), " ")
    if (!label.matches(value) || (value.any { it in 'a'..'z' } && value.any { it in 'а'..'я' })) return null
    return value
  }

  /** Show exactly these spellings before saving. No fuzzy matching or inflection guesses. */
  fun variants(raw: String): List<String> {
    if (raw.length > 124 || raw.any { it.isISOControl() }) return emptyList()
    val labels = raw.split(',')
    if (labels.size > 3) return emptyList()
    val approved = linkedSetOf<String>()
    for (item in labels) {
      val value = normalized(item.trim()) ?: return emptyList()
      val parts = value.split(' ')
      val pairs = parts.map { part -> forms.singleOrNull { part in it } }
      if (pairs.any { it == null }) {
        approved.add(value)
      } else {
        // Change all words together, e.g. «мама Таня» / «маме Тане», never mix forms.
        val spellings = (0..1).map { index -> pairs.joinToString(" ") { it!![index] } }
        if (value in spellings) approved.addAll(spellings.filter { it.length <= 40 })
        else approved.add(value)
      }
    }
    return approved.toList()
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
