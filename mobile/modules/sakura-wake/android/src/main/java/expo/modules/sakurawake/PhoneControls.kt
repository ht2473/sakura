package expo.modules.sakurawake

/** Playback override lives only for the lifetime of the Android process.
 * A watch cannot grant permissions or re-enable voice disabled on the phone. */
internal class PhoneControls {
  @Volatile private var muted = false
  private val recent = LinkedHashMap<String, String>()

  fun canSpeak(enabled: Boolean) = enabled && !muted

  @Synchronized fun apply(id: String?, action: String, stop: () -> Unit): Boolean {
    if (id.isNullOrBlank() || id.length > 128) return false
    recent[id]?.let { return it == action }
    when (action) {
      "stop" -> stop()
      "mute" -> { muted = true; stop() }
      "unmute" -> muted = false
      else -> return false
    }
    if (recent.size >= 128) recent.remove(recent.keys.first())
    recent[id] = action
    return true
  }
}
