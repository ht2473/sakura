package ru.sakura.mobile.wear

import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/** One request, one result across reconnects. A rejection is terminal. */
internal class WatchAck(private val control: Boolean = false) {
  private val latch = CountDownLatch(1)
  @Volatile private var result: Boolean? = null

  @Synchronized fun complete(status: String) {
    if (result != null) return
    result = if (control) status == "control_done" else status == "accepted" || status == "listening"
    latch.countDown()
  }

  fun await(ms: Long): Boolean? = if (latch.await(ms, TimeUnit.MILLISECONDS)) result else null
}

/** Short-lived, in-memory watch cards. Phone handles OS notifications and sound. */
internal class WatchCards {
  private data class Card(val text: String, val at: Long)
  private val waiting = ArrayDeque<Card>()
  private var last: Card? = null

  @Synchronized fun offer(text: String, now: Long) {
    val body = text.trim().take(600)
    if (body.isEmpty() || waiting.any { it.text == body && now - it.at < 120_000 }) return
    if (last?.let { it.text == body && now - it.at < 10_000 } == true) return
    if (waiting.size >= 3) waiting.removeFirst()
    waiting.addLast(Card(body, now))
  }

  @Synchronized fun take(now: Long, visible: Boolean, state: CoreState): String? {
    while (waiting.isNotEmpty() && now - waiting.first().at >= 120_000) waiting.removeFirst()
    if (!visible || (state != CoreState.IDLE && state != CoreState.WAITING)) return null
    val card = waiting.removeFirstOrNull() ?: return null
    last = card.copy(at = now)
    return card.text
  }
}
