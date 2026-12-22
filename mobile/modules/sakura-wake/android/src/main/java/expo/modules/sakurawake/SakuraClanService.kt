package expo.modules.sakurawake

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.net.Uri
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat

/**
 * Always-on background ForegroundService keeping A34's SakuraLink Bluetooth RFCOMM server
 * and native Kotlin VPS WebSocket/Noise transport alive 24/7 on Samsung One UI (Android 14/15).
 *
 * Uses connectedDevice|specialUse (no 6-hour Android 15 dataSync cap), IMPORTANCE_LOW silent
 * notification, timed PARTIAL_WAKE_LOCK during command/TTS execution, and safe onTimeout().
 */
class SakuraClanService : Service() {
  override fun onCreate() {
    super.onCreate()
    isServiceRunning = true
    setUserStopped(applicationContext, false)
    ensureChannel()
    ensureForeground()
    SakuraLinkServer.start(applicationContext)
    SakuraNativeTransport.start(applicationContext)
  }

  override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
    if (intent?.action == ACTION_STOP) {
      Log.i(TAG, "Explicit ACTION_STOP received — stopping SakuraClanService")
      setUserStopped(applicationContext, true)
      SakuraLinkServer.stop()
      SakuraNativeTransport.stop()
      SakuraTtsPlayer.stop()
      releaseAllWakeLocks()
      isServiceRunning = false
      try {
        stopForeground(STOP_FOREGROUND_REMOVE)
      } catch (_: Exception) {}
      stopSelf()
      return START_NOT_STICKY
    }
    isServiceRunning = true
    setUserStopped(applicationContext, false)
    ensureForeground()
    SakuraLinkServer.start(applicationContext)
    SakuraNativeTransport.start(applicationContext)
    return START_STICKY
  }

  override fun onTimeout(startId: Int, fgsType: Int) {
    Log.w(TAG, "Foreground service timeout callback (startId=$startId, fgsType=$fgsType) — gracefully stopping")
    releaseAllWakeLocks()
    isServiceRunning = false
    try {
      stopForeground(STOP_FOREGROUND_DETACH)
    } catch (_: Exception) {}
    stopSelf(startId)
  }

  override fun onDestroy() {
    isServiceRunning = false
    SakuraLinkServer.stop()
    SakuraNativeTransport.stop()
    releaseAllWakeLocks()
    super.onDestroy()
  }

  override fun onBind(intent: Intent?): IBinder? = null

  private fun ensureChannel() {
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
    val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
    if (nm.getNotificationChannel(CHANNEL_ID) == null) {
      nm.createNotificationChannel(
        NotificationChannel(
          CHANNEL_ID,
          "Связь с часами и Сакурой (24/7)",
          NotificationManager.IMPORTANCE_LOW
        ).apply {
          description = "Поддерживает прямой Bluetooth-канал с Galaxy Watch 4 и связь с сервером Сакуры"
          setShowBadge(false)
          enableVibration(false)
          setSound(null, null)
        }
      )
    }
  }

  private fun ensureForeground() {
    val openIntent = Intent(Intent.ACTION_VIEW, Uri.parse("sakura:///(tabs)")).apply {
      setPackage(packageName)
      addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP)
    }
    val pi = PendingIntent.getActivity(
      this,
      4410,
      openIntent,
      PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
    )
    val notif = NotificationCompat.Builder(this, CHANNEL_ID)
      .setSmallIcon(R.drawable.ic_sakura_notif)
      .setContentTitle("SakuraLink Core · 24/7")
      .setContentText("Канал с часами и защищённая связь с Сакурой активны")
      .setPriority(NotificationCompat.PRIORITY_LOW)
      .setCategory(NotificationCompat.CATEGORY_SERVICE)
      .setOngoing(true)
      .setSilent(true)
      .setShowWhen(false)
      .setContentIntent(pi)
      .build()

    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
      val hasBt = ContextCompat.checkSelfPermission(this, Manifest.permission.BLUETOOTH_CONNECT) ==
        PackageManager.PERMISSION_GRANTED
      val fgsType = if (hasBt) {
        ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE or ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE
      } else {
        ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE
      }
      try {
        startForeground(NOTIFICATION_ID, notif, fgsType)
        return
      } catch (e: Exception) {
        Log.w(TAG, "startForeground(type=$fgsType) failed, retrying with SPECIAL_USE only: ${e.message}")
      }
      try {
        startForeground(NOTIFICATION_ID, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
        return
      } catch (e: Exception) {
        Log.w(TAG, "startForeground(SPECIAL_USE) failed: ${e.message}")
      }
    } else if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
      try {
        startForeground(NOTIFICATION_ID, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE)
        return
      } catch (_: Exception) {}
    }
    try {
      startForeground(NOTIFICATION_ID, notif)
    } catch (e: Exception) {
      Log.w(TAG, "Fallback startForeground failed: ${e.message}")
    }
  }

  companion object {
    private const val TAG = "SakuraClan"
    private const val CHANNEL_ID = "sakura_clan_bg_v2"
    private const val NOTIFICATION_ID = 4402
    private const val PREFS_NAME = "sakura_clan_service_prefs"
    private const val KEY_USER_STOPPED = "user_stopped"
    const val ACTION_STOP = "expo.modules.sakurawake.CLAN_STOP"

    @Volatile
    var isServiceRunning: Boolean = false
      private set

    private val wakeLockGuard = Any()
    private var sharedWakeLock: PowerManager.WakeLock? = null

    fun isUserStopped(context: Context): Boolean =
      context.applicationContext
        .getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        .getBoolean(KEY_USER_STOPPED, false)

    fun setUserStopped(context: Context, stopped: Boolean) {
      context.applicationContext
        .getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        .edit()
        .putBoolean(KEY_USER_STOPPED, stopped)
        .apply()
    }

    private val wakeLockLeases = HashMap<String, Long>()

    /**
     * Acquires a timed, keyed PARTIAL_WAKE_LOCK so Samsung One UI / Doze does not suspend CPU
     * mid-command, mid-handshake, or mid-TTS playback. Overlapping operations cannot shorten
     * or prematurely release another operation's lease.
     */
    fun acquireProcessingWakeLock(context: Context, reason: String, timeoutMs: Long = 45_000L) {
      synchronized(wakeLockGuard) {
        try {
          val pm = context.applicationContext.getSystemService(PowerManager::class.java) ?: return
          val wl = sharedWakeLock ?: pm.newWakeLock(
            PowerManager.PARTIAL_WAKE_LOCK,
            "SakuraMobile:ClanCommand"
          ).apply {
            setReferenceCounted(false)
            sharedWakeLock = this
          }
          val now = android.os.SystemClock.elapsedRealtime()
          val safeTimeout = timeoutMs.coerceIn(5_000L, 90_000L)
          wakeLockLeases[reason] = now + safeTimeout
          wakeLockLeases.entries.removeAll { it.value <= now }
          val maxRemaining = wakeLockLeases.values.maxOfOrNull { it - now } ?: safeTimeout
          wl.acquire(maxRemaining.coerceIn(5_000L, 90_000L))
          Log.d(TAG, "Acquired PARTIAL_WAKE_LOCK ($reason, ${safeTimeout}ms, active=${wakeLockLeases.size})")
        } catch (e: Exception) {
          Log.w(TAG, "Failed to acquire WakeLock ($reason): ${e.message}")
        }
      }
    }

    fun releaseProcessingWakeLock(reason: String = "done") {
      synchronized(wakeLockGuard) {
        try {
          val now = android.os.SystemClock.elapsedRealtime()
          wakeLockLeases.remove(reason)
          wakeLockLeases.entries.removeAll { it.value <= now }
          val maxRemaining = wakeLockLeases.values.maxOfOrNull { it - now }
          if (maxRemaining == null) {
            if (sharedWakeLock?.isHeld == true) {
              sharedWakeLock?.release()
              Log.d(TAG, "Released PARTIAL_WAKE_LOCK ($reason)")
            }
          } else if (sharedWakeLock?.isHeld == true) {
            sharedWakeLock?.acquire(maxRemaining.coerceIn(1_000L, 90_000L))
          }
        } catch (_: Exception) {}
      }
    }

    private fun releaseAllWakeLocks() {
      synchronized(wakeLockGuard) {
        wakeLockLeases.clear()
        try {
          if (sharedWakeLock?.isHeld == true) {
            sharedWakeLock?.release()
          }
        } catch (_: Exception) {}
        sharedWakeLock = null
      }
    }

    fun start(context: Context) {
      val appCtx = context.applicationContext
      setUserStopped(appCtx, false)
      val intent = Intent(appCtx, SakuraClanService::class.java)
      try {
        ContextCompat.startForegroundService(appCtx, intent)
      } catch (_: Exception) {
        try {
          appCtx.startService(intent)
        } catch (_: Exception) {}
      }
    }

    fun stop(context: Context) {
      val appCtx = context.applicationContext
      setUserStopped(appCtx, true)
      val intent = Intent(appCtx, SakuraClanService::class.java).apply {
        action = ACTION_STOP
      }
      try {
        appCtx.startService(intent)
      } catch (_: Exception) {
        try {
          appCtx.stopService(Intent(appCtx, SakuraClanService::class.java))
        } catch (_: Exception) {}
      }
    }
  }
}
