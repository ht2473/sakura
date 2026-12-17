package expo.modules.sakurawake

/** Scope is this phone process, including RFCOMM reconnects. Never store audio or text. */
internal class WatchRequestWindow {
  private val recent = LinkedHashMap<String, Long>()

  @Synchronized
  fun claim(id: String?, now: Long): Boolean {
    if (id.isNullOrBlank()) return true // older clients without retry ids
    while (recent.isNotEmpty() && now - recent.values.first() >= 30_000L) {
      recent.remove(recent.keys.first())
    }
    if (recent.containsKey(id)) return false
    if (recent.size >= 128) recent.remove(recent.keys.first())
    recent[id] = now
    return true
  }
}
