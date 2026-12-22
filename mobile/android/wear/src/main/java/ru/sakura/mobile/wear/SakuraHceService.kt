package ru.sakura.mobile.wear

import android.nfc.cardemulation.HostApduService
import android.os.Bundle
import android.util.Log
import org.json.JSONObject

/**
 * Custom HCE service for Watch <-> Galaxy A34 quick tap without interfering with Mir Pay.
 * Registered under android:category="other" in apduservice.xml.
 */
class SakuraHceService : HostApduService() {
  override fun processCommandApdu(commandApdu: ByteArray?, extras: Bundle?): ByteArray {
    if (commandApdu == null || commandApdu.size < 4) {
      return SW_WRONG_LENGTH
    }
    if (!commandApdu.contentEquals(EXPECTED_SELECT_AID)) {
      return SW_FILE_NOT_FOUND
    }
    val json = JSONObject()
      .put("app", "sakura")
      .put("node", "watch4")
      .put("ts", System.currentTimeMillis())
      .toString()
    Log.i("SakuraNFC", "HCE SELECT AID handled")
    return json.toByteArray(Charsets.UTF_8) + SW_OK
  }

  override fun onDeactivated(reason: Int) {
    Log.d("SakuraNFC", "HCE deactivated reason=$reason")
  }

  companion object {
    // 00 A4 04 00 08 F0 53 41 4B 55 52 41 01
    private val EXPECTED_SELECT_AID = byteArrayOf(
      0x00, 0xA4.toByte(), 0x04, 0x00, 0x08,
      0xF0.toByte(), 0x53, 0x41, 0x4B, 0x55, 0x52, 0x41, 0x01
    )
    private val SW_OK = byteArrayOf(0x90.toByte(), 0x00.toByte())
    private val SW_FILE_NOT_FOUND = byteArrayOf(0x6A.toByte(), 0x82.toByte())
    private val SW_WRONG_LENGTH = byteArrayOf(0x67.toByte(), 0x00.toByte())
  }
}
