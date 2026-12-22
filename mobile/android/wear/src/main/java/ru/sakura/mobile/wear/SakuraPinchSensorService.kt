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
import android.os.BatteryManager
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
      entries.firstOrNull { it.prefValue == raw } ?: ALWAYS
  }
}

class SakuraPinchSensorService : Service(), SensorEventListener {
  private var sensorManager: SensorManager? = null
  private var linearAccel: Sensor? = null
  private var gyroscope: Sensor? = null
  private var offbodySensor: Sensor? = null
  private var offbodyRegistered = false
  private var onBody = true
  private var isCharging = false
  private var wakeLock: PowerManager.WakeLock? = null
  private var sensorsRegistered = false
  private var stateReceiverRegistered = false

  private var detector: DoublePinchDetector? = null
  private var useMl = true
  private val mlWs = PinchMlModel.Workspace()
  private val mlAx = FloatArray(PinchMlModel.WINDOW_SIZE)
  private val mlAy = FloatArray(PinchMlModel.WINDOW_SIZE)
  private val mlAz = FloatArray(PinchMlModel.WINDOW_SIZE)
  private val mlGx = FloatArray(PinchMlModel.WINDOW_SIZE)
  private val mlGy = FloatArray(PinchMlModel.WINDOW_SIZE)
  private val mlGz = FloatArray(PinchMlModel.WINDOW_SIZE)
  private var lastGx = 0f
  private var lastGy = 0f
  private var lastGz = 0f
  private var mlHead = 0
  private var mlCount = 0
  private var mlStep = 0
  private var mlStreak = 0
  private var mlLastFireMs = 0L
  private var mlLastLogMs = 0L
  private var gyroMuteUntilMs = 0L
  private var mlThreshold = DEFAULT_ML_THRESHOLD
  private val eventLogger = java.util.concurrent.Executors.newSingleThreadExecutor { r ->
    Thread(r, "SakuraPinchLog").apply { isDaemon = true }
  }

  private fun resetMlBuffer() {
    mlHead = 0
    mlCount = 0
    mlStep = 0
    mlStreak = 0
  }

  private fun snapshotAndLogEvent(tsMs: Long, prob: Float, thr: Float) {
    val n = PinchMlModel.WINDOW_SIZE
    val sb = StringBuilder(n * 42)
    val evId = System.currentTimeMillis()
    for (i in 0 until n) {
      var idx = mlHead + i
      if (idx >= n) idx -= n
      sb.append(evId).append(',').append(tsMs).append(',')
        .append("%.3f".format(java.util.Locale.US, prob)).append(',')
        .append("%.2f".format(java.util.Locale.US, thr)).append(',')
        .append("%.3f".format(java.util.Locale.US, mlAx[idx])).append(',')
        .append("%.3f".format(java.util.Locale.US, mlAy[idx])).append(',')
        .append("%.3f".format(java.util.Locale.US, mlAz[idx])).append(',')
        .append("%.3f".format(java.util.Locale.US, mlGx[idx])).append(',')
        .append("%.3f".format(java.util.Locale.US, mlGy[idx])).append(',')
        .append("%.3f".format(java.util.Locale.US, mlGz[idx])).append('\n')
    }
    val payload = sb.toString()
    val ctx = applicationContext
    eventLogger.execute {
      try {
        val dir = ctx.getExternalFilesDir(null) ?: ctx.filesDir
        if (!dir.exists()) dir.mkdirs()
        val f = java.io.File(dir, EVENTS_LOG_FILE)
        if (f.exists() && f.length() > EVENTS_LOG_MAX_BYTES) return@execute
        val header = if (!f.exists() || f.length() == 0L) "event_id,ts_ms,prob,thr,ax,ay,az,gx,gy,gz\n" else ""
        f.appendText(header + payload)
      } catch (_: Exception) {}
    }
  }

  private val stateReceiver = object : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
      when (intent.action) {
        Intent.ACTION_POWER_CONNECTED -> {
          isCharging = true
          evaluateState()
        }
        Intent.ACTION_POWER_DISCONNECTED -> {
          isCharging = false
          evaluateState()
        }
        Intent.ACTION_SCREEN_ON,
        Intent.ACTION_SCREEN_OFF -> evaluateState()
      }
    }
  }

  private var sensorThread: android.os.HandlerThread? = null
  private var sensorHandler: android.os.Handler? = null

  override fun onCreate() {
    super.onCreate()
    SakuraLinkClient.hydrateFromPrefs(applicationContext)
    ensureChannel()
    sensorManager = getSystemService(SensorManager::class.java)
    linearAccel = sensorManager?.getDefaultSensor(Sensor.TYPE_LINEAR_ACCELERATION)
    gyroscope = sensorManager?.getDefaultSensor(Sensor.TYPE_GYROSCOPE)
    offbodySensor = sensorManager?.getDefaultSensor(Sensor.TYPE_LOW_LATENCY_OFFBODY_DETECT)
    isCharging = readIsCharging()
    registerOffbodySensor()
    val filter = IntentFilter().apply {
      addAction(Intent.ACTION_SCREEN_ON)
      addAction(Intent.ACTION_SCREEN_OFF)
      addAction(Intent.ACTION_POWER_CONNECTED)
      addAction(Intent.ACTION_POWER_DISCONNECTED)
    }
    ContextCompat.registerReceiver(this, stateReceiver, filter, ContextCompat.RECEIVER_NOT_EXPORTED)
    stateReceiverRegistered = true
  }

  override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
    if (!startForegroundCompat()) {
      stopSelfCleanly()
      return START_NOT_STICKY
    }
    isCharging = readIsCharging()
    val mode = getMode(this)
    val gestureEnabled = SakuraLinkClient.latestTelemetry.watchGestureEnabled
    Log.i("SakuraWatch", "PinchService start: mode=$mode gesture=$gestureEnabled configuring=$configuring onBody=$onBody charging=$isCharging action=${intent?.action}")
    if (configuring || !gestureEnabled || intent?.action == ACTION_STOP || mode == PinchWakeMode.OFF) {
      runtimeStatus = if (configuring) "CONFIGURING" else if (!gestureEnabled) "DISABLED" else "OFF"
      stopSelfCleanly()
      return START_NOT_STICKY
    }
    registerOffbodySensor()
    applyMode(mode)
    return START_STICKY
  }

  private fun readIsCharging(): Boolean {
    return try {
      val bm = getSystemService(BatteryManager::class.java)
      if (bm != null && bm.isCharging) return true
      val sticky = registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
      val status = sticky?.getIntExtra(BatteryManager.EXTRA_STATUS, -1) ?: -1
      val plugged = sticky?.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) ?: 0
      status == BatteryManager.BATTERY_STATUS_CHARGING || plugged != 0
    } catch (_: Exception) {
      false
    }
  }

  private fun registerOffbodySensor() {
    if (offbodyRegistered) return
    val mgr = sensorManager ?: return
    val s = offbodySensor ?: return
    if (mgr.registerListener(this, s, SensorManager.SENSOR_DELAY_NORMAL)) {
      offbodyRegistered = true
    }
  }

  private fun unregisterOffbodySensor() {
    if (!offbodyRegistered) return
    val mgr = sensorManager ?: return
    offbodySensor?.let { mgr.unregisterListener(this, it) }
    offbodyRegistered = false
  }

  private fun evaluateState() {
    if (configuring || !SakuraLinkClient.latestTelemetry.watchGestureEnabled) {
      runtimeStatus = if (configuring) "CONFIGURING" else "DISABLED"
      releaseWakeLock()
      unregisterSensors()
      return
    }
    applyMode(getMode(this))
  }

  private fun applyMode(mode: PinchWakeMode) {
    when (mode) {
      PinchWakeMode.OFF -> {
        runtimeStatus = "OFF"
        releaseWakeLock()
        unregisterSensors()
        stopSelfCleanly()
      }
      PinchWakeMode.SCREEN -> {
        releaseWakeLock()
        val pm = getSystemService(PowerManager::class.java)
        val shouldListen = pm?.isInteractive == true && onBody && !isCharging
        runtimeStatus = when {
          isCharging -> "CHARGING"
          !onBody -> "OFF_WRIST"
          pm?.isInteractive != true -> "SCREEN_OFF"
          else -> "ACTIVE"
        }
        if (shouldListen) registerSensors() else unregisterSensors()
      }
      PinchWakeMode.ALWAYS -> {
        val shouldListen = onBody && !isCharging
        if (shouldListen) {
          registerSensors()
          if (sensorsRegistered) {
            runtimeStatus = "ACTIVE"
            acquireWakeLock()
          } else {
            runtimeStatus = "UNAVAILABLE"
            releaseWakeLock()
          }
        } else {
          runtimeStatus = if (isCharging) "CHARGING" else "OFF_WRIST"
          Log.i("SakuraWatch", "Pinch IMU paused (status=$runtimeStatus, onBody=$onBody, charging=$isCharging)")
          releaseWakeLock()
          unregisterSensors()
        }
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
    val ht = sensorThread ?: android.os.HandlerThread("SakuraPinchImu").apply {
      start()
      sensorThread = this
      sensorHandler = android.os.Handler(looper)
    }
    val handler = sensorHandler ?: android.os.Handler(ht.looper).also { sensorHandler = it }
    if (accel == null || gyro == null ||
        !mgr.registerListener(this, gyro, 10_000, handler) ||
        !mgr.registerListener(this, accel, 10_000, handler)) {
      accel?.let { mgr.unregisterListener(this, it) }
      gyro?.let { mgr.unregisterListener(this, it) }
      Log.w("SakuraWatch", "Pinch sensors unavailable")
      stopSelfCleanly()
      return
    }
    val prefs = getSharedPreferences(SakuraLinkClient.PREFS_NAME, MODE_PRIVATE)
    useMl = isMlEnabled(this)
    mlThreshold = getMlThreshold(this)
    resetMlBuffer()
    gyroMuteUntilMs = 0L
    if (useMl) {
      Log.i("SakuraPinch", "Detector active: ML thr=$mlThreshold gyroLock=$GYRO_LOCKOUT_RAD_S win=${PinchMlModel.WINDOW_SIZE}")
      detector = null
    } else {
      val raw = prefs.getString(PROFILE, null)
      val profile = PinchProfile.decode(raw) ?: PinchProfile()
      Log.i("SakuraPinch", "Detector active: classic custom=${raw != null} $profile")
      detector = DoublePinchDetector(
        profile = profile,
        requireGyro = true,
        preQuietMs = 260L,
        isolationMs = 280L,
        logger = { msg ->
          if (msg.startsWith("Double pinch") || msg.startsWith("Burst cancel") || msg.startsWith("Peak")) {
            Log.i("SakuraPinch", msg)
          }
        }
      ) {
        if (!configuring && onBody && !isCharging && SakuraLinkClient.latestTelemetry.watchGestureEnabled) {
          SakuraGestureDispatcher.dispatchImuDoublePinch(applicationContext)
        }
      }
    }
    sensorsRegistered = true
  }

  private fun unregisterSensors() {
    detector = null
    resetMlBuffer()
    if (!sensorsRegistered) return
    val mgr = sensorManager
    linearAccel?.let { mgr?.unregisterListener(this, it) }
    gyroscope?.let { mgr?.unregisterListener(this, it) }
    sensorsRegistered = false
    sensorThread?.quitSafely()
    sensorThread = null
    sensorHandler = null
  }

  override fun onSensorChanged(event: SensorEvent) {
    if (event.sensor.type == Sensor.TYPE_LOW_LATENCY_OFFBODY_DETECT) {
      val nowOnBody = (event.values.firstOrNull() ?: 1f) > 0.5f
      if (nowOnBody != onBody) {
        onBody = nowOnBody
        Log.i("SakuraWatch", "Offbody state changed: onBody=$onBody")
        evaluateState()
      }
      return
    }
    val ms = event.timestamp / 1_000_000L
    val nowMs = SystemClock.elapsedRealtime()
    if (configuring || !onBody || isCharging || nowMs - ms > 500L || nowMs < SakuraGestureDispatcher.hapticMuteUntilMs) {
      detector?.reset()
      resetMlBuffer()
      return
    }
    val v = event.values
    if (useMl) {
      when (event.sensor.type) {
        Sensor.TYPE_GYROSCOPE -> {
          lastGx = v[0]; lastGy = v[1]; lastGz = v[2]
          val gSq = v[0] * v[0] + v[1] * v[1] + v[2] * v[2]
          if (gSq > GYRO_LOCKOUT_SQ) {
            gyroMuteUntilMs = nowMs + GYRO_LOCKOUT_MS
            resetMlBuffer()
          }
        }
        Sensor.TYPE_LINEAR_ACCELERATION -> {
          if (nowMs < gyroMuteUntilMs) {
            resetMlBuffer()
            return
          }
          mlAx[mlHead] = v[0]; mlAy[mlHead] = v[1]; mlAz[mlHead] = v[2]
          mlGx[mlHead] = lastGx; mlGy[mlHead] = lastGy; mlGz[mlHead] = lastGz
          mlHead++
          if (mlHead >= PinchMlModel.WINDOW_SIZE) mlHead = 0
          if (mlCount < PinchMlModel.WINDOW_SIZE) {
            mlCount++
            return
          }
          mlStep++
          if (mlStep < 3) return
          mlStep = 0
          val prob = PinchMlModel.predict(mlAx, mlAy, mlAz, mlGx, mlGy, mlGz, mlHead, mlWs)
          if (prob >= mlThreshold) {
            mlStreak++
          } else {
            mlStreak = 0
          }
          if (mlStreak >= 2 && ms - mlLastFireMs >= 1200L) {
            mlLastFireMs = ms
            mlStreak = 0
            Log.i("SakuraPinch", "ML DOUBLE PINCH prob=${"%.3f".format(prob)} thr=$mlThreshold a=(${"%.1f".format(v[0])},${"%.1f".format(v[1])},${"%.1f".format(v[2])}) g=(${"%.2f".format(lastGx)},${"%.2f".format(lastGy)},${"%.2f".format(lastGz)})")
            snapshotAndLogEvent(System.currentTimeMillis(), prob, mlThreshold)
            if (SakuraLinkClient.latestTelemetry.watchGestureEnabled) {
              SakuraGestureDispatcher.dispatchImuDoublePinch(applicationContext)
            }
          } else if (prob >= 0.40f && ms - mlLastLogMs >= 500L) {
            mlLastLogMs = ms
            Log.i("SakuraPinch", "ML cand prob=${"%.3f".format(prob)} thr=$mlThreshold streak=$mlStreak g=(${"%.2f".format(lastGx)},${"%.2f".format(lastGy)},${"%.2f".format(lastGz)})")
          }
        }
      }
      return
    }
    val active = detector ?: return
    when (event.sensor.type) {
      Sensor.TYPE_GYROSCOPE -> active.onGyro(v[0], v[1], v[2], ms)
      Sensor.TYPE_LINEAR_ACCELERATION -> active.onLinearAccel(v[0], v[1], v[2], ms)
    }
  }

  override fun onAccuracyChanged(sensor: Sensor?, accuracy: Int) = Unit
  override fun onBind(intent: Intent?): IBinder? = null

  override fun onDestroy() {
    unregisterSensors()
    unregisterOffbodySensor()
    releaseWakeLock()
    eventLogger.shutdown()
    if (stateReceiverRegistered) {
      try {
        unregisterReceiver(stateReceiver)
      } catch (_: Exception) {}
      stateReceiverRegistered = false
    }
    super.onDestroy()
  }

  private fun stopSelfCleanly() {
    unregisterSensors()
    unregisterOffbodySensor()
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

  private fun startForegroundCompat(): Boolean {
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
    return try {
      if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
        startForeground(NOTIFICATION_ID, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
      } else {
        startForeground(NOTIFICATION_ID, notif)
      }
      true
    } catch (e: Exception) {
      Log.w("SakuraWatch", "Failed to promote pinch sensor service to foreground", e)
      false
    }
  }

  companion object {
    private const val CHANNEL_ID = "sakura_pinch_sensor_v1"
    private const val NOTIFICATION_ID = 4421
    @Volatile var configuring = false
    @Volatile var runtimeStatus: String = "IDLE"
      private set
    const val PROFILE = "pinch_profile_v1"
    const val PREF_PINCH_MODE = "pinch_wake_mode_v2"
    const val PREF_ML_ENABLED = "pinch_ml_enabled_v1"
    const val PREF_ML_THRESHOLD = "pinch_ml_thr_v1"
    const val DEFAULT_ML_THRESHOLD = 0.88f
    private const val GYRO_LOCKOUT_RAD_S = 2.8f
    private const val GYRO_LOCKOUT_SQ = GYRO_LOCKOUT_RAD_S * GYRO_LOCKOUT_RAD_S
    private const val GYRO_LOCKOUT_MS = 700L
    const val EVENTS_LOG_FILE = "pinch_events.csv"
    private const val EVENTS_LOG_MAX_BYTES = 500_000L
    val THRESHOLD_PRESETS = floatArrayOf(0.78f, 0.88f, 0.94f)
    const val ACTION_STOP = "ru.sakura.mobile.wear.PINCH_SENSOR_STOP"

    fun getMlThreshold(context: Context): Float =
      context.getSharedPreferences(SakuraLinkClient.PREFS_NAME, MODE_PRIVATE)
        .getFloat(PREF_ML_THRESHOLD, DEFAULT_ML_THRESHOLD)

    fun setMlThreshold(context: Context, threshold: Float) {
      context.getSharedPreferences(SakuraLinkClient.PREFS_NAME, MODE_PRIVATE)
        .edit()
        .putFloat(PREF_ML_THRESHOLD, threshold)
        .apply()
      if (!configuring) sync(context)
    }

    fun nextMlThreshold(current: Float): Float = when {
      current < 0.83f -> 0.88f
      current < 0.91f -> 0.94f
      else -> 0.78f
    }

    fun thresholdLabel(thr: Float): String = when {
      thr < 0.83f -> "Мягкий (0.78)"
      thr < 0.91f -> "Средний (0.88)"
      else -> "Строгий (0.94)"
    }

    fun isMlEnabled(context: Context): Boolean =
      context.getSharedPreferences(SakuraLinkClient.PREFS_NAME, MODE_PRIVATE)
        .getBoolean(PREF_ML_ENABLED, true)

    fun setMlEnabled(context: Context, enabled: Boolean) {
      context.getSharedPreferences(SakuraLinkClient.PREFS_NAME, MODE_PRIVATE)
        .edit()
        .putBoolean(PREF_ML_ENABLED, enabled)
        .apply()
      if (!configuring) sync(context)
    }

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
      val mode = getMode(context)
      val gesture = SakuraLinkClient.latestTelemetry.watchGestureEnabled
      Log.i("SakuraWatch", "sync(): mode=$mode gesture=$gesture configuring=$configuring")
      if (!configuring && gesture && mode != PinchWakeMode.OFF) {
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
