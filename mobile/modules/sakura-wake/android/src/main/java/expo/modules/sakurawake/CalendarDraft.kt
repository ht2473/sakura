package expo.modules.sakurawake

import android.annotation.TargetApi
import java.time.LocalDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.Locale
import java.util.TimeZone

/** A local date must map to exactly one instant. The duration is elapsed time, even across DST. */
@TargetApi(26)
internal class CalendarDraft private constructor(
  val title: String, val start: Long, val end: Long, val zoneId: String, val preview: String, val place: String?
) {
  fun current() = zoneId == TimeZone.getDefault().id

  companion object {
    private val date = Regex("(?:19|20)[0-9]{2}-[0-9]{2}-[0-9]{2}")
    private val clock = Regex("(?:[01][0-9]|2[0-3]):[0-5][0-9]")
    private val duration = Regex("[1-9][0-9]{0,3}")

    fun parse(raw: String, zoneId: String = TimeZone.getDefault().id, withPlace: Boolean = false): CalendarDraft? {
      if (raw.length !in 20..283) return null
      val fields = raw.split('\n')
      if (fields.size != (if (withPlace) 5 else 4)) return null
      val place = fields.getOrNull(4)
      if (place != null && !PhoneRoute.point(place)) return null
      val (day, time, length, title) = fields
      if (!date.matches(day) || !clock.matches(time) || !duration.matches(length) ||
          length.toInt() !in 1..1440 || title.length !in 1..100 || title.trim() != title ||
          '|' in title || PhoneRequest.sensitive.containsMatchIn(title) ||
          title.any { it.isISOControl() || it.category == CharCategory.FORMAT ||
            it.category == CharCategory.LINE_SEPARATOR || it.category == CharCategory.PARAGRAPH_SEPARATOR }) return null
      return runCatching {
        val zone = ZoneId.of(zoneId)
        val local = LocalDateTime.parse(day + "T" + time)
        val offset = zone.rules.getValidOffsets(local).singleOrNull() ?: return null
        val start = local.toInstant(offset)
        val end = start.plusSeconds(length.toLong() * 60)
        val format = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm xxx", Locale.ROOT).withZone(zone)
        val location = place?.let { "\nМесто — $it" }.orEmpty()
        CalendarDraft(title, start.toEpochMilli(), end.toEpochMilli(), zoneId,
          "$title$location\n\n$zoneId\nНачало — " + format.format(start) + "\nКонец — " + format.format(end) +
            "\nДлительность — $length мин", place)
      }.getOrNull()
    }
  }
}
