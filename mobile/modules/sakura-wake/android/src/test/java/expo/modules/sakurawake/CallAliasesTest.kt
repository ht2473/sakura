package expo.modules.sakurawake

import org.junit.Assert.*
import org.junit.Test

class CallAliasesTest {
  private val contact = PhoneContact(12, 41, "Ирина", "8 (999) 000-00-00", true)
  private val other = contact.copy(rowId = 13, number = "89990000001")
  private val call = PhoneRequest("job_1", "phone.dial", "маме", 3, 100)

  @Test fun onlyDisplayedFormsResolveOneExactNumber() {
    val records = CallAliases.assign(emptySet(), contact, " МАМА ")!!
    assertEquals(listOf("мама", "маме"), CallAliases.variants("маме"))
    assertEquals(contact.promptKey(), CallAliases.lookup(records, "мама"))
    assertEquals(contact.promptKey(), CallAliases.lookup(records, "Маме"))
    assertNull(CallAliases.assign(records, other, "маме"))
    assertNull(CallAliases.lookup(records, "мам"))
    assertNull(CallAliases.lookup(records, "маме домой"))
    assertNull(CallAliases.lookup(records, "мамe")) // mixed Cyrillic and Latin
    for (privateText in listOf(contact.name, "мама", "маме", "9990000000"))
      assertFalse(records.toString().contains(privateText))
  }

  @Test fun aliasNeverOverridesTrustTimeOrEligibility() {
    val records = CallAliases.assign(emptySet(), contact, "маме")!!
    val keys = setOf(contact.promptKey(), other.promptKey())
    val alias = CallAliases.lookup(records, call.arg)
    assertTrue(contact.matchesPrompt(call, keys, 150, alias))
    assertFalse(contact.matchesPrompt(call, keys, 150))
    assertFalse(other.matchesPrompt(call, keys, 150, alias))
    assertFalse(contact.matchesPrompt(call, emptySet(), 150, alias))
    assertFalse(contact.matchesPrompt(call, keys, 5100, alias))
    assertFalse(contact.matchesPrompt(call.copy(action = "phone.file"), keys, 150, alias))
    assertFalse(contact.matchesPrompt(call.copy(arg = "+79990000000"), keys, 150, alias))
    val renamed = contact.copy(name = "Мама")
    assertFalse(renamed.matchesPrompt(call, setOf(renamed.promptKey()), 150, alias))
    assertFalse(renamed.matchesPrompt(call, setOf(renamed.promptKey()), 150, ""))
    assertNull(CallAliases.assign(records, other.copy(mobile = false), "мамочка"))
    assertNull(CallAliases.assign(records, other.copy(number = "112"), "справочная"))
    assertFalse(QuickPolicy.allow(call.copy(quick = true), keys, true, true, 150))
  }

  @Test fun duplicateStoredFormsFailClosedAndChangesRevokeOldSpelling() {
    val one = CallAliases.assign(emptySet(), contact, "мама")!!
    val two = CallAliases.assign(emptySet(), other, "маме")!!
    assertEquals("", CallAliases.lookup(one + two, "мама"))
    val replaced = CallAliases.assign(one, contact, "Моя тётя")!!
    assertEquals(contact.promptKey(), CallAliases.lookup(replaced, "моя   тетя"))
    assertNull(CallAliases.lookup(replaced, "маме"))
    val both = CallAliases.assign(replaced, other, "маме")!!
    assertEquals(replaced, CallAliases.without(both, setOf(other.promptKey())))
  }

  @Test fun automaticallyListeningRequiresAnExistingGrantAndAnExactRecentPrompt() {
    val key = contact.promptKey()
    val keys = setOf(key)
    assertTrue(contact.mayStartVoice(call, keys, 101, key, true, true))
    assertTrue(contact.mayStartVoice(call.copy(arg = "ирина"), keys, 101, null, true, true))
    for (request in listOf(call.copy(arg = "Ири"), call.copy(arg = "Ирине"), call.copy(arg = "И"))) {
      assertFalse(contact.mayStartVoice(request, keys, 101, null, true, true))
    }
    assertFalse(contact.mayStartVoice(call, keys, 101, key, false, true))
    assertFalse(contact.mayStartVoice(call, keys, 101, key, true, false))
    assertFalse(contact.mayStartVoice(call, keys, 5100, key, true, true))
    assertFalse(contact.mayStartVoice(call, keys, 99, key, true, true))
    assertFalse(contact.mayStartVoice(call, emptySet(), 101, key, true, true))
    assertFalse(contact.mayStartVoice(call, keys, 101, other.promptKey(), true, true))
  }

  @Test fun unsafeOrLongLabelsAndExcessContactsAreRefused() {
    for (value in listOf("", "я", "112", "*123#", "89990000000", "имя 12", "папа\n", "мам\u202eа",
      "мом@example", "a".repeat(41), "один два три четыре", "пaпа")) {
      assertNull(value, CallAliases.assign(emptySet(), contact, value))
    }
    val full = (1..24).map { "other$it|hash" }.toSet()
    assertNull(CallAliases.assign(full, contact, "мама"))
  }

  @Test fun namesAreExpandedOnlyWhenSavedAndShownTogether() {
    val label = "Ирина, мама Таня, любИМой сестре"
    val approved = CallAliases.variants(label)
    assertEquals(listOf("ирина", "ирине", "мама таня", "маме тане", "любимой сестре"), approved)
    val entries = CallAliases.assign(emptySet(), contact, label)!!
    for (word in approved) assertEquals(contact.promptKey(), CallAliases.lookup(entries, word))
    for (word in listOf("Ир", "Ира", "маме", "маме Таня", "тетя Таня", "мама, мама"))
      assertNull(word, CallAliases.lookup(entries, word))
    assertNull(CallAliases.assign(entries, other, "Папа, Ирине"))
    assertNull(CallAliases.assign(entries, other, "Оля,"))
    assertNull(CallAliases.assign(entries, other, "Оля, Ольга, Олечка, Олюшка"))
    assertEquals(listOf("илья", "илье"), CallAliases.variants("Илье"))
    assertEquals(listOf("артем", "артему"), CallAliases.variants("Артём"))
    assertEquals(listOf("жена", "жене"), CallAliases.variants("жене"))
  }
}
