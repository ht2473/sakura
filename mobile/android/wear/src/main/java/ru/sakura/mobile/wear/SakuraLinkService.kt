package ru.sakura.mobile.wear

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothDevice
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.ServiceInfo
import android.os.BatteryManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.util.Log
import androidx.core.content.ContextCompat

/**
 * Foreground service keeping SakuraLink Bluetooth RFCOMM connection, periodic watch_health
 * keepalive, RX watchdog, and short reconnect WakeLock alive between Watch 4 and A34.
 */
class SakuraLinkService : Service() {

  @Volatile
  private var running = false
  private var workerThread: Thread? = null
  private var healthThread: Thread? = null
  private val sleepLock = Object()
  private var receiverRegistered = false
  private var reconnectWakeLock: PowerManager.WakeLock? = null

  private val btReceiver = object : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
      when (intent.action) {
        BluetoothAdapter.ACTION_STATE_CHANGED -> {
          val state = intent.getIntExtra(BluetoothAdapter.EXTRA_STATE, BluetoothAdapter.ERROR)
          if (state == BluetoothAdapter.STATE_OFF || state == BluetoothAdapter.STATE_TURNING_OFF) {
            Log.i("SakuraLink", "Bluetooth turned off — dropping RFCOMM socket")
            SakuraLinkClient.onBluetoothDisabled()
          } else if (state == BluetoothAdapter.STATE_ON) {
            Log.i("SakuraLink", "Bluetooth turned on — waking RFCOMM reconnect worker")
            wakeWorker()
          }
        }
        BluetoothDevice.ACTION_ACL_CONNECTED -> wakeWorker()
      }
    }
  }

  @Volatile private var wakeupPending = false

  override fun onCreate() {
    super.onCreate()
    SakuraLinkClient.hydrateFromPrefs(applicationContext)
    ensureChannel()
    if (!startForegroundCompat()) {
      stopSelf()
      return
    }

    val filter = IntentFilter().apply {
      addAction(BluetoothAdapter.ACTION_STATE_CHANGED)
      addAction(BluetoothDevice.ACTION_ACL_CONNECTED)
    }
    ContextCompat.registerReceiver(this, btReceiver, filter, ContextCompat.RECEIVER_NOT_EXPORTED)
    receiverRegistered = true

    SakuraLinkClient.setReconnectWakeup { wakeWorker() }
    startWorker()
  }

  override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
    if (!startForegroundCompat()) {
      stopSelf()
      return START_NOT_STICKY
    }
    if (intent?.action == ACTION_RECONNECT) {
      wakeWorker()
    }
    if (!running) startWorker()
    return START_STICKY
  }

  override fun onBind(intent: Intent?): IBinder? = null

  override fun onDestroy() {
    running = false
    SakuraLinkClient.setReconnectWakeup(null)
    wakeWorker()
    workerThread?.interrupt()
    workerThread = null
    healthThread?.interrupt()
    healthThread = null
    releaseReconnectWakeLock()
    if (receiverRegistered) {
      try {
        unregisterReceiver(btReceiver)
      } catch (_: Exception) {}
      receiverRegistered = false
    }
    super.onDestroy()
  }

  private fun wakeWorker() {
    synchronized(sleepLock) {
      wakeupPending = true
      sleepLock.notifyAll()
    }
  }

  private fun acquireReconnectWakeLock() {
    try {
      val pm = getSystemService(PowerManager::class.java) ?: return
      val wl = reconnectWakeLock ?: pm.newWakeLock(
        PowerManager.PARTIAL_WAKE_LOCK,
        "SakuraWatch:RfcommReconnect"
      ).apply {
        setReferenceCounted(false)
        reconnectWakeLock = this
      }
      wl.acquire(10_000L)
    } catch (_: Exception) {}
  }

  private fun releaseReconnectWakeLock() {
    try {
      if (reconnectWakeLock?.isHeld == true) reconnectWakeLock?.release()
    } catch (_: Exception) {}
  }

  private fun startWorker() {
    if (running) return
    running = true
    val t = Thread({
      SakuraLinkClient.connectAndPump(
        context = applicationContext,
        shouldKeepRunning = { running },
        onSleepWait = { ms ->
          synchronized(sleepLock) {
            if (wakeupPending) {
              wakeupPending = false
              return@connectAndPump
            }
            try {
              sleepLock.wait(ms)
            } catch (_: InterruptedException) {}
            wakeupPending = false
          }
        },
        onAcquireReconnectWakeLock = { acquireReconnectWakeLock() },
        onReleaseReconnectWakeLock = { releaseReconnectWakeLock() }
      )
    }, "SakuraLinkClientThread")
    t.isDaemon = true
    workerThread = t
    t.start()

    // Background keepalive + watch_health + RX watchdog (runs even when Activity is paused)
    val h = Thread({
      while (running) {
        try {
          Thread.sleep(20_000L)
        } catch (_: InterruptedException) {
          break
        }
        if (!running) break
        try {
          val bm = getSystemService(BatteryManager::class.java)
          val pct = bm?.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY) ?: -1
          if (pct in 0..100) {
            SakuraLinkClient.updateLocalSensors(watchBattery = pct)
          }
        } catch (_: Exception) {}
        SakuraLinkClient.checkRxWatchdog()
        if (SakuraLinkClient.isConnected) {
          SakuraLinkClient.sendHealthPing()
        }
      }
    }, "SakuraLinkHealthLoop")
    h.isDaemon = true
    healthThread = h
    h.start()
  }

  private fun ensureChannel() {
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
    val nm = getSystemService(NotificationManager::class.java) ?: return
    if (nm.getNotificationChannel(CHANNEL_ID) == null) {
      nm.createNotificationChannel(
        NotificationChannel(
          CHANNEL_ID,
          "SakuraLink Bluetooth",
          NotificationManager.IMPORTANCE_LOW
        ).apply {
          description = "Direct RFCOMM link to Galaxy A34 without Wi-Fi"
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
      4430,
      Intent(this, SakuraHomeActivity::class.java),
      PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
    )
    val notif = Notification.Builder(this, CHANNEL_ID)
      .setSmallIcon(R.drawable.ic_sakura_launcher)
      .setContentTitle("SakuraLink")
      .setContentText("Bluetooth RFCOMM link active")
      .setOngoing(true)
      .setShowWhen(false)
      .setContentIntent(pi)
      .build()
    return try {
      if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
        startForeground(NOTIFICATION_ID, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE)
      } else {
        startForeground(NOTIFICATION_ID, notif)
      }
      true
    } catch (e: Exception) {
      Log.w("SakuraLink", "Foreground promotion failed — stopping service: ${e.message}")
      false
    }
  }

  companion object {
    private const val CHANNEL_ID = "sakura_link_rfcomm_v2"
    private const val NOTIFICATION_ID = 4430
    const val ACTION_RECONNECT = "ru.sakura.mobile.wear.LINK_RECONNECT"

    fun start(context: Context) {
      val intent = Intent(context, SakuraLinkService::class.java)
      try {
        ContextCompat.startForegroundService(context, intent)
      } catch (_: Exception) {
        try {
          context.startService(intent)
        } catch (_: Exception) {}
      }
    }
  }
}
