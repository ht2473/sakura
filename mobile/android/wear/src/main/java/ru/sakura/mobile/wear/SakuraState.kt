package ru.sakura.mobile.wear

import android.os.SystemClock

enum class CoreState(val label: String, val code: String) {
  WAITING("SAKURA · STANDBY", "// OFFLINE"),
  IDLE("SAKURA · ONLINE", "// IDLE"),
  LISTENING("SAKURA · LISTENING", "// RX VOICE"),
  THINKING("SAKURA · THINKING", "// BRAIN"),
  SPEAKING("SAKURA · SPEAKING", "// TX VOICE"),
  ALERT("SAKURA · ALERT", "// PRIORITY"),
  AOD("SAKURA · SLEEP", "// AoD")
}

enum class MicRouteMode(val prefValue: String, val shortLabel: String) {
  AUTO("auto", "AUTO"),
  WATCH("watch", "MIC: WATCH"),
  PC("pc", "MIC: PC"),
  PHONE("phone", "MIC: PHONE");

  fun next(): MicRouteMode = when (this) {
    AUTO -> WATCH
    WATCH -> PC
    PC -> PHONE
    PHONE -> AUTO
  }

  companion object {
    fun fromPref(raw: String?): MicRouteMode =
      entries.firstOrNull { it.prefValue == raw } ?: AUTO
  }
}

data class ClanTelemetry(
  val pcOnline: Boolean = false,
  val pcCpu: Int? = null,
  val pcTemp: Double? = null,
  val pcGpu: Int? = null,
  val pcRam: Int? = null,
  val pcPresence: String = "AWAY",
  val pcIdleSeconds: Int? = null,
  val pcActiveWindow: String = "",
  val pcMediaPlaying: Boolean = false,
  val mostechOnline: Boolean = false,
  val mostechCpu: Int? = null,
  val phoneOnline: Boolean = false,
  val phoneMicReady: Boolean = true,
  val phoneRoute: MicRouteMode = MicRouteMode.AUTO,
  val phoneBattery: Int? = null,
  val headphonesConnected: Boolean = false,
  val watchBattery: Int? = null,
  val heartRate: Int? = null,
  val stepsToday: Int? = null,
  val lastStepDetectedAtMs: Long = 0L,
  val vpsOnline: Boolean = false,
  val ping: Int? = null,
  val watchGestureEnabled: Boolean = true,
  val wakeWordEnabled: Boolean = false,
  val btConnected: Boolean = false
) {
  fun isWalking(nowElapsedMs: Long = SystemClock.elapsedRealtime()): Boolean =
    lastStepDetectedAtMs > 0L && (nowElapsedMs - lastStepDetectedAtMs) in 0L..10_000L

  fun activityState(nowElapsedMs: Long = SystemClock.elapsedRealtime()): String = when {
    isWalking(nowElapsedMs) -> "walking"
    heartRate != null && heartRate < 64 -> "resting"
    else -> "still"
  }

  fun resolveEffectiveMic(
    mode: MicRouteMode,
    nowElapsedMs: Long = SystemClock.elapsedRealtime()
  ): String = when (if (mode == MicRouteMode.AUTO) phoneRoute else mode) {
    MicRouteMode.WATCH -> "watch"
    MicRouteMode.PC -> if (btConnected && pcOnline) "pc" else "watch"
    MicRouteMode.PHONE -> if (btConnected && phoneOnline && phoneMicReady) "phone" else "watch"
    MicRouteMode.AUTO -> {
      val walking = isWalking(nowElapsedMs)
      when {
        btConnected && pcOnline && pcPresence.equals("AT_DESK", ignoreCase = true) && !walking -> "pc"
        btConnected && phoneOnline && phoneMicReady && headphonesConnected -> "phone"
        else -> "watch"
      }
    }
  }

  fun formatMicTargetShort(
    mode: MicRouteMode,
    nowElapsedMs: Long = SystemClock.elapsedRealtime()
  ): String {
    val effective = resolveEffectiveMic(mode, nowElapsedMs)
    return when (effective) {
      "pc" -> "PC"
      "phone" -> "A34"
      else -> "WATCH"
    }
  }

  fun formatMicPill(
    mode: MicRouteMode,
    isListening: Boolean = false,
    activeTarget: String? = null,
    nowElapsedMs: Long = SystemClock.elapsedRealtime()
  ): String {
    val target = (activeTarget ?: resolveEffectiveMic(mode, nowElapsedMs)).let {
      when (it) {
        "pc" -> "PC"
        "phone" -> "A34"
        else -> "WATCH"
      }
    }
    return when {
      isListening -> "REC · $target"
      mode == MicRouteMode.AUTO -> "AUTO · $target"
      else -> "MIC · $target"
    }
  }
}
