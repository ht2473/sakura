package ru.sakura.mobile.wear

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import android.util.Log
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Shared haptic & UserContextEnvelope / RFCOMM dispatcher for SakuraOS Watch.
 */
object SakuraGestureDispatcher {
  const val ONLY_IN_APP = "pinch_foreground_only"
  private val isoFormat = SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss", Locale.US)

  fun vibrateShort(context: Context, durationMs: Long = 35L) {
    try {
      val vibrator = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
        context.getSystemService(VibratorManager::class.java)?.defaultVibrator
      } else {
        @Suppress("DEPRECATION")
        context.getSystemService(Context.VIBRATOR_SERVICE) as? Vibrator
      }
      vibrator?.vibrate(VibrationEffect.createOneShot(durationMs, VibrationEffect.DEFAULT_AMPLITUDE))
    } catch (_: Exception) {}
  }

  fun vibrateError(context: Context) {
    try {
      val vibrator = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
        context.getSystemService(VibratorManager::class.java)?.defaultVibrator
      } else {
        @Suppress("DEPRECATION")
        context.getSystemService(Context.VIBRATOR_SERVICE) as? Vibrator
      }
      val pattern = longArrayOf(0L, 65L, 70L, 95L)
      vibrator?.vibrate(VibrationEffect.createWaveform(pattern, -1))
    } catch (_: Exception) {}
  }

  fun buildUserContextEnvelope(
    telemetry: ClanTelemetry,
    triggerType: String,
    preferredReplyDevice: String,
    textOrAudio: String = "",
    isAudio: Boolean = false,
    audioMime: String = "audio/mp4"
  ): JSONObject {
    val inputObj = JSONObject()
      .put("text_or_audio", textOrAudio)
      .put("is_audio", isAudio)
      .put("audio_mime", audioMime)
      .put("origin_device", "watch")
      .put("trigger_type", triggerType)
      .put("preferred_reply_device", preferredReplyDevice)

    val userStateObj = JSONObject()
      .put("heart_rate_bpm", telemetry.heartRate ?: JSONObject.NULL)
      .put("activity_state", telemetry.activityState())
      .put("steps_today", telemetry.stepsToday ?: JSONObject.NULL)
      .put("local_time", synchronized(isoFormat) { isoFormat.format(Date()) })

    val envObj = JSONObject()
      .put("pc_online", telemetry.pcOnline)
      .put("pc_presence", telemetry.pcPresence)
      .put("pc_idle_seconds", telemetry.pcIdleSeconds ?: JSONObject.NULL)
      .put("pc_active_window", telemetry.pcActiveWindow)
      .put("pc_media_playing", telemetry.pcMediaPlaying)
      .put("phone_battery", telemetry.phoneBattery ?: JSONObject.NULL)
      .put("watch_battery", telemetry.watchBattery ?: JSONObject.NULL)
      .put("headphones_connected", telemetry.headphonesConnected)

    return JSONObject()
      .put("input", inputObj)
      .put("user_state", userStateObj)
      .put("environment", envObj)
  }

  fun dispatchImuDoublePinch(context: Context) {
    if (SakuraPinchSensorService.configuring || !SakuraLinkClient.latestTelemetry.watchGestureEnabled) return
    if (SakuraHomeActivity.isForegroundActive) {
      context.sendBroadcast(Intent(SakuraLinkClient.ACTION_DOUBLE_PINCH).setPackage(context.packageName))
    } else {
      if (context.getSharedPreferences(SakuraLinkClient.PREFS_NAME, Context.MODE_PRIVATE)
          .getBoolean(ONLY_IN_APP, false)) return
      vibrateShort(context, 35L)
      val appCtx = context.applicationContext
      val t = SakuraLinkClient.latestTelemetry
      val routeMode = MicRouteMode.fromPref(
        appCtx.getSharedPreferences(SakuraLinkClient.PREFS_NAME, Context.MODE_PRIVATE)
          .getString(SakuraLinkClient.KEY_MIC_ROUTE, MicRouteMode.AUTO.prefValue)
      )
      val mic = t.resolveEffectiveMic(routeMode)
      if (mic == "pc" || mic == "phone") {
        val env = buildUserContextEnvelope(t, "pinch_gesture", preferredReplyDevice = mic)
        Thread({
          if (!SakuraLinkClient.sendPinchWakeWithAck("watch_pinch_bg", mic, routeMode, env)) {
            // A missing receipt is ambiguous. Never open a second microphone.
            vibrateError(appCtx)
          }
        }, "SakuraBgPinchDispatch").apply {
          isDaemon = true
          start()
        }
        return
      }
      // Never replace another app or start the watch microphone from the background.
      try {
        val manager = appCtx.getSystemService(NotificationManager::class.java) ?: return
        if (!manager.areNotificationsEnabled()) {
          vibrateError(appCtx)
          return
        }
        val channel = "sakura_pinch"
        manager.createNotificationChannel(NotificationChannel(channel, "Жест Сакуры", NotificationManager.IMPORTANCE_DEFAULT))
        val open = PendingIntent.getActivity(appCtx, 314, Intent(appCtx, SakuraHomeActivity::class.java),
          PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        manager.notify(7314, Notification.Builder(appCtx, channel)
          .setSmallIcon(android.R.drawable.ic_btn_speak_now)
          .setContentTitle("Сакура")
          .setContentText("Откройте и коснитесь сферы для записи")
          .setContentIntent(open).setAutoCancel(true).setTimeoutAfter(15_000L).build())
      } catch (e: Exception) {
        Log.w("SakuraWatch", "Gesture notification unavailable", e)
        vibrateError(appCtx)
      }
    }
  }
}
