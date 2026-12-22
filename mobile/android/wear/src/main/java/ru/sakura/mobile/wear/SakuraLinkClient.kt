package ru.sakura.mobile.wear

import android.Manifest
import android.annotation.SuppressLint
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothClass
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothManager
import android.bluetooth.BluetoothSocket
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.SystemClock
import android.util.Log
import androidx.core.content.ContextCompat
import org.json.JSONObject
import java.io.BufferedReader
import java.io.BufferedWriter
import java.io.InputStreamReader
import java.io.OutputStreamWriter
import java.util.Locale
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CopyOnWriteArraySet
import java.util.concurrent.atomic.AtomicInteger

/**
 * Direct Bluetooth RFCOMM client ("SakuraLink") between Galaxy Watch 4 and Galaxy A34.
 *
 * Wave M1 upgrades:
 * - Honest phoneOnline status synced strictly with btConnected (no permanent sticky true).
 * - Immediate disconnect + triggerReconnect() on write failure inside sendJson().
 * - RX stale watchdog (detects half-open silent RFCOMM sockets after 50s without keepalive).
 * - Guaranteed ACK protocol (req_id + 3.5s wait + 1 automatic RFCOMM reconnect retry) and
 *   explicit error frame propagation from A34/VPS to the watch HUD.
 */
object SakuraLinkClient {
  val SAKURA_LINK_UUID: UUID = UUID.fromString("f8b4c9e0-7a1d-4e2b-9c3f-5a6b7c8d9e0f")
  const val PREFS_NAME = "sakura_os_prefs"
  const val KEY_LAST_TELEMETRY = "last_telemetry_json"
  const val KEY_MIC_ROUTE = "mic_route_mode"
  const val KEY_STEPS_DAY = "steps_day_key"
  const val KEY_STEPS_BASELINE = "steps_day_baseline"

  const val ACTION_TELEMETRY = "ru.sakura.mobile.wear.TELEMETRY"
  const val ACTION_REPLY = "ru.sakura.mobile.wear.REPLY"
  const val ACTION_STATE = "ru.sakura.mobile.wear.STATE"
  const val ACTION_LINK = "ru.sakura.mobile.wear.LINK"
  const val ACTION_DOUBLE_PINCH = "ru.sakura.mobile.wear.DOUBLE_PINCH"

  private const val TAG = "SakuraLink"
  private const val RX_STALE_TIMEOUT_MS = 50_000L

  interface Listener {
    fun onTelemetryUpdated(telemetry: ClanTelemetry, remoteState: String?)
    fun onReplyReceived(text: String, state: String?)
    fun onLinkChanged(connected: Boolean)
    fun onAckReceived(reqId: String?, status: String) {}
    fun onErrorReceived(reqId: String?, message: String) {}
  }

  private val listeners = CopyOnWriteArraySet<Listener>()
  private val writeLock = Any()
  private val reqSeq = AtomicInteger(0)
  private val pending = ConcurrentHashMap<String, WatchAck>()
  internal val cards = WatchCards()

  @Volatile
  private var appContext: Context? = null

  @Volatile
  private var activeSocket: BluetoothSocket? = null

  @Volatile
  private var writer: BufferedWriter? = null

  @Volatile
  var isConnected: Boolean = false
    private set

  @Volatile
  var lastRxElapsedMs: Long = 0L
    private set

  @Volatile
  var latestTelemetry: ClanTelemetry = ClanTelemetry()
    private set

  @Volatile
  private var lastTelemetryPrefsWriteMs: Long = 0L

  @Volatile
  private var lastTelemetrySig: String = ""

  @Volatile
  var lastRemoteState: String? = null
    private set

  @Volatile
  private var reconnectWakeup: (() -> Unit)? = null

  fun addListener(listener: Listener) {
    listeners.add(listener)
  }

  fun removeListener(listener: Listener) {
    listeners.remove(listener)
  }

  fun setReconnectWakeup(cb: (() -> Unit)?) {
    reconnectWakeup = cb
  }

  fun triggerReconnect() {
    reconnectWakeup?.invoke()
  }

  fun nextRequestId(prefix: String = "w"): String =
    "${prefix}_${reqSeq.incrementAndGet()}_${SystemClock.elapsedRealtime() % 100000}"

  fun hydrateFromPrefs(context: Context) {
    appContext = context.applicationContext
    if (isConnected) return // cached state must not override live device availability
    val raw = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
      .getString(KEY_LAST_TELEMETRY, null)
    if (!raw.isNullOrBlank()) {
      parseAndApplyTelemetry(context, raw, broadcast = false)
    }
  }

  fun hasBluetoothPermission(context: Context): Boolean {
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
      return ContextCompat.checkSelfPermission(context, Manifest.permission.BLUETOOTH_CONNECT) ==
        PackageManager.PERMISSION_GRANTED
    }
    return true
  }

  /** Called periodically by SakuraLinkService to evict silent half-open zombie RFCOMM sockets. */
  fun checkRxWatchdog() {
    if (!isConnected) return
    val idle = SystemClock.elapsedRealtime() - lastRxElapsedMs
    if (lastRxElapsedMs > 0L && idle > RX_STALE_TIMEOUT_MS) {
      Log.w(TAG, "RFCOMM RX silent for ${idle}ms — closing stale socket to force reconnect")
      forceDropSocket()
    }
  }

  private fun forceDropSocket() {
    synchronized(writeLock) {
      try {
        activeSocket?.close()
      } catch (_: Exception) {}
      writer = null
      activeSocket = null
    }
    appContext?.let { setConnected(it, false) }
    triggerReconnect()
  }

  @SuppressLint("MissingPermission")
  fun connectAndPump(
    context: Context,
    shouldKeepRunning: () -> Boolean,
    onSleepWait: (Long) -> Unit,
    onAcquireReconnectWakeLock: (() -> Unit)? = null,
    onReleaseReconnectWakeLock: (() -> Unit)? = null
  ) {
    appContext = context.applicationContext
    var backoffMs = 1500L
    while (shouldKeepRunning()) {
      if (!hasBluetoothPermission(context)) {
        Log.w(TAG, "Missing BLUETOOTH_CONNECT permission; waiting...")
        setConnected(context, false)
        onSleepWait(4000L)
        continue
      }

      val mgr = context.getSystemService(BluetoothManager::class.java)
      val adapter: BluetoothAdapter? = mgr?.adapter
      if (adapter == null || !adapter.isEnabled) {
        Log.w(TAG, "Bluetooth adapter unavailable or disabled")
        setConnected(context, false)
        onSleepWait(4000L)
        continue
      }

      val candidates = pickPhoneCandidates(adapter)
      if (candidates.isEmpty()) {
        Log.w(TAG, "No bonded Bluetooth phone found")
        setConnected(context, false)
        onSleepWait(5000L)
        continue
      }

      var connectedThisPass = false
      for (device in candidates) {
        if (!shouldKeepRunning()) break
        var socket: BluetoothSocket? = null
        try {
          onAcquireReconnectWakeLock?.invoke()
          try {
            adapter.cancelDiscovery()
          } catch (_: Exception) {}

          Log.i(TAG, "Connecting RFCOMM SakuraLink to ${device.name} (${device.address})...")
          socket = device.createRfcommSocketToServiceRecord(SAKURA_LINK_UUID)
          socket.connect()

          synchronized(writeLock) {
            activeSocket = socket
            writer = BufferedWriter(OutputStreamWriter(socket.outputStream, Charsets.UTF_8), RFCOMM_BUFFER_BYTES)
            lastRxElapsedMs = SystemClock.elapsedRealtime()
          }
          connectedThisPass = true
          backoffMs = 1500L
          setConnected(context, true)
          Log.i(TAG, "RFCOMM SakuraLink CONNECTED to ${device.name} (Wi-Fi independent)")
          onReleaseReconnectWakeLock?.invoke()

          sendJson(JSONObject().put("type", "sync").put("ts", System.currentTimeMillis()).toString())
          sendHealthPing()

          val reader = BufferedReader(InputStreamReader(socket.inputStream, Charsets.UTF_8), RFCOMM_BUFFER_BYTES)
          while (shouldKeepRunning()) {
            val line = readLineBounded(reader, MAX_LINE_CHARS) ?: break
            lastRxElapsedMs = SystemClock.elapsedRealtime()
            if (line.isBlank()) continue
            handleIncomingLine(context, line)
          }
        } catch (e: Exception) {
          Log.w(TAG, "RFCOMM link error with ${device.name}: ${e.message}")
        } finally {
          onReleaseReconnectWakeLock?.invoke()
          synchronized(writeLock) {
            if (activeSocket === socket) {
              writer = null
              activeSocket = null
            }
          }
          try {
            socket?.close()
          } catch (_: Exception) {}
          setConnected(context, false)
        }
      }

      if (shouldKeepRunning()) {
        if (!connectedThisPass) {
          backoffMs = (backoffMs * 3L / 2L).coerceAtMost(8000L)
        }
        onSleepWait(backoffMs)
      }
    }
  }

  @SuppressLint("MissingPermission")
  private fun pickPhoneCandidates(adapter: BluetoothAdapter): List<BluetoothDevice> {
    val bonded = try {
      adapter.bondedDevices?.toList().orEmpty()
    } catch (_: Exception) {
      emptyList()
    }
    if (bonded.isEmpty()) return emptyList()
    return bonded.sortedBy { dev ->
      val major = dev.bluetoothClass?.majorDeviceClass
      val name = (dev.name ?: "").lowercase(Locale.ROOT)
      when {
        name.contains("a34") || name.contains("galaxy a") || name.contains("sm-a346") -> 0
        major == BluetoothClass.Device.Major.PHONE -> 1
        major == BluetoothClass.Device.Major.COMPUTER -> 2
        else -> 3
      }
    }
  }

  private fun setConnected(context: Context, connected: Boolean) {
    val changed = isConnected != connected
    isConnected = connected
    // Honest phoneOnline status: drops to false immediately when BT RFCOMM disconnects
    latestTelemetry = latestTelemetry.copy(
      btConnected = connected,
      phoneOnline = connected,
      phoneMicReady = false,
      pcOnline = false,
      mostechOnline = false,
      headphonesConnected = false,
      vpsOnline = if (connected) latestTelemetry.vpsOnline else false
    )
    if (changed) {
      listeners.forEach { it.onLinkChanged(connected) }
      context.sendBroadcast(
        Intent(ACTION_LINK).setPackage(context.packageName).putExtra("connected", connected)
      )
    }
  }

  private fun handleIncomingLine(context: Context, line: String) {
    try {
      val obj = JSONObject(line)
      when (obj.optString("type")) {
        "ping" -> {
          sendJson(JSONObject().put("type", "pong").put("ts", System.currentTimeMillis()).toString())
        }
        "pong" -> Unit
        "ack" -> {
          val reqId = obj.optString("req_id", "").ifBlank { null }
          val status = obj.optString("status", "accepted")
          if (status != "accepted") Log.i(TAG, "Watch Ack [$reqId]: $status")
          if (reqId != null) pending[reqId]?.complete(status)
          listeners.forEach { it.onAckReceived(reqId, status) }
        }
        "error" -> {
          val reqId = obj.optString("req_id", "").ifBlank { null }
          val msg = obj.optString("message", "Ошибка связи").ifBlank { "Ошибка связи" }
          Log.w(TAG, "Watch Error [$reqId]: $msg")
          if (reqId != null) pending[reqId]?.complete("rejected")
          listeners.forEach { it.onErrorReceived(reqId, msg) }
        }
        "telemetry" -> {
          val payload = obj.optJSONObject("payload")?.toString() ?: line
          parseAndApplyTelemetry(context, payload, broadcast = true)
        }
        "reply" -> {
          val text = obj.optString("text", "")
          val state = obj.optString("state", "speaking").takeIf { it.isNotBlank() }
          if (state == "alert") cards.offer(text, SystemClock.elapsedRealtime())
          else lastRemoteState = state
          listeners.forEach { it.onReplyReceived(text, state) }
          context.sendBroadcast(
            Intent(ACTION_REPLY)
              .setPackage(context.packageName)
              .putExtra("reply", text)
              .putExtra("state", state)
          )
        }
        "state" -> {
          val state = obj.optString("state", "idle")
          lastRemoteState = state
          listeners.forEach { it.onTelemetryUpdated(latestTelemetry, state) }
          context.sendBroadcast(
            Intent(ACTION_STATE).setPackage(context.packageName).putExtra("state", state)
          )
        }
        else -> {
          if (obj.has("pc") || obj.has("vps") || obj.has("a34")) {
            parseAndApplyTelemetry(context, line, broadcast = true)
          }
        }
      }
    } catch (e: Exception) {
      Log.w(TAG, "Malformed RFCOMM line: ${e.message}")
    }
  }

  fun updateLocalSensors(
    watchBattery: Int? = latestTelemetry.watchBattery,
    heartRate: Int? = latestTelemetry.heartRate,
    stepsToday: Int? = latestTelemetry.stepsToday,
    lastStepDetectedAtMs: Long = latestTelemetry.lastStepDetectedAtMs
  ) {
    latestTelemetry = latestTelemetry.copy(
      watchBattery = watchBattery,
      heartRate = heartRate,
      stepsToday = stepsToday,
      lastStepDetectedAtMs = lastStepDetectedAtMs
    )
  }

  fun parseAndApplyTelemetry(context: Context, json: String, broadcast: Boolean) {
    try {
      val root = JSONObject(json)
      val pc = root.optJSONObject("pc")
      val mostech = root.optJSONObject("mostech")
      val phone = root.optJSONObject("phone")
      val vps = root.optJSONObject("vpsInfo") ?: root.optJSONObject("vps")

      fun optInt(obj: JSONObject?, key: String): Int? =
        obj?.opt(key)?.takeIf { it != JSONObject.NULL }?.toString()?.toDoubleOrNull()?.toInt()

      fun optDouble(obj: JSONObject?, key: String): Double? =
        obj?.opt(key)?.takeIf { it != JSONObject.NULL }?.toString()?.toDoubleOrNull()

      val pcOnline = isConnected && (root.optString("pc", "").equals("ON", ignoreCase = true) ||
        pc?.optBoolean("online", false) == true)
      val mostechOnline = root.optBoolean("mostechOnline", false) ||
        mostech?.optBoolean("online", false) == true
      val vpsOnline = isConnected && (
        root.optString("vps", "").equals("ON", ignoreCase = true) ||
          vps?.optBoolean("online", false) == true
        )
      val phoneOnline = isConnected

      val pcPresence = pc?.optString("presence", "")
        ?.takeIf { it.isNotBlank() }
        ?: root.optString("pcPresence", "AWAY").ifBlank { "AWAY" }

      val gestureWasEnabled = latestTelemetry.watchGestureEnabled
      val next = latestTelemetry.copy(
        pcOnline = pcOnline && vpsOnline,
        pcCpu = optInt(pc, "cpu") ?: optInt(root, "pcCpu"),
        pcTemp = optDouble(pc, "temp") ?: optDouble(root, "pcTemp"),
        pcGpu = optInt(pc, "gpu"),
        pcRam = optInt(pc, "ram"),
        pcPresence = pcPresence.uppercase(Locale.US),
        pcIdleSeconds = optInt(pc, "idleSeconds") ?: optInt(root, "pcIdleSeconds"),
        pcActiveWindow = pc?.optString("activeWindow", "").orEmpty()
          .ifBlank { root.optString("pcActiveWindow", "") },
        pcMediaPlaying = pc?.optBoolean("mediaPlaying", false) == true ||
          root.optBoolean("pcMediaPlaying", false),
        mostechOnline = mostechOnline && vpsOnline,
        mostechCpu = optInt(mostech, "cpu") ?: optInt(root, "mostechCpu"),
        phoneOnline = phoneOnline,
        phoneMicReady = vpsOnline && root.optBoolean("phoneMicReady", false),
        phoneRoute = MicRouteMode.fromPref(root.optString("micRoutingMode")),
        phoneBattery = optInt(phone, "battery") ?: optInt(root, "a34Battery"),
        headphonesConnected = phone?.optBoolean("headphonesConnected", false) == true ||
          root.optBoolean("headphonesConnected", false),
        vpsOnline = vpsOnline,
        ping = optInt(vps, "ping") ?: optInt(root, "vpsPing"),
        watchGestureEnabled = root.optBoolean("watchGestureEnabled", latestTelemetry.watchGestureEnabled),
        wakeWordEnabled = root.optBoolean("wakeWordEnabled", latestTelemetry.wakeWordEnabled),
        btConnected = isConnected
      )
      latestTelemetry = next
      val remoteState = root.optString("state", "").takeIf { it.isNotBlank() }
      lastRemoteState = remoteState

      if (broadcast) {
        val nowMs = SystemClock.elapsedRealtime()
        val sig = "${next.vpsOnline}|${next.pcOnline}|${next.mostechOnline}|${next.pcPresence}|${next.watchGestureEnabled}|${next.phoneRoute.prefValue}|${next.phoneMicReady}|${remoteState.orEmpty()}|${next.pcCpu}|${next.phoneBattery}|${next.ping}"
        val changed = sig != lastTelemetrySig
        lastTelemetrySig = sig
        if (changed || nowMs - lastTelemetryPrefsWriteMs >= 15_000L) {
          lastTelemetryPrefsWriteMs = nowMs
          context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_LAST_TELEMETRY, json)
            .apply()
        }

        if (next.watchGestureEnabled != gestureWasEnabled) {
          Log.i(TAG, "watchGestureEnabled changed -> ${next.watchGestureEnabled}")
          SakuraPinchSensorService.sync(context)
        }
        if (changed) {
          listeners.forEach { it.onTelemetryUpdated(next, remoteState) }
          context.sendBroadcast(
            Intent(ACTION_TELEMETRY).setPackage(context.packageName).putExtra("telemetry", json)
          )
        }
      }
    } catch (e: Exception) {
      Log.e(TAG, "Failed to parse telemetry JSON", e)
    }
  }

  fun sendJson(json: String): Boolean {
    var failed = false
    val ok = synchronized(writeLock) {
      val w = writer ?: return@synchronized false
      try {
        w.write(json)
        w.write("\n")
        w.flush()
        true
      } catch (e: Exception) {
        Log.w(TAG, "RFCOMM write failed: ${e.message}")
        try {
          activeSocket?.close()
        } catch (_: Exception) {}
        writer = null
        activeSocket = null
        failed = true
        false
      }
    }
    if (failed) {
      appContext?.let { setConnected(it, false) }
      triggerReconnect()
    }
    return ok
  }

  /**
   * Blocking helper (call on Dispatchers.IO): sends a JSON command with req_id and waits up to
   * ackTimeoutMs (default 3.5s) for A34's {"type":"ack"} confirmation. On RFCOMM failure or
   * timeout, triggers reconnect and performs 1 automatic retry.
   */
  fun sendJsonWithAck(
    payloadObj: JSONObject,
    reqId: String,
    ackTimeoutMs: Long = 3_500L
  ): Boolean {
    payloadObj.put("req_id", reqId)
    val serialized = payloadObj.toString()

    val ack = WatchAck(control = payloadObj.optString("type") == "agent_control")
    if (pending.putIfAbsent(reqId, ack) != null) return false
    try {
      repeat(2) { attempt ->
        if (attempt > 0) {
          triggerReconnect()
          val until = SystemClock.elapsedRealtime() + 2_200L
          while (!isConnected && SystemClock.elapsedRealtime() < until) {
            ack.await(150L)?.let { return it }
          }
        }
        ack.await(0)?.let { return it }
        if (sendJson(serialized)) {
          ack.await(ackTimeoutMs)?.let { return it }
          forceDropSocket()
        }
      }
      return false
    } catch (_: InterruptedException) {
      Thread.currentThread().interrupt()
      return false
    } finally {
      pending.remove(reqId, ack)
    }
  }

  fun sendHealthPing(): Boolean {
    val t = latestTelemetry
    val payload = JSONObject()
      .put("type", "watch_health")
      .put("battery", t.watchBattery ?: JSONObject.NULL)
      .put("heartRate", t.heartRate ?: JSONObject.NULL)
      .put("steps", t.stepsToday ?: JSONObject.NULL)
      .put("activityState", t.activityState(SystemClock.elapsedRealtime()))
      .put("timestamp", System.currentTimeMillis())
      .toString()
    return sendJson(payload)
  }

  private const val RFCOMM_BUFFER_BYTES = 64 * 1024
  private const val MAX_LINE_CHARS = 2 * 1024 * 1024

  private fun readLineBounded(reader: BufferedReader, maxChars: Int): String? {
    val sb = StringBuilder(256)
    while (true) {
      val ch = reader.read()
      if (ch == -1) {
        return if (sb.isEmpty()) null else sb.toString()
      }
      if (ch == '\n'.code) {
        return sb.toString()
      }
      if (ch == '\r'.code) continue
      if (sb.length < maxChars) {
        sb.append(ch.toChar())
      } else {
        // Discard oversized corrupted frame until newline so OOM can never occur
        Log.w(TAG, "RFCOMM line exceeded $maxChars chars — draining oversized frame")
        while (true) {
          val d = reader.read()
          if (d == -1) return null
          if (d == '\n'.code) return ""
        }
      }
    }
  }

  fun onBluetoothDisabled() {
    forceDropSocket()
    appContext?.let { setConnected(it, false) }
  }

  fun sendSyncRequest(): Boolean =
    sendJson(JSONObject().put("type", "sync").put("ts", System.currentTimeMillis()).toString())

  fun sendPhoneControl(action: String): Boolean {
    val payload = JSONObject().put("type", "agent_control").put("action", action)
    return sendJsonWithAck(payload, nextRequestId("control"))
  }

  fun sendTtsStop(): Boolean =
    sendJson(JSONObject().put("type", "tts_stop").put("ts", System.currentTimeMillis()).toString())

  fun sendPinchWakeWithAck(
    source: String,
    targetMic: String,
    routeMode: MicRouteMode,
    envelope: JSONObject,
    reqId: String = nextRequestId("pinch"),
    ackTimeoutMs: Long = 3_500L
  ): Boolean {
    val payload = JSONObject()
      .put("type", "gesture_wake")
      .put("source", source)
      .put("targetMic", targetMic)
      .put("routeMode", routeMode.prefValue)
      .put("context_envelope", envelope)
      .put("timestamp", System.currentTimeMillis())
    return sendJsonWithAck(payload, reqId, ackTimeoutMs)
  }

  fun sendContextEnvelopeWithAck(
    envelope: JSONObject,
    reqId: String = nextRequestId("env"),
    ackTimeoutMs: Long = 3_500L
  ): Boolean {
    val payload = JSONObject()
      .put("type", "context_envelope")
      .put("context_envelope", envelope)
      .put("timestamp", System.currentTimeMillis())
    return sendJsonWithAck(payload, reqId, ackTimeoutMs)
  }

  fun sendContextEnvelope(envelope: JSONObject): Boolean {
    val payload = JSONObject()
      .put("type", "context_envelope")
      .put("req_id", nextRequestId("env"))
      .put("context_envelope", envelope)
      .put("timestamp", System.currentTimeMillis())
      .toString()
    return sendJson(payload)
  }
}
