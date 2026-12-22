package expo.modules.sakurawake

import android.Manifest
import android.annotation.SuppressLint
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothManager
import android.bluetooth.BluetoothServerSocket
import android.bluetooth.BluetoothSocket
import android.content.Context
import android.content.pm.PackageManager
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.os.Build
import android.os.SystemClock
import android.util.Log
import androidx.core.content.ContextCompat
import org.json.JSONObject
import java.io.BufferedReader
import java.io.BufferedWriter
import java.io.InputStreamReader
import java.io.OutputStreamWriter
import java.util.UUID

/**
 * Direct Bluetooth RFCOMM Server ("SakuraLink") running inside SakuraClanService on Galaxy A34.
 *
 * Wave M1 fixes:
 * - Decouples acceptLoop() from client reading (each accepted client gets its own reader thread).
 *   When the watch reconnects, the old stale socket is immediately closed and replaced (<1s).
 * - Tracks lastRxElapsedMs and evicts half-open silent zombie sockets after 55s of silence.
 * - Immediately replies with {"type":"ack","req_id":"...","status":"accepted"} on watch commands
 *   and acquires a 45s PARTIAL_WAKE_LOCK while routing the request.
 */
object SakuraLinkServer {
  val SAKURA_LINK_UUID: UUID = UUID.fromString("f8b4c9e0-7a1d-4e2b-9c3f-5a6b7c8d9e0f")
  private const val SERVICE_NAME = "SakuraLink"
  private const val TAG = "SakuraLink"
  private const val CLIENT_RX_STALE_MS = 55_000L
  private const val RFCOMM_BUFFER_BYTES = 64 * 1024
  private const val MAX_LINE_CHARS = 4 * 1024 * 1024

  @Volatile
  private var running = false
  private var acceptThread: Thread? = null
  private var keepAliveThread: Thread? = null
  private var clientReaderThread: Thread? = null

  private val writeLock = Any()
  private val commands = WatchRequestWindow()
  internal val playback = PhoneControls()

  @Volatile
  private var serverSocket: BluetoothServerSocket? = null

  @Volatile
  private var clientSocket: BluetoothSocket? = null

  @Volatile
  private var clientWriter: BufferedWriter? = null

  @Volatile
  private var lastRxElapsedMs: Long = 0L

  @Volatile
  var isWatchConnected: Boolean = false
    private set

  fun hasBluetoothPermission(context: Context): Boolean {
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
      return ContextCompat.checkSelfPermission(context, Manifest.permission.BLUETOOTH_CONNECT) ==
        PackageManager.PERMISSION_GRANTED
    }
    return true
  }

  fun isHeadphonesConnected(context: Context): Boolean {
    val am = context.getSystemService(AudioManager::class.java) ?: return false
    val devices = am.getDevices(AudioManager.GET_DEVICES_OUTPUTS)
    return devices.any { dev ->
      when (dev.type) {
        AudioDeviceInfo.TYPE_WIRED_HEADSET,
        AudioDeviceInfo.TYPE_WIRED_HEADPHONES,
        AudioDeviceInfo.TYPE_BLUETOOTH_A2DP,
        AudioDeviceInfo.TYPE_BLUETOOTH_SCO,
        AudioDeviceInfo.TYPE_USB_HEADSET,
        AudioDeviceInfo.TYPE_BLE_HEADSET -> true
        else -> false
      }
    }
  }

  fun start(context: Context) {
    val appCtx = context.applicationContext
    if (running) return
    running = true

    acceptThread = Thread({
      acceptLoop(appCtx)
    }, "SakuraLinkAccept").apply {
      isDaemon = true
      start()
    }

    keepAliveThread = Thread({
      keepAliveLoop(appCtx)
    }, "SakuraLinkKeepAlive").apply {
      isDaemon = true
      start()
    }
  }

  fun stop() {
    running = false
    try {
      serverSocket?.close()
    } catch (_: Exception) {}
    serverSocket = null
    closeClient()
    acceptThread?.interrupt()
    acceptThread = null
    keepAliveThread?.interrupt()
    keepAliveThread = null
    clientReaderThread?.interrupt()
    clientReaderThread = null
  }

  private fun closeClient(expectedSocket: BluetoothSocket? = null) {
    synchronized(writeLock) {
      if (expectedSocket != null && clientSocket !== expectedSocket) return
      try {
        clientWriter?.close()
      } catch (_: Exception) {}
      try {
        clientSocket?.close()
      } catch (_: Exception) {}
      clientWriter = null
      clientSocket = null
      val notify = isWatchConnected
      isWatchConnected = false
      if (notify) SakuraWatchBridge.emitTelemetry("""{"type":"watch_link"}""")
    }
  }

  @SuppressLint("MissingPermission")
  private fun acceptLoop(context: Context) {
    while (running) {
      if (!hasBluetoothPermission(context)) {
        try {
          Thread.sleep(3000L)
        } catch (_: InterruptedException) {
          break
        }
        continue
      }

      val mgr = context.getSystemService(BluetoothManager::class.java)
      val adapter: BluetoothAdapter? = mgr?.adapter
      if (adapter == null || !adapter.isEnabled) {
        try {
          Thread.sleep(3000L)
        } catch (_: InterruptedException) {
          break
        }
        continue
      }

      try {
        val srv = adapter.listenUsingRfcommWithServiceRecord(SERVICE_NAME, SAKURA_LINK_UUID)
        serverSocket = srv
        Log.i(TAG, "RFCOMM Server listening on UUID=$SAKURA_LINK_UUID")

        while (running && adapter.isEnabled) {
          val sock = srv.accept() ?: break
          // Non-blocking handoff: immediately close any stale socket and spawn dedicated reader thread
          attachClientSocket(context, sock)
        }
      } catch (e: Exception) {
        if (running) {
          Log.w(TAG, "RFCOMM accept loop error: ${e.message}")
        }
      } finally {
        try {
          serverSocket?.close()
        } catch (_: Exception) {}
        serverSocket = null
      }

      if (running) {
        try {
          Thread.sleep(1500L)
        } catch (_: InterruptedException) {
          break
        }
      }
    }
  }

  @SuppressLint("MissingPermission")
  private fun attachClientSocket(context: Context, sock: BluetoothSocket) {
    if (sock.remoteDevice.bondState != android.bluetooth.BluetoothDevice.BOND_BONDED) {
      sock.close()
      return
    }
    // Force-evict any previous zombie socket immediately so reconnect completes in <1s
    closeClient()
    clientReaderThread?.interrupt()

    synchronized(writeLock) {
      clientSocket = sock
      clientWriter = BufferedWriter(OutputStreamWriter(sock.outputStream, Charsets.UTF_8), RFCOMM_BUFFER_BYTES)
      lastRxElapsedMs = SystemClock.elapsedRealtime()
      isWatchConnected = true
    }
    SakuraWatchBridge.emitTelemetry("""{"type":"watch_link"}""")
    Log.i(TAG, "Watch connected via SakuraLink RFCOMM")

    val reader = Thread({
      readClientLoop(context, sock)
    }, "SakuraLinkClientReader").apply {
      isDaemon = true
      start()
    }
    clientReaderThread = reader

    // Immediately push cached clan telemetry snapshot on connect
    val cached = SakuraWatchBridge.getCachedTelemetry()
    if (!cached.isNullOrBlank()) {
      sendTelemetryJson(context, cached)
    }
  }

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
        Log.w(TAG, "RFCOMM watch line exceeded $maxChars chars — draining oversized frame")
        while (true) {
          val d = reader.read()
          if (d == -1) return null
          if (d == '\n'.code) return ""
        }
      }
    }
  }

  private fun readClientLoop(context: Context, sock: BluetoothSocket) {
    try {
      val reader = BufferedReader(InputStreamReader(sock.inputStream, Charsets.UTF_8), RFCOMM_BUFFER_BYTES)
      while (running && clientSocket === sock) {
        val line = readLineBounded(reader, MAX_LINE_CHARS) ?: break
        if (clientSocket !== sock) break
        lastRxElapsedMs = SystemClock.elapsedRealtime()
        if (line.isBlank()) continue
        handleIncomingFromWatch(context, line)
      }
    } catch (e: Exception) {
      if (clientSocket === sock) {
        Log.w(TAG, "RFCOMM client disconnected: ${e.message}")
      }
    } finally {
      closeClient(expectedSocket = sock)
      try {
        sock.close()
      } catch (_: Exception) {}
    }
  }

  private fun handleIncomingFromWatch(context: Context, line: String) {
    try {
      val obj = JSONObject(line)
      val type = obj.optString("type")
      val reqId = obj.optString("req_id", "").ifBlank { null }
      when (type) {
        "pong" -> Unit
        "ping" -> sendJson(JSONObject().put("type", "pong").put("ts", System.currentTimeMillis()).toString())
        "agent_control" -> {
          val ok = playback.apply(reqId, obj.optString("action")) {
            SakuraTtsPlayer.stop()
            SakuraWatchBridge.handleIncomingRequest(context, """{"type":"tts_stop"}""", isCommand = false)
          }
          if (ok) sendAck(reqId, "control_done") else sendError(reqId, "Недоступная команда телефона")
        }
        "tts_stop" -> {
          Log.i(TAG, "Watch barge-in: stopping TTS playback")
          SakuraTtsPlayer.stop()
          SakuraWatchBridge.handleIncomingRequest(context, line, isCommand = false)
        }
        "watch_health" -> {
          val jsListener = SakuraWatchBridge.telemetryListener
          if (SakuraWatchBridge.jsForegroundActive && jsListener != null) {
            SakuraWatchBridge.emitTelemetry(line)
          } else {
            SakuraNativeTransport.forwardWatchHealth(line)
          }
        }
        "sync" -> {
          val cached = SakuraWatchBridge.getCachedTelemetry()
          if (!cached.isNullOrBlank()) {
            sendTelemetryJson(context, cached)
          }
          SakuraWatchBridge.handleIncomingRequest(context, line, isCommand = false)
        }
        else -> {
          Log.i(TAG, "Incoming RFCOMM watch command type=$type reqId=$reqId")
          // A lost ACK can cause a repeat across a socket reconnect. ACK it again,
          // without starting another recording or resending the same paid request.
          if (!commands.claim(reqId, SystemClock.elapsedRealtime())) {
            sendAck(reqId, "accepted")
            return
          }
          // Acquire timed WakeLock so CPU does not sleep mid-processing
          SakuraClanService.acquireProcessingWakeLock(context, "rfcomm_$type", 45_000L)
          // Immediate delivery ACK back to Watch
          sendAck(reqId, "accepted")
          SakuraWatchBridge.handleIncomingRequest(context, line, isCommand = true, reqId = reqId)
        }
      }
    } catch (e: Exception) {
      Log.w(TAG, "Invalid JSON line from Watch: ${e.message}")
    }
  }

  private fun keepAliveLoop(context: Context) {
    while (running) {
      try {
        Thread.sleep(15_000L)
      } catch (_: InterruptedException) {
        break
      }
      if (!isWatchConnected) continue

      val idleMs = SystemClock.elapsedRealtime() - lastRxElapsedMs
      if (idleMs > CLIENT_RX_STALE_MS) {
        Log.w(TAG, "Watch RFCOMM silent for ${idleMs}ms — closing stale client socket")
        closeClient()
        continue
      }

      val cached = SakuraWatchBridge.getCachedTelemetry()
      if (!cached.isNullOrBlank()) {
        sendTelemetryJson(context, cached)
      }
      sendJson(JSONObject().put("type", "ping").put("ts", System.currentTimeMillis()).toString())
    }
  }

  fun sendAck(reqId: String?, status: String = "accepted"): Boolean {
    val payload = JSONObject()
      .put("type", "ack")
      .put("status", status)
      .put("ts", System.currentTimeMillis())
    if (!reqId.isNullOrBlank()) payload.put("req_id", reqId)
    if (status != "accepted") Log.i(TAG, "sendAck reqId=$reqId status=$status")
    return sendJson(payload.toString())
  }

  fun sendError(reqId: String?, message: String): Boolean {
    val payload = JSONObject()
      .put("type", "error")
      .put("message", message)
      .put("ts", System.currentTimeMillis())
    if (!reqId.isNullOrBlank()) payload.put("req_id", reqId)
    Log.w(TAG, "sendError reqId=$reqId msg=$message")
    return sendJson(payload.toString())
  }

  fun sendTelemetryJson(context: Context, telemetryJson: String): Boolean {
    return try {
      val snapshot = JSONObject(telemetryJson)
      val ready = SakuraWatchBridge.jsMicReady && snapshot.optString("vps") == "ON" &&
        SakuraWatchBridge.jsForegroundActive && SakuraWatchBridge.requestListener != null &&
        ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED
      val envelope = JSONObject()
        .put("type", "telemetry")
        .put("payload", snapshot.put("phoneMicReady", ready))
        .put("ts", System.currentTimeMillis())
        .toString()
      sendJson(envelope)
    } catch (_: Exception) {
      false
    }
  }

  fun sendReply(text: String, state: String = "speaking"): Boolean {
    val payload = JSONObject()
      .put("type", "reply")
      .put("text", text)
      .put("state", state)
      .put("ts", System.currentTimeMillis())
      .toString()
    return sendJson(payload)
  }

  fun sendState(state: String): Boolean {
    val payload = JSONObject()
      .put("type", "state")
      .put("state", state)
      .put("ts", System.currentTimeMillis())
      .toString()
    return sendJson(payload)
  }

  fun sendJson(json: String): Boolean {
    synchronized(writeLock) {
      val w = clientWriter ?: return false
      return try {
        w.write(json)
        w.write("\n")
        w.flush()
        true
      } catch (e: Exception) {
        Log.w(TAG, "RFCOMM write error: ${e.message}")
        try {
          clientSocket?.close()
        } catch (_: Exception) {}
        clientWriter = null
        clientSocket = null
        isWatchConnected = false
        SakuraWatchBridge.emitTelemetry("""{"type":"watch_link"}""")
        false
      }
    }
  }
}
