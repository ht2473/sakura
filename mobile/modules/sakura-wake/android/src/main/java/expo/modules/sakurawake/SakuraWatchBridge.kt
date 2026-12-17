package expo.modules.sakurawake

import android.content.Context
import android.util.Log
import org.json.JSONObject
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit

/**
 * Bridges Galaxy Watch 4 RFCOMM traffic with React Native JS AND SakuraNativeTransport.
 *
 * Wave M1 guaranteed delivery:
 * - If JS is dead/frozen (requestListener == null) OR JS is in background -> immediately routes
 *   watch commands directly to SakuraNativeTransport (Kotlin OkHttp + Noise IK).
 * - If JS is foreground and attached -> forwards to JS and starts a 500ms ACK deadline; if JS
 *   does not call ackFromJs(reqId) within 500ms, immediately falls back to SakuraNativeTransport!
 */
object SakuraWatchBridge {
  private const val TAG = "SakuraWatch"
  @Volatile private var lastTelemetry: String? = null
  private const val JS_ACK_DEADLINE_MS = 500L

  private val fallbackScheduler = Executors.newSingleThreadScheduledExecutor { r ->
    Thread(r, "SakuraJsAckWatchdog").apply { isDaemon = true }
  }
  private val pendingJsAcks = ConcurrentHashMap<String, ScheduledFuture<*>>()

  @Volatile
  var jsForegroundActive: Boolean = false
    set(value) {
      field = value
      if (!value) jsMicReady = false
    }

  @Volatile
  var jsMicReady: Boolean = false
    private set

  @Volatile
  var requestListener: ((String) -> Unit)? = null

  @Volatile
  var telemetryListener: ((String) -> Unit)? = null

  // Session-specific presence and active window must never survive a process restart.
  fun getCachedTelemetry(): String? = lastTelemetry

  fun ackFromJs(reqId: String): Boolean {
    // Removing the entry transfers ownership. A late JS callback must yield to native.
    val pending = pendingJsAcks.remove(reqId) ?: return false
    pending.cancel(false)
    return true
  }

  fun handleIncomingRequest(
    context: Context,
    json: String,
    isCommand: Boolean = true,
    reqId: String? = null
  ) {
    val appCtx = context.applicationContext
    val listener = requestListener

    if (!isCommand) {
      if (listener != null) {
        try {
          listener.invoke(json)
        } catch (_: Exception) {}
      } else {
        try {
          val obj = JSONObject(json)
          if (obj.optString("type") == "sync" || obj.optString("kind") == "sync") {
            val cached = getCachedTelemetry()
            if (!cached.isNullOrBlank()) sendTelemetry(appCtx, cached)
          }
        } catch (_: Exception) {}
      }
      return
    }

    // If JS is absent or not in foreground -> straight to native Kotlin VPS transport (0ms delay!)
    if (listener == null || !jsForegroundActive) {
      Log.i(TAG, "Routing watch command directly to SakuraNativeTransport (listener=${listener != null}, jsFg=$jsForegroundActive)")
      SakuraNativeTransport.handleWatchCommandNatively(appCtx, json)
      return
    }

    // JS is foreground: inject internal ack id and give JS 500ms to claim the request
    val ackId = reqId ?: "js_${UUID.randomUUID().toString().take(8)}"
    val jsonForJs = try {
      val obj = JSONObject(json)
      if (!obj.has("req_id")) obj.put("req_id", ackId)
      obj.toString()
    } catch (_: Exception) {
      json
    }

    val future = fallbackScheduler.schedule({
      if (pendingJsAcks.remove(ackId) != null) {
        Log.w(TAG, "JS missed ${JS_ACK_DEADLINE_MS}ms ACK deadline for $ackId — falling back to SakuraNativeTransport!")
        SakuraNativeTransport.handleWatchCommandNatively(appCtx, json)
      }
    }, JS_ACK_DEADLINE_MS, TimeUnit.MILLISECONDS)
    pendingJsAcks[ackId] = future

    try {
      listener.invoke(jsonForJs)
    } catch (e: Exception) {
      Log.w(TAG, "JS listener threw for $ackId (${e.message}) — immediate native fallback")
      if (ackFromJs(ackId)) SakuraNativeTransport.handleWatchCommandNatively(appCtx, json)
    }
  }

  fun emitTelemetry(json: String) {
    telemetryListener?.invoke(json)
  }

  fun sendJsTelemetry(context: Context, json: String): Boolean {
    jsMicReady = jsForegroundActive && JSONObject(json).optBoolean("phoneMicReady", false)
    // In the background the native socket owns the current device list.
    if (!jsForegroundActive && SakuraNativeTransport.isRegistered) return false
    return sendTelemetry(context, json)
  }

  fun sendTelemetry(context: Context, json: String): Boolean {
    lastTelemetry = json
    val sent = SakuraLinkServer.sendTelemetryJson(context, json)
    if (sent) {
      Log.d("SakuraLink", "Sent clan telemetry snapshot over Bluetooth RFCOMM")
    }
    return sent
  }

  fun sendReply(text: String, state: String = "speaking"): Boolean {
    val sent = SakuraLinkServer.sendReply(text, state)
    if (sent) {
      Log.i("SakuraLink", "Sent reply to Watch over Bluetooth RFCOMM (${text.take(60)})")
    }
    return sent
  }

  fun sendError(reqId: String?, message: String): Boolean =
    SakuraLinkServer.sendError(reqId, message)

  fun sendState(state: String): Boolean = SakuraLinkServer.sendState(state)
}
