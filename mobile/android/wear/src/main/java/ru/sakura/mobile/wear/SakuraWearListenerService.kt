package ru.sakura.mobile.wear

import android.util.Log
import com.google.android.gms.wearable.DataEvent
import com.google.android.gms.wearable.DataEventBuffer
import com.google.android.gms.wearable.DataMapItem
import com.google.android.gms.wearable.MessageEvent
import com.google.android.gms.wearable.WearableListenerService
import org.json.JSONObject

class SakuraWearListenerService : WearableListenerService() {

    override fun onCreate() {
        super.onCreate()
        ClanTelemetryStore.init(applicationContext)
    }

    override fun onDataChanged(dataEvents: DataEventBuffer) {
        for (event in dataEvents) {
            if (event.type == DataEvent.TYPE_CHANGED && event.dataItem.uri.path == "/sakura/telemetry") {
                val dataMap = DataMapItem.fromDataItem(event.dataItem).dataMap
                val payload = dataMap.getString("payload")
                if (!payload.isNullOrBlank()) {
                    Log.i(TAG, "Received /sakura/telemetry (${payload.length} chars)")
                    ClanTelemetryStore.updateFromDataMapJson(applicationContext, payload)
                }
            }
        }
    }

    override fun onMessageReceived(messageEvent: MessageEvent) {
        if (messageEvent.path == "/sakura/watch/reply") {
            val raw = String(messageEvent.data, Charsets.UTF_8)
            Log.i(TAG, "Received /sakura/watch/reply from ${messageEvent.sourceNodeId}")
            val text = try {
                val obj = JSONObject(raw)
                obj.optString("text", obj.optString("reply", raw))
            } catch (_: Throwable) {
                raw
            }
            ClanTelemetryStore.updateReply(applicationContext, text, "speaking")
        }
    }

    companion object {
        private const val TAG = "SakuraWear"
    }
}
