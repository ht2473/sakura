package expo.modules.sakurawake

/** Audio output and recognition are separate turns. A failure consumes the one local attempt. */
internal class CallTurn(val challenge: CallChallenge, val spoken: Boolean) {
  enum class Result { ACCEPT, DISMISS, REJECT }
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
    val allowed = eligible && phase == Phase.SPEECH && now >= speechAt
    phase = Phase.CLOSED
    if (allowed && options.singleOrNull()?.trim()?.trimEnd('.', '!')?.lowercase() in
      setOf("отмена", "отмени звонок", "не звони")) return Result.DISMISS
    return if (challenge.accept(options, now, allowed)) Result.ACCEPT else Result.REJECT
  }

  fun close() { phase = Phase.CLOSED }
  private fun reject(): Boolean {
    close()
    return false
  }

  companion object {
    const val QUIET_MS = 650L
  }
}
