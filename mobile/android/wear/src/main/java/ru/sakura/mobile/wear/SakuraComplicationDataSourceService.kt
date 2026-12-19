package ru.sakura.mobile.wear

import android.app.PendingIntent
import android.content.Intent
import androidx.wear.watchface.complications.data.ComplicationData
import androidx.wear.watchface.complications.data.ComplicationType
import androidx.wear.watchface.complications.data.PlainComplicationText
import androidx.wear.watchface.complications.data.ShortTextComplicationData
import androidx.wear.watchface.complications.datasource.ComplicationRequest
import androidx.wear.watchface.complications.datasource.SuspendingComplicationDataSourceService

class SakuraComplicationDataSourceService : SuspendingComplicationDataSourceService() {

    override fun getPreviewData(type: ComplicationType): ComplicationData? {
        if (type != ComplicationType.SHORT_TEXT) return null
        return ShortTextComplicationData.Builder(
            text = PlainComplicationText.Builder("PC 18%").build(),
            contentDescription = PlainComplicationText.Builder("Sakura Clan Status").build(),
        ).build()
    }

    override suspend fun onComplicationRequest(request: ComplicationRequest): ComplicationData? {
        if (request.complicationType != ComplicationType.SHORT_TEXT) return null
        ClanTelemetryStore.init(applicationContext)
        val snap = ClanTelemetryStore.state.value
        val sortedIds = ClanTelemetryStore.registerComplicationInstance(
            applicationContext,
            request.complicationInstanceId,
        )
        val idx = sortedIds.indexOf(request.complicationInstanceId).coerceAtLeast(0)
        val label = when (idx % 4) {
            0 -> snap.pcShortText()
            1 -> snap.a34ShortText()
            2 -> snap.vpsShortText()
            else -> snap.statusShortText()
        }
        val tapIntent = Intent(applicationContext, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP
            putExtra("autoListen", true)
        }
        val tapPending = PendingIntent.getActivity(
            applicationContext,
            request.complicationInstanceId,
            tapIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        return ShortTextComplicationData.Builder(
            text = PlainComplicationText.Builder(label).build(),
            contentDescription = PlainComplicationText.Builder("Sakura $label").build(),
        )
            .setTapAction(tapPending)
            .build()
    }
}
