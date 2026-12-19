package ru.sakura.mobile.wear

import android.content.ComponentName
import android.content.Context
import android.net.Uri
import android.os.BatteryManager
import android.util.Log
import androidx.wear.watchface.complications.datasource.ComplicationDataSourceUpdateRequester
import com.google.android.gms.wearable.DataMapItem
import com.google.android.gms.wearable.Wearable
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.tasks.await
import org.json.JSONObject

data class ClanTelemetry(
    val a34Online: Boolean = false,
    val a34Bat: Int = -1,
    val vpsOnline: Boolean = false,
    val vpsPing: Int = -1,
    val pcOnline: Boolean = false,
    val pcCpu: Int = -1,
    val pcTemp: Int = -1,
    val sakuraState: String = "idle",
    val lastReply: String = "",
    val watchBat: Int = -1,
    val heartRate: Int = 0,
    val steps: Int = 0,
    val nearbyNodeCount: Int = 0,
    val updatedAt: Long = 0L,
) {
    fun pcShortText(): String = when {
        pcOnline && pcCpu >= 0 -> "PC ${pcCpu}%"
        pcOnline -> "PC ON"
        else -> "PC OFF"
    }

    fun a34ShortText(): String = when {
        a34Online && a34Bat >= 0 -> "A34 ${a34Bat}%"
        a34Online -> "A34 ON"
        else -> "A34 OFF"
    }

    fun vpsShortText(): String = when {
        vpsOnline && vpsPing >= 0 -> "VPS ${vpsPing}ms"
        vpsOnline -> "VPS ON"
        else -> "VPS OFF"
    }

    fun statusShortText(): String = when {
        a34Online && vpsOnline -> "SAKURA - ONLINE"
        a34Online -> "A34 LINKED"
        else -> "STANDBY"
    }
}

object ClanTelemetryStore {
    private const val TAG = "SakuraWatch"
    private const val PREFS = "sakura_wear_prefs"
    private const val KEY_PAYLOAD = "last_telemetry_payload"
    private const val KEY_REPLY = "last_reply"
    private const val KEY_COMP_IDS = "complication_instance_ids"

    private val _state = MutableStateFlow(ClanTelemetry())
    val state: StateFlow<ClanTelemetry> = _state.asStateFlow()

    @Volatile
    private var initialized = false

    fun init(context: Context) {
        val appCtx = context.applicationContext
        val watchBat = readWatchBattery(appCtx)
        if (!initialized) {
            initialized = true
            val prefs = appCtx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            val cached = prefs.getString(KEY_PAYLOAD, null)
            val cachedReply = prefs.getString(KEY_REPLY, "") ?: ""
            if (!cached.isNullOrBlank()) {
                applyPayloadJson(appCtx, cached, persist = false)
            }
            _state.value = _state.value.copy(
                watchBat = watchBat,
                lastReply = _state.value.lastReply.ifBlank { cachedReply },
            )
            Log.i(TAG, "Watch battery read from BatteryManager: $watchBat%")
            Log.i(TAG, "Restored clan telemetry from SharedPreferences")
        } else {
            _state.value = _state.value.copy(watchBat = watchBat)
        }
    }

    fun readWatchBattery(context: Context): Int {
        return try {
            val bm = context.getSystemService(Context.BATTERY_SERVICE) as? BatteryManager
            val pct = bm?.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY) ?: -1
            if (pct in 0..100) pct else _state.value.watchBat
        } catch (_: Throwable) {
            _state.value.watchBat
        }
    }

    fun updateFromDataMapJson(context: Context, jsonStr: String) {
        applyPayloadJson(context.applicationContext, jsonStr, persist = true)
        requestComplicationUpdates(context.applicationContext)
    }

    fun updateReply(context: Context, replyText: String, newState: String = "speaking") {
        val appCtx = context.applicationContext
        appCtx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_REPLY, replyText)
            .apply()
        _state.value = _state.value.copy(
            lastReply = replyText,
            sakuraState = newState,
            a34Online = true,
            updatedAt = System.currentTimeMillis(),
        )
        requestComplicationUpdates(appCtx)
    }

    fun setLocalState(stateName: String) {
        _state.value = _state.value.copy(sakuraState = stateName)
    }

    fun registerComplicationInstance(context: Context, instanceId: Int): List<Int> {
        val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        val raw = prefs.getString(KEY_COMP_IDS, "") ?: ""
        val ids = raw.split(",").mapNotNull { it.trim().toIntOrNull() }.toMutableSet()
        if (ids.add(instanceId)) {
            val sorted = ids.sorted()
            prefs.edit().putString(KEY_COMP_IDS, sorted.joinToString(",")).apply()
            return sorted
        }
        return ids.sorted()
    }

    fun requestComplicationUpdates(context: Context) {
        try {
            ComplicationDataSourceUpdateRequester.create(
                context,
                ComponentName(context, SakuraComplicationDataSourceService::class.java),
            ).requestUpdateAll()
        } catch (t: Throwable) {
            Log.w(TAG, "Failed to request complication update: ${t.message}")
        }
    }

    suspend fun syncWithPhone(context: Context) {
        val appCtx = context.applicationContext
        init(appCtx)
        // 1. Read existing DataItems from Wear Data Layer cache
        try {
            val items = Wearable.getDataClient(appCtx)
                .getDataItems(Uri.parse("wear://*/sakura/telemetry"))
                .await()
            val count = items.count
            for (item in items) {
                val map = DataMapItem.fromDataItem(item).dataMap
                val payload = map.getString("payload")
                if (!payload.isNullOrBlank()) {
                    applyPayloadJson(appCtx, payload, persist = true)
                }
            }
            items.release()
            Log.i(TAG, "Loaded existing clan telemetry from Data Layer items=$count")
        } catch (t: Throwable) {
            Log.w(TAG, "getDataItems failed: ${t.message}")
        }

        // 2. Discover Bluetooth-connected nodes (prefer isNearby == true) and request fresh sync
        sendWatchRequest(appCtx, JSONObject().put("type", "sync").toString())
    }

    suspend fun sendVoiceCommand(context: Context, text: String): Boolean {
        val payload = JSONObject()
            .put("type", "voice")
            .put("text", text)
            .put("source", "watch4")
            .put("ts", System.currentTimeMillis())
            .toString()
        return sendWatchRequest(context.applicationContext, payload)
    }

    suspend fun sendWatchRequest(context: Context, jsonPayload: String): Boolean {
        val appCtx = context.applicationContext
        return try {
            val nodes = Wearable.getNodeClient(appCtx).connectedNodes.await()
            val nearby = nodes.filter { it.isNearby }
            val targets = nearby.ifEmpty { nodes }
            _state.value = _state.value.copy(
                nearbyNodeCount = nearby.size,
                a34Online = targets.isNotEmpty() || _state.value.a34Online,
            )
            Log.i(TAG, "Connected Data Layer nodes=${nodes.size}, nearbyBT=${nearby.size}")
            if (targets.isEmpty()) {
                return false
            }
            val bytes = jsonPayload.toByteArray(Charsets.UTF_8)
            for (node in targets) {
                Wearable.getMessageClient(appCtx)
                    .sendMessage(node.id, "/sakura/watch/request", bytes)
                    .await()
                Log.i(TAG, "Sent /sakura/watch/request to node=${node.id} (nearby=${node.isNearby})")
            }
            true
        } catch (t: Throwable) {
            Log.w(TAG, "sendWatchRequest error: ${t.message}")
            false
        }
    }

    private fun applyPayloadJson(context: Context, jsonStr: String, persist: Boolean) {
        try {
            val obj = JSONObject(jsonStr)
            val prev = _state.value
            val a34Str = obj.optString("a34", "")
            val vpsStr = obj.optString("vps", "")
            val pcStr = obj.optString("pc", "")

            val a34Online = if (obj.has("a34Online")) obj.optBoolean("a34Online")
            else if (a34Str.isNotEmpty()) a34Str.equals("ON", true) || a34Str.equals("true", true)
            else true

            val vpsOnline = if (obj.has("vpsOnline")) obj.optBoolean("vpsOnline")
            else vpsStr.equals("ON", true) || vpsStr.equals("true", true)

            val pcOnline = if (obj.has("pcOnline")) obj.optBoolean("pcOnline")
            else pcStr.equals("ON", true) || pcStr.equals("true", true)

            val updated = prev.copy(
                a34Online = a34Online,
                a34Bat = obj.optInt("a34Bat", obj.optInt("battery", prev.a34Bat)),
                vpsOnline = vpsOnline,
                vpsPing = obj.optInt("vpsPing", prev.vpsPing),
                pcOnline = pcOnline,
                pcCpu = obj.optInt("pcCpu", prev.pcCpu),
                pcTemp = obj.optInt("pcTemp", prev.pcTemp),
                sakuraState = obj.optString("sakuraState", prev.sakuraState).ifBlank { prev.sakuraState },
                lastReply = obj.optString("lastReply", prev.lastReply),
                watchBat = readWatchBattery(context),
                updatedAt = obj.optLong("updatedAt", System.currentTimeMillis()),
            )
            _state.value = updated
            if (persist) {
                context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
                    .edit()
                    .putString(KEY_PAYLOAD, jsonStr)
                    .apply()
            }
        } catch (t: Throwable) {
            Log.w(TAG, "Failed to parse telemetry JSON: ${t.message}")
        }
    }
}
