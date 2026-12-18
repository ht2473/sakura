package ru.sakura.mobile.wear

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.ServiceInfo
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.os.SystemClock
import android.util.Log
import androidx.core.content.ContextCompat

enum class PinchWakeMode(val prefValue: String, val badge: String) {
  OFF("off", "PINCH OFF"),
  SCREEN("screen", "PINCH SCR"),
  ALWAYS("always", "PINCH ALL");

  fun next(): PinchWakeMode = when (this) {
    OFF -> SCREEN
    SCREEN -> ALWAYS
    ALWAYS -> OFF
  }

  companion object {
    fun fromPref(raw: String?): PinchWakeMode =
      entries.firstOrNull { it.prefValue == raw } ?: SCREEN
  }
}

class SakuraPinchSensorService : Service(), SensorEventListener {
  private var sensorManager: SensorManager? = null
  private var linearAccel: Sensor? = null
  private var gyroscope: Sensor? = null
  private var wakeLock: PowerManager.WakeLock? = null
  private var sensorsRegistered = false
  private var screenReceiverRegistered = false

  private var detector: DoublePinchDetector? = null

  private val screenReceiver = object : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
      if (getMode(this@SakuraPinchSensorService) != PinchWakeMode.SCREEN) return
      when (intent.action) {
        Intent.ACTION_SCREEN_ON -> registerSensors()
        Intent.ACTION_SCREEN_OFF -> unregisterSensors()
      }
    }
  }

  override fun onCreate() {
    super.onCreate()
    SakuraLinkClient.hydrateFromPrefs(applicationContext)
    ensureChannel()
    startForegroundCompat()
    sensorManager = getSystemService(SensorManager::class.java)
    linearAccel = sensorManager?.getDefaultSensor(Sensor.TYPE_LINEAR_ACCELERATION)
    gyroscope = sensorManager?.getDefaultSensor(Sensor.TYPE_GYROSCOPE)
    val filter = IntentFilter().apply {
      addAction(Intent.ACTION_SCREEN_ON)
      addAction(Intent.ACTION_SCREEN_OFF)
    }
    ContextCompat.registerReceiver(this, screenReceiver, filter, ContextCompat.RECEIVER_EXPORTED)
    screenReceiverRegistered = true
  }

  override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
    val mode = getMode(this)
    if (configuring || !SakuraLinkClient.latestTelemetry.watchGestureEnabled ||
        intent?.action == ACTION_STOP || mode == PinchWakeMode.OFF) {
      stopSelfCleanly()
      return START_NOT_STICKY
    }
    startForegroundCompat()
    applyMode(mode)
    return START_STICKY
  }

  private fun applyMode(mode: PinchWakeMode) {
    when (mode) {
      PinchWakeMode.OFF -> {
        releaseWakeLock()
        unregisterSensors()
        stopSelfCleanly()
      }
      PinchWakeMode.SCREEN -> {
        releaseWakeLock()
        val pm = getSystemService(PowerManager::class.java)
        if (pm?.isInteractive == true) registerSensors() else unregisterSensors()
      }
      PinchWakeMode.ALWAYS -> {
        registerSensors()
        if (sensorsRegistered) acquireWakeLock() else releaseWakeLock()
      }
    }
  }

  private fun acquireWakeLock() {
    if (wakeLock?.isHeld == true) return
    val pm = getSystemService(PowerManager::class.java) ?: return
    wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "SakuraWatch:PinchSensor").apply {
      setReferenceCounted(false)
      acquire()
    }
  }

  private fun releaseWakeLock() {
    try {
      if (wakeLock?.isHeld == true) wakeLock?.release()
    } catch (_: Exception) {}
    wakeLock = null
  }

  private fun registerSensors() {
    if (sensorsRegistered) return
    val mgr = sensorManager ?: return
    val accel = linearAccel
    val gyro = gyroscope
    if (accel == null || gyro == null || !mgr.registerListener(this, gyro, 10_000) ||
        !mgr.registerListener(this, accel, 10_000)) {
      mgr.unregisterListener(this)
      Log.w("SakuraWatch", "Pinch sensors unavailable")
      stopSelfCleanly()
      return
    }
    val raw = getSharedPreferences(SakuraLinkClient.PREFS_NAME, MODE_PRIVATE).getString(PROFILE, null)
    detector = DoublePinchDetector(PinchProfile.decode(raw) ?: PinchProfile(), requireGyro = true) {
      if (!configuring && SakuraLinkClient.latestTelemetry.watchGestureEnabled) {
        SakuraGestureDispatcher.dispatchImuDoublePinch(applicationContext)
      }
    }
    sensorsRegistered = true
  }

  private fun unregisterSensors() {
    detector = null
    if (!sensorsRegistered) return
    sensorManager?.unregisterListener(this)
    sensorsRegistered = false
  }

  override fun onSensorChanged(event: SensorEvent) {
    val active = detector ?: return
    val ms = event.timestamp / 1_000_000L
    if (configuring || SystemClock.elapsedRealtime() - ms > 500L) {
      active.reset()
      return
    }
    val v = event.values
    when (event.sensor.type) {
      Sensor.TYPE_GYROSCOPE -> active.onGyro(v[0], v[1], v[2], ms)
      Sensor.TYPE_LINEAR_ACCELERATION -> active.onLinearAccel(v[0], v[1], v[2], ms)
    }
  }

  override fun onAccuracyChanged(sensor: Sensor?, accuracy: Int) = Unit
  override fun onBind(intent: Intent?): IBinder? = null

  override fun onDestroy() {
    unregisterSensors()
    releaseWakeLock()
    if (screenReceiverRegistered) {
      try {
        unregisterReceiver(screenReceiver)
      } catch (_: Exception) {}
      screenReceiverRegistered = false
    }
    super.onDestroy()
  }

  private fun stopSelfCleanly() {
    unregisterSensors()
    releaseWakeLock()
    try {
      stopForeground(STOP_FOREGROUND_REMOVE)
    } catch (_: Exception) {}
    stopSelf()
  }

  private fun ensureChannel() {
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
    val nm = getSystemService(NotificationManager::class.java) ?: return
    if (nm.getNotificationChannel(CHANNEL_ID) == null) {
      nm.createNotificationChannel(
        NotificationChannel(
          CHANNEL_ID,
          "Sakura Double Pinch",
          NotificationManager.IMPORTANCE_LOW
        ).apply {
          description = "IMU double pinch detector"
          setShowBadge(false)
          setSound(null, null)
          enableVibration(false)
        }
      )
    }
  }

  private fun startForegroundCompat() {
    val pi = PendingIntent.getActivity(
      this,
      4421,
      Intent(this, SakuraHomeActivity::class.java),
      PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
    )
    val notif = Notification.Builder(this, CHANNEL_ID)
      .setSmallIcon(R.drawable.ic_sakura_launcher)
      .setContentTitle("Sakura Pinch")
      .setContentText("Double pinch wake ready")
      .setOngoing(true)
      .setShowWhen(false)
      .setContentIntent(pi)
      .build()
    try {
      if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
        startForeground(NOTIFICATION_ID, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
      } else {
        startForeground(NOTIFICATION_ID, notif)
      }
    } catch (e: Exception) {
      Log.w("SakuraWatch", "Failed to promote pinch sensor service to foreground", e)
    }
  }

  companion object {
    private const val CHANNEL_ID = "sakura_pinch_sensor_v1"
    private const val NOTIFICATION_ID = 4421
    @Volatile var configuring = false
    const val PROFILE = "pinch_profile_v1"
    const val PREF_PINCH_MODE = "pinch_wake_mode_v2"
    const val ACTION_STOP = "ru.sakura.mobile.wear.PINCH_SENSOR_STOP"

    fun getMode(context: Context): PinchWakeMode {
      val prefs = context.getSharedPreferences(SakuraLinkClient.PREFS_NAME, MODE_PRIVATE)
      return PinchWakeMode.fromPref(prefs.getString(PREF_PINCH_MODE, null))
    }

    fun setMode(context: Context, mode: PinchWakeMode) {
      context.getSharedPreferences(SakuraLinkClient.PREFS_NAME, MODE_PRIVATE)
        .edit()
        .putString(PREF_PINCH_MODE, mode.prefValue)
        .apply()
      if (!configuring) sync(context)
    }

    fun sync(context: Context) {
      val intent = Intent(context, SakuraPinchSensorService::class.java)
      if (!configuring && SakuraLinkClient.latestTelemetry.watchGestureEnabled && getMode(context) != PinchWakeMode.OFF) {
        try {
          ContextCompat.startForegroundService(context, intent)
        } catch (_: Exception) {
          try {
            context.startService(intent)
          } catch (_: Exception) {}
        }
      } else {
        try {
          context.stopService(intent)
        } catch (_: Exception) {}
      }
    }
  }
}

class SakuraPinchBootReceiver : BroadcastReceiver() {
  override fun onReceive(context: Context, intent: Intent) {
    when (intent.action) {
      Intent.ACTION_BOOT_COMPLETED,
      Intent.ACTION_MY_PACKAGE_REPLACED -> {
        SakuraLinkService.start(context.applicationContext)
        SakuraPinchSensorService.sync(context.applicationContext)
      }
    }
  }
}
