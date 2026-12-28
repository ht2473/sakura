package expo.modules.sakurawake

/** Audio output and recognition are separate turns. A failure consumes the one local attempt. */
internal class CallTurn(val challenge: CallChallenge, val spoken: Boolean, val second: Boolean = false) {
  enum class Result { ACCEPT, DISMISS, REPEAT, REJECT }
  private enum class Phase { OUTPUT, SILENCE, OPENING, READY, SPEECH, CLOSED }
  private var phase = if (spoken) Phase.OUTPUT else Phase.SILENCE
  private var quietFrom: Long? = null
  private var readyAt = 0L
  private var speechAt = 0L

  fun finishedOutput(now: Long): Boolean {
    if (phase != Phase.OUTPUT) return reject()
    quietFrom = now
    phase = Phase.SILENCE
    return true
  }

  fun openMic(now: Long): Boolean {
    if (phase != Phase.SILENCE || (spoken && now - (quietFrom ?: return reject()) < QUIET_MS)) return reject()
    phase = Phase.OPENING
    return true
  }

  fun ready(now: Long): Boolean {
    if (phase != Phase.OPENING) return reject()
    readyAt = now
    phase = Phase.READY
    return true
  }

  fun speech(now: Long): Boolean {
    if (phase != Phase.READY || now < readyAt) return reject()
    speechAt = now
    phase = Phase.SPEECH
    return true
  }

  fun finish(options: List<String>, now: Long, eligible: Boolean): Result {
    val allowed = eligible && phase == Phase.SPEECH && now >= speechAt && challenge.current(now)
    phase = Phase.CLOSED
    if (challenge.accept(options, now, allowed)) return Result.ACCEPT
    if (!allowed) return Result.REJECT
    val answer = options.singleOrNull()?.trim()?.trimEnd('.', '!')?.lowercase()
    if (answer in cancellation) return Result.DISMISS
    return when (answer) {
      "повтори", "повтори код", "ещё раз", "еще раз" -> if (second) Result.REJECT else Result.REPEAT
      else -> Result.REJECT
    }
  }

  fun close() { phase = Phase.CLOSED }
  private fun reject(): Boolean {
    close()
    return false
  }

  companion object {
    const val QUIET_MS = 650L
    val cancellation = setOf("отмена", "отмени", "отмени звонок", "не звони", "не набирай", "стоп")
  }
}

/** Once interrupted, the same approval cannot be reused even if focus or audio returns. */
internal class CallConsent(private val approvedAt: Long, private val epoch: Long) {
  private var revoked = false

  fun current(now: Long, currentEpoch: Long, visible: Boolean, allowed: Boolean, audioFree: Boolean): Boolean {
    if (!visible || !allowed || !audioFree || epoch != currentEpoch || now - approvedAt !in 0L until TTL)
      revoked = true
    return !revoked
  }

  companion object {
    const val TTL = 4000L
  }
}
