package expo.modules.sakurawake

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.os.BatteryManager
import android.os.Build
import android.os.SystemClock
import android.util.Log
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import kotlin.random.Random

/**
 * Native Kotlin 24/7 WebSocket + Noise IK (securechannel/1) transport living inside SakuraClanService.
 *
 * - Runs completely independent of React Native JS runtime (survives Doze, screen off, Activity destroy,
 *   START_STICKY restart, and BOOT_COMPLETED).
 * - Uses OkHttp pingInterval(20s) + Noise InnerType.PING watchdog (35s RX timeout) +
 *   ConnectivityManager.NetworkCallback to kill half-open zombie sockets instantly on Wi-Fi <-> 4G/5G switch.
 * - Shares a single VPS session with foreground JS. Only command ownership changes.
 */
object SakuraNativeTransport {
  private const val TAG = "SakuraNativeWS"
  private const val PREFS_NAME = "sakura_native_transport_v1"

  private const val KEY_URL = "url"
  private const val KEY_TOKEN = "token"
  private const val KEY_DEVICE_ID = "device_id"
  private const val KEY_DEVICE_PRIV = "device_priv_b64"
  private const val KEY_SERVER_PUB = "server_pub_b64"
  private const val KEY_VOICE_REPLIES = "voice_replies"
  private const val KEY_TTS_SPEED = "tts_speed"
  private const val KEY_NOTIFICATIONS = "notifications"
  private const val KEY_DIRECT_CALLS = "direct_calls"
  private const val KEY_TELEMETRY = "telemetry_enabled"
  private const val KEY_WATCH_GESTURE = "watch_gesture"
  private const val KEY_MIC_ROUTING = "mic_routing"

  private const val INITIAL_BACKOFF_MS = 1_500L
  private const val MAX_BACKOFF_MS = 20_000L
  private const val RX_IDLE_LIMIT_MS = 45_000L

  data class TransportConfig(
    val url: String = "",
    val token: String = "",
    val deviceId: String = "phone",
    val devicePrivB64: String? = null,
    val serverPubB64: String? = null,
    val voiceRepliesEnabled: Boolean = true,
    val ttsSpeed: Float = 1.0f,
    val notificationsEnabled: Boolean = true,
    val directCallsEnabled: Boolean = false,
    val watchGestureEnabled: Boolean = true,
    val telemetryEnabled: Boolean = true,
    val micRoutingMode: String = "auto"
  ) {
    val hasNoiseKeys: Boolean
      get() = !devicePrivB64.isNullOrBlank() && !serverPubB64.isNullOrBlank()
    val canConnect: Boolean
      get() = url.isNotBlank() && (hasNoiseKeys || token.isNotBlank())
  }

  private val scheduler: ScheduledExecutorService = Executors.newSingleThreadScheduledExecutor { r ->
    Thread(r, "SakuraNativeTransport").apply { isDaemon = true }
  }
  private val commandExecutor = Executors.newCachedThreadPool { r ->
    Thread(r, "SakuraNativeCmd").apply { isDaemon = true }
  }

  private val okHttp: OkHttpClient = OkHttpClient.Builder()
    .connectTimeout(10, TimeUnit.SECONDS)
    .readTimeout(0, TimeUnit.SECONDS)
    .writeTimeout(15, TimeUnit.SECONDS)
    .retryOnConnectionFailure(true)
    .build()

  private val connGen = AtomicInteger(0)
  // Invalidate even a request already opened in an Activity when permissions or identity change.
  private var phoneSessionId = 0
  private val reqSeq = AtomicInteger(0)
  private val stateLock = Any()

  @Volatile
  private var appContext: Context? = null

  @Volatile
  private var started = false

  @Volatile
  private var intentionalDisconnect = false

  @Volatile
  private var jsForegroundActive = false

  @Volatile
  private var config: TransportConfig = TransportConfig()

  @Volatile
  private var activeWs: WebSocket? = null

  @Volatile
  private var activeChannel: SakuraSecureChannel? = null

  @Volatile
  private var activeHandshake: NoiseIKInitiator? = null

  @Volatile
  var isConnected: Boolean = false
    private set

  @Volatile
  var isRegistered: Boolean = false
    private set

  @Volatile
  private var linkStateStr: String = "disconnected"

  @Volatile
  private var lastReason: String? = null

  @Volatile
  private var lastMasterFlag: Boolean? = null

  @Volatile
  private var lastRxElapsedMs: Long = 0L

  @Volatile
  private var lastLatencyMs: Int? = null

  @Volatile
  private var registerSentAtMs: Long = 0L

  // Single Native Transport bidirectional callbacks into React Native JS (SakuraWakeModule)
  @Volatile
  var onMessageForJs: ((String) -> Unit)? = null

  @Volatile
  var onConnectionStateForJs: ((Map<String, Any?>) -> Unit)? = null

  @Volatile
  var onServerKeyRotatedForJs: ((String) -> Unit)? = null

  @Volatile
  var onDeviceIdAssignedForJs: ((String) -> Unit)? = null

  private var reconnectDelayMs = INITIAL_BACKOFF_MS
  private var reconnectFuture: ScheduledFuture<*>? = null
  private var heartbeatFuture: ScheduledFuture<*>? = null
  private var telemetryPingCounter = 0

  private var networkCallback: ConnectivityManager.NetworkCallback? = null
  private val desktopWake = DesktopWake()
  private var wakeTimeout: ScheduledFuture<*>? = null

  private data class PendingWatchReply(val watchReqId: String, val future: ScheduledFuture<*>)

  private val registerWaiters = ConcurrentHashMap<Int, CountDownLatch>()
  private val activeWatchReplyTimeouts = ConcurrentHashMap<String, PendingWatchReply>()
  private val devicesCache = ConcurrentHashMap<String, JSONObject>()

  @Volatile
  private var lastWatchHealth: JSONObject? = null

  fun start(context: Context) {
    val appCtx = context.applicationContext
    appContext = appCtx
    synchronized(stateLock) {
      loadConfigLocked(appCtx)
      if (!started) {
        started = true
        registerNetworkCallback(appCtx)
        Log.i(TAG, "SakuraNativeTransport started (hasConfig=${config.canConnect}, jsFg=$jsForegroundActive)")
      }
      if (shouldHoldConnectionLocked() && activeWs == null && !isConnected) {
        scheduleConnectLocked(delayMs = 150L, reason = "service_start")
      }
    }
  }

  fun stop() {
    synchronized(stateLock) {
      started = false
      unregisterNetworkCallback()
      cancelTimersLocked()
      closeSocketLocked("service_stop")
      setLinkStateLocked("disconnected", null)
    }
  }

  fun syncConfig(context: Context, map: Map<String, Any?>) {
    val appCtx = context.applicationContext
    appContext = appCtx
    val snapshotToEmit: Map<String, Any?>?
    synchronized(stateLock) {
      if (config.url.isBlank()) {
        loadConfigLocked(appCtx)
      }
      val prev = config
      val next = TransportConfig(
        url = (map["url"] as? String)?.trim() ?: prev.url,
        token = (map["token"] as? String)?.trim() ?: prev.token,
        deviceId = (map["deviceId"] as? String)?.trim()?.ifBlank { "phone" } ?: prev.deviceId,
        devicePrivB64 = if (map.containsKey("devicePrivB64")) (map["devicePrivB64"] as? String)?.trim()?.ifBlank { null } else prev.devicePrivB64,
        serverPubB64 = if (map.containsKey("serverPubB64")) (map["serverPubB64"] as? String)?.trim()?.ifBlank { null } else prev.serverPubB64,
        voiceRepliesEnabled = (map["voiceRepliesEnabled"] as? Boolean) ?: prev.voiceRepliesEnabled,
        ttsSpeed = (map["ttsSpeed"] as? Number)?.toFloat() ?: prev.ttsSpeed,
        notificationsEnabled = (map["notificationsEnabled"] as? Boolean) ?: prev.notificationsEnabled,
        directCallsEnabled = (map["directCallsEnabled"] as? Boolean) ?: prev.directCallsEnabled,
        telemetryEnabled = (map["telemetryEnabled"] as? Boolean) ?: prev.telemetryEnabled,
        watchGestureEnabled = (map["watchGestureEnabled"] as? Boolean) ?: prev.watchGestureEnabled,
        micRoutingMode = (map["micRoutingMode"] as? String)?.trim()?.ifBlank { "auto" } ?: prev.micRoutingMode
      )
      config = next
      if (prev.directCallsEnabled && !next.directCallsEnabled) PhoneQuick.forgetContacts(appCtx)
      if (prev.notificationsEnabled && !next.notificationsEnabled) resetPhoneRequestsLocked()
      saveConfigLocked(appCtx, next)
      if (!started) {
        started = true
        registerNetworkCallback(appCtx)
      }
      val connChanged = prev.url != next.url ||
        prev.token != next.token ||
        prev.deviceId != next.deviceId ||
        prev.devicePrivB64 != next.devicePrivB64 ||
        prev.serverPubB64 != next.serverPubB64

      val autoConnect = map["autoConnect"] as? Boolean
      if (autoConnect == true) {
        intentionalDisconnect = false
      } else if (autoConnect == false || (map.containsKey("url") && next.url.isBlank())) {
        intentionalDisconnect = true
      } else if (map.containsKey("url") && next.canConnect) {
        intentionalDisconnect = false
      }
      if (connChanged) {
        PhoneQuick.revoke(appCtx)
        PhoneFolder.disconnect(appCtx)
        PhoneSteps.revoke(appCtx)
        Log.i(TAG, "Synced native transport config CHANGED (url=${next.url.take(36)}, noise=${next.hasNoiseKeys}, device=${next.deviceId})")
      } else {
        Log.d(TAG, "Synced native transport config unchanged (connected=$isConnected, registered=$isRegistered)")
      }

      if (!next.canConnect || intentionalDisconnect) {
        closeSocketLocked(if (!next.canConnect) "missing_credentials" else "manual_disconnect")
        setLinkStateLocked(
          if (next.url.isBlank()) "disconnected" else if (!next.canConnect) "pairing_required" else "disconnected",
          if (next.url.isBlank()) "Укажите адрес сервера" else if (!next.canConnect) "Выполните спаривание (/pair в Telegram)" else null
        )
      } else if (connChanged) {
        closeSocketLocked("config_changed")
        reconnectDelayMs = INITIAL_BACKOFF_MS
        scheduleConnectLocked(delayMs = 150L, reason = "config_sync")
      } else if (activeWs == null && !isConnected) {
        reconnectDelayMs = INITIAL_BACKOFF_MS
        scheduleConnectLocked(delayMs = 150L, reason = "config_ensure_connected")
      }
      snapshotToEmit = buildConnectionStateSnapshotLocked()
    }
    if (snapshotToEmit != null) {
      emitConnectionStateAsync(snapshotToEmit)
    }
  }

  /**
   * Called by JS on AppState change (active vs background/inactive).
   * Single Native Transport 24/7: NEVER closes the persistent VPS socket on foreground/background switch!
   * Simply updates popup suppression flag and pushes current state snapshot immediately to JS.
   */
  fun setJsForegroundActive(context: Context, active: Boolean) {
    appContext = context.applicationContext
    val snapshotToEmit: Map<String, Any?>?
    synchronized(stateLock) {
      val changed = jsForegroundActive != active
      jsForegroundActive = active
      if (changed) {
        Log.i(TAG, "JS foreground state changed -> $active (keeping single native VPS socket alive, registered=$isRegistered)")
      }
      if (active) {
        if (config.url.isBlank()) {
          loadConfigLocked(context.applicationContext)
        }
        if (shouldHoldConnectionLocked() && activeWs == null && !isConnected) {
          reconnectDelayMs = INITIAL_BACKOFF_MS
          scheduleConnectLocked(delayMs = 100L, reason = "js_foreground_ensure")
        }
        snapshotToEmit = buildConnectionStateSnapshotLocked()
      } else {
        snapshotToEmit = null
      }
    }
    if (snapshotToEmit != null) {
      emitConnectionStateAsync(snapshotToEmit)
    }
  }

  fun getConnectionStateSnapshot(): Map<String, Any?> = synchronized(stateLock) {
    buildConnectionStateSnapshotLocked()
  }

  fun sendJsonFromJs(rawJson: String): Boolean {
    val ws: WebSocket?
    val ch: SakuraSecureChannel?
    val ready: Boolean
    synchronized(stateLock) {
      ws = activeWs
      ch = activeChannel
      ready = isConnected && isRegistered
    }
    if (ws == null || !ready) return false
    return try {
      if (ch != null) {
        for (frame in ch.sealText(rawJson)) {
          if (!ws.send(frame.toByteString())) return false
        }
        true
      } else {
        ws.send(rawJson)
      }
    } catch (e: Exception) {
      Log.w(TAG, "Native WS sendJsonFromJs failed: ${e.message}")
      false
    }
  }

  fun reconnectNow(context: Context, reason: String = "js_manual"): Boolean {
    val appCtx = context.applicationContext
    appContext = appCtx
    synchronized(stateLock) {
      if (config.url.isBlank()) loadConfigLocked(appCtx)
      if (!config.canConnect) return false
      if (!started) {
        started = true
        registerNetworkCallback(appCtx)
      }
      intentionalDisconnect = false
      cancelTimersLocked()
      closeSocketLocked(reason)
      reconnectDelayMs = INITIAL_BACKOFF_MS
      scheduleConnectLocked(delayMs = 100L, reason = reason)
      return true
    }
  }

  fun disconnectManually() {
    synchronized(stateLock) {
      intentionalDisconnect = true
      cancelTimersLocked()
      closeSocketLocked("manual_disconnect")
      setLinkStateLocked("disconnected", null)
    }
  }

  private fun shouldHoldConnectionLocked(): Boolean {
    return started && !intentionalDisconnect && config.canConnect
  }

  private fun buildConnectionStateSnapshotLocked(): Map<String, Any?> {
    val isNoise = activeChannel != null || config.hasNoiseKeys
    val transport: String? = when {
      linkStateStr == "connected" || linkStateStr == "connecting" -> if (isNoise) "noise" else "ws"
      else -> null
    }
    return mapOf(
      "state" to linkStateStr,
      "connected" to (isConnected && isRegistered),
      "secure" to (transport == "noise"),
      "transport" to transport,
      "latencyMs" to lastLatencyMs,
      "master" to lastMasterFlag,
      "reason" to lastReason,
      "url" to config.url,
      "deviceId" to config.deviceId
    )
  }

  private fun setLinkStateLocked(state: String, reason: String?) {
    val changed = linkStateStr != state || lastReason != reason
    linkStateStr = state
    lastReason = reason
    if (changed) {
      val snap = buildConnectionStateSnapshotLocked()
      emitConnectionStateAsync(snap)
    }
  }

  private fun emitConnectionStateAsync(snap: Map<String, Any?>) {
    val cb = onConnectionStateForJs ?: return
    try {
      cb.invoke(snap)
    } catch (e: Exception) {
      Log.w(TAG, "onConnectionStateForJs callback error: ${e.message}")
    }
  }

  private fun loadConfigLocked(context: Context) {
    val p = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
    val url = p.getString(KEY_URL, "").orEmpty()
    if (url.isBlank()) return
    config = TransportConfig(
      url = url,
      token = p.getString(KEY_TOKEN, "").orEmpty(),
      deviceId = p.getString(KEY_DEVICE_ID, "phone").orEmpty().ifBlank { "phone" },
      devicePrivB64 = p.getString(KEY_DEVICE_PRIV, null)?.ifBlank { null },
      serverPubB64 = p.getString(KEY_SERVER_PUB, null)?.ifBlank { null },
      voiceRepliesEnabled = p.getBoolean(KEY_VOICE_REPLIES, true),
      ttsSpeed = p.getFloat(KEY_TTS_SPEED, 1.0f),
      notificationsEnabled = p.getBoolean(KEY_NOTIFICATIONS, true),
      directCallsEnabled = p.getBoolean(KEY_DIRECT_CALLS, false),
      telemetryEnabled = p.getBoolean(KEY_TELEMETRY, true),
      watchGestureEnabled = p.getBoolean(KEY_WATCH_GESTURE, true),
      micRoutingMode = p.getString(KEY_MIC_ROUTING, "auto").orEmpty().ifBlank { "auto" }
    )
  }

  private fun saveConfigLocked(context: Context, c: TransportConfig) {
    context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE).edit()
      .putString(KEY_URL, c.url)
      .putString(KEY_TOKEN, c.token)
      .putString(KEY_DEVICE_ID, c.deviceId)
      .putString(KEY_DEVICE_PRIV, c.devicePrivB64)
      .putString(KEY_SERVER_PUB, c.serverPubB64)
      .putBoolean(KEY_VOICE_REPLIES, c.voiceRepliesEnabled)
      .putFloat(KEY_TTS_SPEED, c.ttsSpeed)
      .putBoolean(KEY_NOTIFICATIONS, c.notificationsEnabled)
      .putBoolean(KEY_DIRECT_CALLS, c.directCallsEnabled)
      .putBoolean(KEY_TELEMETRY, c.telemetryEnabled)
      .putBoolean(KEY_WATCH_GESTURE, c.watchGestureEnabled)
      .putString(KEY_MIC_ROUTING, c.micRoutingMode)
      .apply()
  }

  // --- ConnectivityManager.NetworkCallback ---

  private fun registerNetworkCallback(context: Context) {
    if (networkCallback != null) return
    val cm = context.getSystemService(ConnectivityManager::class.java) ?: return
    val networks = DefaultNetwork<Network>()
    val cb = object : ConnectivityManager.NetworkCallback() {
      override fun onAvailable(network: Network) {
        synchronized(stateLock) {
          if (networkCallback !== this || !networks.available(network)) return
          onNetworkChanged(context, network, "available")
        }
      }

      override fun onLost(network: Network) {
        synchronized(stateLock) {
          if (networkCallback !== this || !networks.lost(network) || !shouldHoldConnectionLocked()) return
          cancelTimersLocked()
          closeSocketLocked("network_lost")
          setLinkStateLocked("disconnected", "Нет сети")
        }
      }
    }
    try {
      cm.registerDefaultNetworkCallback(cb)
      networkCallback = cb
    } catch (e: Exception) {
      Log.w(TAG, "Failed to register NetworkCallback: ${e.message}")
    }
  }

  private fun unregisterNetworkCallback() {
    val cb = networkCallback ?: return
    networkCallback = null
    try {
      appContext?.getSystemService(ConnectivityManager::class.java)?.unregisterNetworkCallback(cb)
    } catch (_: Exception) {}
  }

  private fun onNetworkChanged(context: Context, network: Network, reason: String) {
    Log.i(TAG, "Network change detected ($reason, $network) — refreshing socket")
    synchronized(stateLock) {
      if (!shouldHoldConnectionLocked()) return
      SakuraClanService.acquireProcessingWakeLock(context, "net_reconnect", 15_000L)
      closeSocketLocked("network_switch:$reason")
      setLinkStateLocked("connecting", "Смена сети")
      reconnectDelayMs = INITIAL_BACKOFF_MS
      scheduleConnectLocked(delayMs = 250L, reason = "network_switch:$reason")
    }
  }

  // --- Connection Lifecycle ---

  private fun cancelTimersLocked() {
    reconnectFuture?.cancel(false)
    reconnectFuture = null
    heartbeatFuture?.cancel(false)
    heartbeatFuture = null
  }

  private fun invalidateDevicesLocked() {
    val wasOnline = isRegistered || devicesCache.isNotEmpty()
    isRegistered = false
    resetPhoneRequestsLocked()
    devicesCache.clear()
    wakeTimeout?.cancel(false)
    wakeTimeout = null
    desktopWake.reset()?.let {
      SakuraLinkServer.sendError(it.watchId, "Связь прервалась, нет подтверждения ПК")
      SakuraClanService.releaseProcessingWakeLock("gesture_disconnect")
    }
    if (wasOnline) publishWatchTelemetryLocked(vpsOnline = false)
  }

  private fun closeSocketLocked(reason: String) {
    invalidateDevicesLocked()
    connGen.incrementAndGet()
    val ch = activeChannel
    val ws = activeWs
    activeChannel = null
    activeHandshake = null
    activeWs = null
    isConnected = false
    heartbeatFuture?.cancel(false)
    heartbeatFuture = null

    if (ws != null) {
      try {
        if (ch != null) {
          ws.send(ch.closeFrame(1000, reason).toByteString())
        }
      } catch (_: Exception) {}
      try {
        ws.close(1000, reason)
      } catch (_: Exception) {
        try {
          ws.cancel()
        } catch (_: Exception) {}
      }
    }
  }

  private fun scheduleConnectLocked(delayMs: Long, reason: String) {
    reconnectFuture?.cancel(false)
    if (!shouldHoldConnectionLocked()) return
    val jitter = if (delayMs >= 1000L) Random.nextLong(0L, (delayMs / 4L).coerceAtLeast(1L)) else 0L
    val actualDelay = delayMs + jitter
    Log.d(TAG, "Scheduling native VPS connect in ${actualDelay}ms ($reason)")
    reconnectFuture = scheduler.schedule({
      connectNow()
    }, actualDelay, TimeUnit.MILLISECONDS)
  }

  private fun connectNow() {
    val gen: Int
    val cfg: TransportConfig
    synchronized(stateLock) {
      if (!shouldHoldConnectionLocked()) return
      if (activeWs != null && isConnected) return
      closeSocketLocked("reconnect")
      gen = connGen.incrementAndGet()
      cfg = config
      setLinkStateLocked(
        "connecting",
        if (cfg.hasNoiseKeys) "Рукопожатие Noise IK…" else "Подключение к серверу…"
      )
    }

    if (!cfg.canConnect) return
    val request = try {
      Request.Builder().url(cfg.url).build()
    } catch (e: Exception) {
      Log.w(TAG, "Invalid VPS URL '${cfg.url}': ${e.message}")
      return
    }

    Log.i(TAG, "Connecting native OkHttp WS to ${cfg.url} (noise=${cfg.hasNoiseKeys}, gen=$gen)")
    val ws = okHttp.newWebSocket(request, object : WebSocketListener() {
      override fun onOpen(webSocket: WebSocket, response: Response) {
        synchronized(stateLock) {
          if (gen != connGen.get()) {
            webSocket.close(1000, "stale")
            return
          }
          activeWs = webSocket
          isConnected = true
          lastRxElapsedMs = SystemClock.elapsedRealtime()
          reconnectDelayMs = INITIAL_BACKOFF_MS
        }

        if (cfg.hasNoiseKeys) {
          try {
            val priv = SakuraFrames.unb64u(cfg.devicePrivB64!!)
            val srvPub = SakuraFrames.unb64u(cfg.serverPubB64!!)
            val hs = NoiseIKInitiator(sPriv = priv, rsPub = srvPub)
            val ident = JSONObject()
              .put("v", 1)
              .put("device_id", cfg.deviceId)
              .put("ts", System.currentTimeMillis() / 1000.0)
              .toString()
              .toByteArray(Charsets.UTF_8)
            val msg1 = hs.writeMessage1(ident)
            val frame = SakuraFrames.encodeFrame(SakuraFrames.FRAME_IK_INIT, msg1)
            synchronized(stateLock) {
              if (gen != connGen.get()) return
              activeHandshake = hs
            }
            webSocket.send(frame.toByteString())
            Log.i(TAG, "Sent Noise IK_INIT (gen=$gen)")
          } catch (e: Exception) {
            Log.e(TAG, "Noise IK_INIT failed: ${e.message}")
            webSocket.close(1000, "ik_init_failed")
          }
        } else {
          sendRegisterJson(gen, cfg)
        }
      }

      override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
        val raw = bytes.toByteArray()
        lastRxElapsedMs = SystemClock.elapsedRealtime()
        handleBinaryMessage(gen, cfg, webSocket, raw)
      }

      override fun onMessage(webSocket: WebSocket, text: String) {
        lastRxElapsedMs = SystemClock.elapsedRealtime()
        if (cfg.hasNoiseKeys) {
          Log.w(TAG, "Received unexpected text frame inside Noise session — closing")
          webSocket.close(4400, "text_in_noise")
          return
        }
        try {
          handleIncomingJson(gen, JSONObject(text))
        } catch (e: Exception) {
          Log.w(TAG, "Malformed JSON from VPS: ${e.message}")
        }
      }

      override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
        webSocket.close(code, reason)
      }

      override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
        onSocketEnded(gen, code, reason)
      }

      override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
        Log.w(TAG, "Native WS failure (gen=$gen): ${t.message}")
        onSocketEnded(gen, 1006, t.message ?: "failure")
      }
    })

    synchronized(stateLock) {
      if (gen == connGen.get()) {
        activeWs = ws
      } else {
        ws.cancel()
      }
    }
  }

  private fun handleBinaryMessage(gen: Int, cfg: TransportConfig, ws: WebSocket, raw: ByteArray) {
    val hs: NoiseIKInitiator?
    val ch: SakuraSecureChannel?
    synchronized(stateLock) {
      if (gen != connGen.get()) return
      hs = activeHandshake
      ch = activeChannel
    }

    if (hs != null && ch == null) {
      try {
        val (ftype, body) = SakuraFrames.decodeFrame(raw)
        if (ftype != SakuraFrames.FRAME_IK_RESP) {
          Log.w(TAG, "Unexpected handshake frame type $ftype")
          ws.close(4400, "unexpected_frame")
          return
        }
        val plain = hs.readMessage2(body)
        val sessParams = if (plain.isNotEmpty()) JSONObject(String(plain, Charsets.UTF_8)) else JSONObject()
        val (sendC, recvC) = hs.split()
        val channel = SakuraSecureChannel(
          sendCipher = sendC,
          recvCipher = recvC,
          rekeyMessages = sessParams.optInt("rekey_messages", 10000),
          rekeySeconds = sessParams.optLong("rekey_seconds", 3600L)
        )
        synchronized(stateLock) {
          if (gen != connGen.get()) return
          activeHandshake = null
          activeChannel = channel
        }
        Log.i(TAG, "Noise IK handshake COMPLETE (gen=$gen)")
        sendRegisterJson(gen, cfg)
      } catch (e: Exception) {
        Log.e(TAG, "Noise IK_RESP verification failed: ${e.message}")
        ws.close(4408, "ik_resp_failed")
      }
      return
    }

    if (ch == null) return
    val items = try {
      ch.open(raw)
    } catch (e: Exception) {
      Log.e(TAG, "Noise frame open failed: ${e.message}")
      ws.close(4409, "integrity")
      return
    }

    for (item in items) {
      when (item.type) {
        SakuraFrames.INNER_DATA -> {
          try {
            val obj = JSONObject(String(item.data, Charsets.UTF_8))
            if (obj.optString("type") == "secure_server_key" && obj.has("pub")) {
              val newPub = (if (obj.isNull("pub")) "" else obj.optString("pub")).trim()
              val decodedLen = try {
                if (newPub.isNotBlank()) android.util.Base64.decode(newPub, android.util.Base64.NO_WRAP).size else 0
              } catch (_: Exception) { 0 }
              if (decodedLen == 32) {
                synchronized(stateLock) {
                  if (gen != connGen.get()) return
                  if (config.serverPubB64 != newPub) {
                    appContext?.let {
                      PhoneQuick.revoke(it)
                      PhoneFolder.disconnect(it)
                      PhoneSteps.revoke(it)
                    }
                    resetPhoneRequestsLocked()
                  }
                  config = config.copy(serverPubB64 = newPub)
                  appContext?.let { saveConfigLocked(it, config) }
                }
                Log.i(TAG, "Rotated persisted Noise server public key")
                try {
                  onServerKeyRotatedForJs?.invoke(newPub)
                } catch (_: Exception) {}
              } else {
                Log.w(TAG, "Rejected invalid rotated Noise server key (len=$decodedLen)")
              }
              continue
            }
            handleIncomingJson(gen, obj)
          } catch (e: Exception) {
            Log.w(TAG, "Malformed Noise JSON payload: ${e.message}")
          }
        }
        SakuraFrames.INNER_PING -> {
          try {
            ws.send(ch.pongFrame(item.data).toByteString())
          } catch (_: Exception) {}
        }
        SakuraFrames.INNER_PONG -> {
          lastRxElapsedMs = SystemClock.elapsedRealtime()
        }
        SakuraFrames.INNER_CLOSE -> {
          val code = if (item.data.size >= 2) {
            ((item.data[0].toInt() and 0xFF) shl 8) or (item.data[1].toInt() and 0xFF)
          } else 1000
          val reason = if (item.data.size > 2) String(item.data, 2, item.data.size - 2, Charsets.UTF_8) else ""
          Log.i(TAG, "Received Noise INNER_CLOSE ($code: $reason)")
          ws.close(code, reason)
        }
      }
    }
  }

  private fun sendRegisterJson(gen: Int, cfg: TransportConfig) {
    registerSentAtMs = SystemClock.elapsedRealtime()
    val features = JSONArray().put("voice.playback").put("notifications")
    if (cfg.hasNoiseKeys) PhoneRequest.features.forEach {
      if (it != "phone.ui" || android.os.Build.VERSION.SDK_INT >= 33) {
        if (it != "phone.event" || android.os.Build.VERSION.SDK_INT >= 26) features.put(it)
      }
    }
    val payload = JSONObject()
      .put("type", "register")
      .put("device_id", cfg.deviceId)
      .put("device_kind", "phone")
      .put("proto", 2)
      .put("system_info", buildPhoneSystemInfo())
      .put("features", features)
    if (!cfg.hasNoiseKeys && cfg.token.isNotBlank()) {
      payload.put("token", cfg.token)
    }
    sendJsonLockedSafe(gen, payload)
  }

  private fun sendJsonLockedSafe(expectedGen: Int, obj: JSONObject): Boolean {
    val ws: WebSocket?
    val ch: SakuraSecureChannel?
    synchronized(stateLock) {
      if (expectedGen != connGen.get()) return false
      ws = activeWs
      ch = activeChannel
    }
    if (ws == null) return false
    return try {
      val text = obj.toString()
      if (ch != null) {
        for (frame in ch.sealText(text)) {
          if (!ws.send(frame.toByteString())) return false
        }
        true
      } else {
        ws.send(text)
      }
    } catch (e: Exception) {
      Log.w(TAG, "Native WS send failed: ${e.message}")
      false
    }
  }

  private fun sendJsonCurrent(obj: JSONObject): Boolean {
    val gen = synchronized(stateLock) { connGen.get() }
    return sendJsonLockedSafe(gen, obj)
  }

  private fun resetPhoneRequestsLocked() {
    phoneSessionId++
    PhoneActions.clear()
  }

  private fun phoneSession() = isRegistered && activeChannel != null && lastMasterFlag == true

  internal fun directCallsAllowed() = config.directCallsEnabled

  internal fun phoneUiActive() = jsForegroundActive

  internal fun phoneCheckAllowed(request: PhoneRequest): Boolean = synchronized(stateLock) {
    request.action == "phone.check" && phoneSession() &&
      request.current(phoneSessionId, SystemClock.elapsedRealtime())
  }

  internal fun isPhoneRequestActive(request: PhoneRequest): Boolean = synchronized(stateLock) {
    phoneSession() && config.notificationsEnabled &&
      request.current(phoneSessionId, SystemClock.elapsedRealtime())
  }

  private fun handleIncomingJson(gen: Int, msg: JSONObject) {
    if (gen != connGen.get()) return
    val type = msg.optString("type")
    if (type == "command" && msg.optString("action") in PhoneRequest.features) {
      val ctx = appContext ?: return
      val (cfg, epoch) = synchronized(stateLock) {
        if (gen != connGen.get() || !phoneSession()) return
        config to phoneSessionId
      }
      val result = PhoneActions.receive(ctx, msg, epoch, cfg.deviceId, cfg.notificationsEnabled)
      sendJsonLockedSafe(gen, result)
      return
    }
    if (type == "remote_command_ok" || type == "error") {
      val request = synchronized(stateLock) {
        if (gen != connGen.get()) return
        desktopWake.take(msg.optString("request_id"))?.also {
          wakeTimeout?.cancel(false)
          wakeTimeout = null
        }
      }
      if (request != null) {
        val ok = DesktopWake.confirmed(msg, request.target)
        Log.i(TAG, "DesktopWake result reqId=${msg.optString("request_id")} target=${request.target} ok=$ok msg=${msg.toString().take(220)}")
        if (ok) {
          SakuraLinkServer.sendAck(request.watchId, "listening")
        } else {
          val reason = msg.optString("message").ifBlank { "ПК не подтвердил включение микрофона" }
          SakuraLinkServer.sendError(request.watchId, reason.take(96))
        }
        SakuraClanService.releaseProcessingWakeLock("gesture_result")
        return
      }
    }
    when (type) {
      "registered" -> {
        val elapsed = (SystemClock.elapsedRealtime() - registerSentAtMs).coerceAtLeast(1L)
        var assignedChanged: String? = null
        synchronized(stateLock) {
          if (gen != connGen.get()) return
          resetPhoneRequestsLocked()
          isRegistered = true
          lastLatencyMs = elapsed.toInt()
          lastMasterFlag = if (msg.has("master")) msg.optBoolean("master") else null
          val assignedId = msg.optString("device_id", "").trim()
          if (assignedId.isNotBlank() && assignedId != config.deviceId) {
            appContext?.let {
              PhoneQuick.revoke(it)
              PhoneFolder.disconnect(it)
              PhoneSteps.revoke(it)
            }
            config = config.copy(deviceId = assignedId)
            appContext?.let { saveConfigLocked(it, config) }
            assignedChanged = assignedId
          }
          val reason = if (lastMasterFlag == false) "Нет прав master (проверьте MASTER_DEVICES)" else null
          setLinkStateLocked("connected", reason)
          startHeartbeatLocked(gen)
          publishWatchTelemetryLocked(vpsOnline = true)
        }
        assignedChanged?.let { id ->
          try {
            onDeviceIdAssignedForJs?.invoke(id)
          } catch (_: Exception) {}
        }
        registerWaiters.values.forEach { it.countDown() }
        Log.i(TAG, "Native VPS session REGISTERED (latency=${elapsed}ms, gen=$gen)")
        // Request devices list so watch gets live PC/clan telemetry even with JS dead
        val reqId = "nat_${reqSeq.incrementAndGet()}"
        sendJsonLockedSafe(
          gen,
          JSONObject().put("type", "devices_request").put("request_id", reqId).put("device_id", config.deviceId)
        )
      }

      "devices" -> synchronized(stateLock) {
        if (gen != connGen.get() || !isRegistered) return
        val arr = msg.optJSONArray("devices")
        if (arr != null) {
          devicesCache.clear()
          for (i in 0 until arr.length()) {
            val dev = arr.optJSONObject(i) ?: continue
            val id = dev.optString("id")
            if (id.isNotBlank()) devicesCache[id] = dev
          }
          publishWatchTelemetryLocked(vpsOnline = true)
        }
      }

      "device_update" -> synchronized(stateLock) {
        if (gen != connGen.get() || !isRegistered) return
        val dev = msg.optJSONObject("device")
        if (dev != null) {
          val id = dev.optString("id")
          if (id.isNotBlank()) {
            devicesCache[id] = dev
            publishWatchTelemetryLocked(vpsOnline = true)
          }
        }
      }

      "tts_chunk" -> {
        val ctx = appContext
        if (ctx != null && SakuraLinkServer.playback.canSpeak(config.voiceRepliesEnabled)) {
          val audio = if (msg.isNull("audio")) "" else msg.optString("audio", "")
          if (audio.isNotBlank()) {
            val sr = msg.optInt("sample_rate", 24000)
            val turnId = (if (msg.isNull("turn_id")) "" else msg.optString("turn_id", "")).ifBlank { null }
            SakuraTtsPlayer.feedChunk(ctx, audio, sr, turnId, config.ttsSpeed)
          }
        }
        // Handled natively by SakuraTtsPlayer (emits onTtsState/onTtsAudioLevel to JS) — never forward raw PCM base64 over JS bridge!
        return
      }

      "tts_end" -> {
        val turnId = (if (msg.isNull("turn_id")) "" else msg.optString("turn_id", "")).ifBlank { null }
        SakuraTtsPlayer.finishTurn(turnId)
        SakuraLinkServer.sendState("idle")
      }

      "reply" -> {
        val text = (if (msg.isNull("text")) "" else msg.optString("text", "")).trim()
        if (text.isNotBlank()) {
          val proactive = msg.optString("kind") == "proactive"
          if (!proactive) clearAllWatchReplyTimeouts()
          if (!proactive || config.notificationsEnabled) {
            SakuraLinkServer.sendReply(text.take(600), if (proactive) "alert" else "speaking")
          }
          val ctx = appContext
          if (ctx != null && config.notificationsEnabled && !jsForegroundActive) {
            val title = if (proactive) "Сакура · напоминание" else "Сакура"
            val tag = (if (msg.isNull("turn_id")) "" else msg.optString("turn_id", "")).takeIf { it.isNotBlank() }?.let { "turn_$it" }
            SakuraNotifications.showPopup(ctx, title, text, "(tabs)/chat", tag)
          }
        }
      }

      "chat_message" -> {
        val m = msg.optJSONObject("message")
        if (m != null && m.optString("role") == "assistant") {
          val text = (if (m.isNull("text")) "" else m.optString("text", "")).trim()
          if (text.isNotBlank()) {
            val proactive = m.optString("kind") == "proactive" || m.optString("channel") == "proactive"
            if (!proactive) clearAllWatchReplyTimeouts()
            if (!proactive || config.notificationsEnabled) {
              SakuraLinkServer.sendReply(text.take(600), if (proactive) "alert" else "speaking")
            }
            val ctx = appContext
            if (ctx != null && config.notificationsEnabled && !jsForegroundActive) {
              val title = if (proactive) "Сакура · напоминание" else "Сакура"
              val tag = (if (m.isNull("turn_id")) "" else m.optString("turn_id", "")).takeIf { it.isNotBlank() }?.let { "turn_$it" }
              SakuraNotifications.showPopup(ctx, title, text, "(tabs)/chat", tag)
            }
          }
        }
      }

      "notification" -> {
        val ctx = appContext
        if (ctx != null && config.notificationsEnabled) {
          val body = msg.optString("body").ifBlank { msg.optString("text").ifBlank { msg.optString("message") } }.trim()
          val title = msg.optString("title", "Сакура").ifBlank { "Сакура" }
          if (body.isNotBlank()) {
            SakuraLinkServer.sendReply(body.take(600), "alert")
            if (!jsForegroundActive) SakuraNotifications.showPopup(ctx, title, body, "(tabs)/chat", null)
          }
        }
      }

      "context_envelope_ok" -> {
        val transcript = if (msg.isNull("transcript")) "" else msg.optString("transcript", "")
        if (transcript.isBlank()) {
          val vpsReqId = (if (msg.isNull("request_id")) "" else msg.optString("request_id", "")).ifBlank { null }
          val watchReqId = vpsReqId?.let { activeWatchReplyTimeouts.remove(it) }?.also { it.future.cancel(false) }?.watchReqId
          if (watchReqId != null) {
            SakuraLinkServer.sendError(watchReqId, "Речь не распознана")
            SakuraClanService.releaseProcessingWakeLock("native_watch_cmd")
          } else {
            clearAllWatchReplyTimeouts()
            SakuraLinkServer.sendError(null, "Речь не распознана")
          }
          SakuraClanService.releaseProcessingWakeLock("empty_transcript")
        }
      }

      "error" -> {
        val errMsg = (if (msg.isNull("message")) "" else msg.optString("message", "Ошибка сервера")).ifBlank { "Ошибка сервера" }
        Log.w(TAG, "VPS error response: ${msg.optString("code")} — $errMsg")
        val vpsReqId = (if (msg.isNull("request_id")) "" else msg.optString("request_id", "")).ifBlank { null }
        val pending = vpsReqId?.let { activeWatchReplyTimeouts.remove(it) }
        if (pending != null) {
          pending.future.cancel(false)
          SakuraLinkServer.sendError(pending.watchReqId, errMsg.take(64))
          SakuraClanService.releaseProcessingWakeLock("native_watch_cmd")
        }
      }
    }

    // Forward every decrypted JSON message (except tts_chunk) to React Native JS UI if attached
    val jsCb = onMessageForJs
    if (jsCb != null) {
      try {
        jsCb.invoke(msg.toString())
      } catch (e: Exception) {
        Log.w(TAG, "Failed forwarding VPS message type=$type to JS: ${e.message}")
      }
    }
  }

  private fun startHeartbeatLocked(gen: Int) {
    heartbeatFuture?.cancel(false)
    telemetryPingCounter = 0
    heartbeatFuture = scheduler.scheduleAtFixedRate({
      val now = SystemClock.elapsedRealtime()
      val ws: WebSocket?
      val ch: SakuraSecureChannel?
      val cfg: TransportConfig
      val idleMs: Long
      synchronized(stateLock) {
        if (gen != connGen.get() || !isRegistered) return@scheduleAtFixedRate
        ws = activeWs
        ch = activeChannel
        cfg = config
        idleMs = now - lastRxElapsedMs
      }
      if (ws == null) return@scheduleAtFixedRate

      if (ch != null) {
        // Noise InnerType.PING gets guaranteed InnerType.PONG from VPS -> detects zombie TCP!
        if (idleMs > RX_IDLE_LIMIT_MS) {
          Log.w(TAG, "Native Noise watchdog: no RX for ${idleMs}ms — killing zombie socket")
          synchronized(stateLock) {
            if (gen == connGen.get()) {
              closeSocketLocked("pong_timeout")
              scheduleConnectLocked(delayMs = 500L, reason = "pong_timeout")
            }
          }
          return@scheduleAtFixedRate
        }
        try {
          ws.send(ch.pingFrame().toByteString())
        } catch (_: Exception) {}
      }

      telemetryPingCounter += 1
      if (telemetryPingCounter % 2 == 1) {
        val pingObj = JSONObject()
          .put("type", "ping")
          .put("device_id", cfg.deviceId)
          .put("proto", 2)
          .put("system_info", buildPhoneSystemInfo())
        if (ch == null && cfg.token.isNotBlank()) {
          pingObj.put("token", cfg.token)
        }
        sendJsonLockedSafe(gen, pingObj)
      }
    }, 20L, 20L, TimeUnit.SECONDS)
  }

  private fun onSocketEnded(gen: Int, code: Int, reason: String) {
    synchronized(stateLock) {
      if (gen != connGen.get()) return
      activeWs = null
      activeChannel = null
      activeHandshake = null
      isConnected = false
      invalidateDevicesLocked()
      heartbeatFuture?.cancel(false)
      heartbeatFuture = null

      if (!shouldHoldConnectionLocked()) {
        setLinkStateLocked("disconnected", null)
        Log.i(TAG, "Native WS closed ($code: $reason) — staying idle")
        return
      }

      // Auth / pairing errors cannot be solved by tight retry loop
      if (code == 4408 || code == 4412 || code == 4401) {
        Log.w(TAG, "Native WS auth/pairing close ($code: $reason) — backing off 60s")
        val state = if (code == 4401) "error" else "pairing_required"
        val msg = when (code) {
          4408 -> "Ключ устройства отозван — выполните /pair"
          4412 -> "Сервер требует защищённый канал (/pair)"
          else -> "Неверный токен доступа (4401)"
        }
        setLinkStateLocked(state, msg)
        scheduleConnectLocked(delayMs = 60_000L, reason = "auth_$code")
        return
      }

      setLinkStateLocked("disconnected", reason.ifBlank { "Переподключение…" })

      // Code 4000 ("replaced") uses controlled backoff instead of permanently dying
      val delay = if (code == 4000) {
        maxOf(3_000L, reconnectDelayMs)
      } else {
        reconnectDelayMs
      }
      reconnectDelayMs = ((reconnectDelayMs * 3L) / 2L).coerceAtMost(MAX_BACKOFF_MS)
      scheduleConnectLocked(delayMs = delay, reason = "closed_$code")
    }
  }

  // --- Native Watch Command Handling (works 100% when JS is dead/frozen) ---

  fun handleWatchCommandNatively(context: Context, rawJson: String) {
    val appCtx = context.applicationContext
    appContext = appCtx
    commandExecutor.execute {
      SakuraClanService.acquireProcessingWakeLock(appCtx, "native_watch_cmd", 45_000L)
      val obj = try {
        JSONObject(rawJson)
      } catch (_: Exception) {
        SakuraClanService.releaseProcessingWakeLock("bad_watch_json")
        return@execute
      }
      val type = obj.optString("type")
      val reqId = obj.optString("req_id", "").ifBlank { "w_${reqSeq.incrementAndGet()}" }

      // A gesture is time-sensitive: never queue microphone activation across reconnects.
      if (type == "gesture_wake") {
        val error = synchronized(stateLock) { startDesktopWakeLocked(obj, reqId) }
        if (error != null) {
          Log.w(TAG, "gesture_wake rejected watchId=$reqId error=$error")
          SakuraLinkServer.sendError(reqId, error)
          SakuraClanService.releaseProcessingWakeLock("gesture_unavailable")
        }
        return@execute
      }

      // Ensure config loaded and native WS is connected & registered
      val ready = ensureConnectedForCommand(appCtx, timeoutMs = 8_500L)
      if (!ready) {
        Log.w(TAG, "Native VPS transport unavailable for watch command type=$type reqId=$reqId")
        SakuraLinkServer.sendError(reqId, "Нет связи с VPS")
        SakuraClanService.releaseProcessingWakeLock("vps_offline")
        return@execute
      }

      when (type) {
        "context_envelope" -> {
          val rawEnv = obj.optJSONObject("context_envelope")
          if (rawEnv == null) {
            SakuraLinkServer.sendError(reqId, "Пустой запрос")
            SakuraClanService.releaseProcessingWakeLock("empty_env")
            return@execute
          }
          val env = enrichWatchEnvelope(appCtx, rawEnv)
          val vpsReqId = "nat_env_${reqSeq.incrementAndGet()}"
          val payload = JSONObject()
            .put("type", "context_envelope")
            .put("request_id", vpsReqId)
            .put("device_id", config.deviceId)
            .put("envelope", env)
            .put("speak", SakuraLinkServer.playback.canSpeak(config.voiceRepliesEnabled))
          if (!config.hasNoiseKeys && config.token.isNotBlank()) {
            payload.put("token", config.token)
          }
          SakuraLinkServer.sendState("thinking")
          armWatchReplyTimeout(vpsReqId, reqId, 18_000L)
          val sent = sendJsonCurrent(payload)
          if (!sent) {
            cancelWatchReplyTimeout(vpsReqId)
            SakuraLinkServer.sendError(reqId, "Сбой отправки на VPS")
            SakuraClanService.releaseProcessingWakeLock("send_failed")
          } else {
            Log.i(TAG, "Dispatched watch context_envelope natively over Kotlin WS (req=$vpsReqId)")
          }
        }

        else -> {
          val kind = obj.optString("kind")
          if (kind == "text" && obj.has("text")) {
            val vpsReqId = "nat_txt_${reqSeq.incrementAndGet()}"
            val payload = JSONObject()
              .put("type", "voice_command")
              .put("request_id", vpsReqId)
              .put("device_id", config.deviceId)
              .put("text", obj.optString("text"))
              .put("channel", "text")
              .put("speak", SakuraLinkServer.playback.canSpeak(config.voiceRepliesEnabled))
            if (!config.hasNoiseKeys && config.token.isNotBlank()) payload.put("token", config.token)
            SakuraLinkServer.sendState("thinking")
            armWatchReplyTimeout(vpsReqId, reqId, 18_000L)
            if (!sendJsonCurrent(payload)) {
              cancelWatchReplyTimeout(vpsReqId)
              SakuraLinkServer.sendError(reqId, "Сбой отправки на VPS")
              SakuraClanService.releaseProcessingWakeLock("send_failed")
            }
          } else if (kind == "audio" && obj.has("audio")) {
            val vpsReqId = "nat_aud_${reqSeq.incrementAndGet()}"
            val payload = JSONObject()
              .put("type", "voice_audio")
              .put("request_id", vpsReqId)
              .put("device_id", config.deviceId)
              .put("audio", obj.optString("audio"))
              .put("mime_type", obj.optString("mime", "audio/mp4"))
              .put("speak", SakuraLinkServer.playback.canSpeak(config.voiceRepliesEnabled))
            if (!config.hasNoiseKeys && config.token.isNotBlank()) payload.put("token", config.token)
            SakuraLinkServer.sendState("thinking")
            armWatchReplyTimeout(vpsReqId, reqId, 18_000L)
            if (!sendJsonCurrent(payload)) {
              cancelWatchReplyTimeout(vpsReqId)
              SakuraLinkServer.sendError(reqId, "Сбой отправки на VPS")
              SakuraClanService.releaseProcessingWakeLock("send_failed")
            }
          } else {
            SakuraClanService.releaseProcessingWakeLock("ignored_cmd")
          }
        }
      }
    }
  }

  private fun ensureConnectedForCommand(context: Context, timeoutMs: Long): Boolean {
    val latch: CountDownLatch
    val waiterId = reqSeq.incrementAndGet()
    synchronized(stateLock) {
      loadConfigLocked(context)
      if (!config.canConnect || intentionalDisconnect) return false
      if (isRegistered && activeWs != null) return true
      latch = CountDownLatch(1)
      registerWaiters[waiterId] = latch
      if (!started) started = true
      if (activeWs == null) {
        scheduleConnectLocked(delayMs = 0L, reason = "watch_command_takeover")
      }
    }
    return try {
      latch.await(timeoutMs, TimeUnit.MILLISECONDS)
      isRegistered && activeWs != null
    } catch (_: InterruptedException) {
      false
    } finally {
      registerWaiters.remove(waiterId)
    }
  }

  fun forwardWatchHealth(rawJson: String) {
    try {
      val health = JSONObject(rawJson)
      lastWatchHealth = health
      if (isRegistered && activeWs != null && config.telemetryEnabled) {
        val ping = JSONObject()
          .put("type", "ping")
          .put("device_id", config.deviceId)
          .put("proto", 2)
          .put("system_info", JSONObject().put("watch_health", health))
        if (!config.hasNoiseKeys && config.token.isNotBlank()) {
          ping.put("token", config.token)
        }
        sendJsonCurrent(ping)
      }
    } catch (e: Exception) {
      Log.w(TAG, "Failed forwarding watch_health natively: ${e.message}")
    }
  }

  private fun armWatchReplyTimeout(vpsReqId: String, watchReqId: String, timeoutMs: Long) {
    val f = scheduler.schedule({
      if (activeWatchReplyTimeouts.remove(vpsReqId) != null) {
        Log.w(TAG, "Watch command timed out waiting for VPS reply ($vpsReqId)")
        SakuraLinkServer.sendError(watchReqId, "VPS не ответил")
        SakuraClanService.releaseProcessingWakeLock("native_watch_cmd")
      }
    }, timeoutMs, TimeUnit.MILLISECONDS)
    activeWatchReplyTimeouts[vpsReqId] = PendingWatchReply(watchReqId, f)
  }

  private fun cancelWatchReplyTimeout(vpsReqId: String) {
    activeWatchReplyTimeouts.remove(vpsReqId)?.future?.cancel(false)
    SakuraClanService.releaseProcessingWakeLock("native_watch_cmd")
  }

  private fun clearAllWatchReplyTimeouts() {
    val keys = activeWatchReplyTimeouts.keys.toList()
    for (k in keys) {
      activeWatchReplyTimeouts.remove(k)?.future?.cancel(false)
    }
    SakuraClanService.releaseProcessingWakeLock("native_watch_cmd")
  }

  private fun enrichWatchEnvelope(context: Context, raw: JSONObject): JSONObject {
    val copy = JSONObject(raw.toString())
    val env = copy.optJSONObject("environment") ?: JSONObject().also { copy.put("environment", it) }
    val battery = getPhoneBattery(context)
    env.put("phone_battery", battery ?: JSONObject.NULL)
    env.put("headphones_connected", SakuraLinkServer.isHeadphonesConnected(context))
    val pc = devicesCache["pc"]
    val online = pc?.optBoolean("online") == true
    env.put("pc_online", online).put("pc_presence", "AWAY")
      .put("pc_idle_seconds", JSONObject.NULL).put("pc_active_window", JSONObject.NULL)
      .put("pc_media_playing", false)
    if (online) {
      val stats = pc?.optJSONObject("stats")
      if (stats != null) {
        if (stats.has("presence")) env.put("pc_presence", stats.optString("presence"))
        if (stats.has("idle_seconds")) env.put("pc_idle_seconds", stats.opt("idle_seconds"))
        if (stats.has("active_window")) env.put("pc_active_window", stats.optString("active_window"))
        if (stats.has("media_playing")) env.put("pc_media_playing", stats.optBoolean("media_playing"))
      }
    }
    return copy
  }

  private fun startDesktopWakeLocked(obj: JSONObject, watchId: String): String? {
    if (!config.watchGestureEnabled) return "Жест отключён на телефоне"
    if (!isRegistered || intentionalDisconnect) return "Нет связи с VPS"
    val target = DesktopWake.target(obj, config.micRoutingMode, devicesCache)
      ?: return "Микрофон недоступен. Выберите часы"
    val id = "nat_rc_${reqSeq.incrementAndGet()}"
    if (!desktopWake.begin(DesktopWake.Request(id, watchId, target))) return "Уже ожидаю ответ ПК"
    val payload = JSONObject()
      .put("type", "remote_command").put("request_id", id).put("device_id", config.deviceId)
      .put("target", target).put("action", "voice.listen_now").put("arg", "watch_gesture")
      .put("confirmed", true).put("await_result", true)
    if (!config.hasNoiseKeys && config.token.isNotBlank()) payload.put("token", config.token)
    val sent = sendJsonCurrent(payload)
    Log.i(TAG, "startDesktopWakeLocked watchId=$watchId id=$id target=$target mode=${config.micRoutingMode} sent=$sent")
    if (!sent) {
      desktopWake.take(id)
      return "ПК/VPS недоступен"
    }
    wakeTimeout = scheduler.schedule({
      if (synchronized(stateLock) { desktopWake.take(id) } != null) {
        SakuraLinkServer.sendError(watchId, "Нет подтверждения от ПК")
        SakuraClanService.releaseProcessingWakeLock("gesture_timeout")
      }
    }, 6_000L, TimeUnit.MILLISECONDS)
    return null
  }

  private fun getPhoneBattery(context: Context): Int? {
    if (!config.telemetryEnabled) return null
    return try {
      val bm = context.getSystemService(BatteryManager::class.java)
      val pct = bm?.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY) ?: -1
      pct.takeIf { it in 0..100 }
    } catch (_: Exception) {
      null
    }
  }

  private fun buildPhoneSystemInfo(): JSONObject {
    val ctx = appContext
    val obj = JSONObject().put("os", "android ${Build.VERSION.SDK_INT}").put("kind", "phone")
    if (ctx != null && config.telemetryEnabled) {
      getPhoneBattery(ctx)?.let { obj.put("battery", it) }
      try {
        val cm = ctx.getSystemService(ConnectivityManager::class.java)
        val caps = cm?.getNetworkCapabilities(cm.activeNetwork)
        val net = when {
          caps == null -> "Offline"
          caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) -> "Wi-Fi"
          caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) -> "Cellular"
          else -> "Online"
        }
        obj.put("wifi", net)
      } catch (_: Exception) {}
    }
    return obj
  }

  private fun publishWatchTelemetryLocked(vpsOnline: Boolean) {
    val ctx = appContext ?: return
    val pc = devicesCache["pc"]
    val mt = devicesCache["mostech"]
    val pcStats = pc?.takeIf { it.optBoolean("online") }?.optJSONObject("stats")
    val mtStats = mt?.optJSONObject("stats")
    val pcOnline = pc?.optBoolean("online", false) == true
    val pcPresence = pcStats?.optString("presence", "")?.ifBlank { null }
      ?: "AWAY"

    val snap = JSONObject()
      .put("a34", "ON")
      .put("a34Battery", getPhoneBattery(ctx) ?: JSONObject.NULL)
      .put("headphonesConnected", SakuraLinkServer.isHeadphonesConnected(ctx))
      .put("watchBtConnected", SakuraLinkServer.isWatchConnected)
      .put("watchGestureEnabled", config.watchGestureEnabled)
      .put("micRoutingMode", config.micRoutingMode)
      .put("state", "idle")
      .put("vps", if (vpsOnline) "ON" else "OFF")
      .put("vpsPing", lastLatencyMs ?: JSONObject.NULL)
      .put("vpsInfo", JSONObject().put("online", vpsOnline).put("ping", lastLatencyMs ?: JSONObject.NULL))
      .put(
        "pc",
        JSONObject()
          .put("id", "pc")
          .put("online", pcOnline)
          .put("cpu", pcStats?.opt("cpu") ?: JSONObject.NULL)
          .put("ram", pcStats?.opt("ram") ?: JSONObject.NULL)
          .put("gpu", pcStats?.opt("gpu") ?: JSONObject.NULL)
          .put("temp", pcStats?.opt("temperature") ?: JSONObject.NULL)
          .put("presence", pcPresence)
          .put("idleSeconds", pcStats?.opt("idle_seconds") ?: JSONObject.NULL)
          .put("activeWindow", pcStats?.optString("active_window", "").orEmpty())
          .put("mediaPlaying", pcStats?.optBoolean("media_playing", false) == true)
      )
      .put(
        "mostech",
        JSONObject()
          .put("online", mt?.optBoolean("online", false) == true)
          .put("cpu", mtStats?.opt("cpu") ?: JSONObject.NULL)
      )
      .put(
        "phone",
        JSONObject()
          .put("battery", getPhoneBattery(ctx) ?: JSONObject.NULL)
          .put("headphonesConnected", SakuraLinkServer.isHeadphonesConnected(ctx))
          .put("link", "online")
      )

    SakuraWatchBridge.sendTelemetry(ctx, snap.toString())
  }
}
