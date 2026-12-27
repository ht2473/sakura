package expo.modules.sakurawake

/** Pure decision logic, also used immediately before dispatch. */
internal object QuickPolicy {
  const val VOLUME = "phone.volume"
  const val MEDIA = "phone.media"
  const val APP = "phone.app"
  const val MAX_AGE_MS = 4_000L

  fun allow(request: PhoneRequest, grants: Set<String>, current: Boolean, unlocked: Boolean,
            now: Long, app: String? = null): Boolean {
    if (!request.quick || !current || !unlocked || now - request.created !in 0L until MAX_AGE_MS) return false
    return when (request.action) {
      VOLUME -> VOLUME in grants && request.arg.toIntOrNull() in 0..50
      MEDIA -> MEDIA in grants && request.arg in PhoneRequest.media
      APP -> app != null && app.startsWith("app:") && app in grants
      else -> false
    }
  }

  // Quantisation on devices with an odd number of steps must not exceed the cap.
  fun volumeIndex(max: Int, percent: Int): Int {
    require(max in 1..100000 && percent in 0..50)
    return minOf(max / 2, (max * percent + 50) / 100)
  }

  fun recent(previous: String, id: String): String? {
    val ids = previous.split('|').filter(String::isNotEmpty)
    if (id in ids) return null
    return (ids.takeLast(127) + id).joinToString("|")
  }
}
