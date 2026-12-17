package expo.modules.sakurawake

import org.json.JSONObject

/** Access under the transport state lock. Only a matching desktop result may start listening. */
internal class DesktopWake {
  data class Request(val id: String, val watchId: String, val target: String)
  private var pending: Request? = null

  fun begin(request: Request): Boolean {
    if (pending != null) return false
    pending = request
    return true
  }

  fun take(id: String): Request? {
    val current = pending ?: return null
    if (current.id != id) return null
    return reset()
  }

  fun reset(): Request? = pending.also { pending = null }

  companion object {
    fun target(request: JSONObject, mode: String, devices: Map<String, JSONObject>): String? {
      val target = request.optString("targetMic", if (mode == "auto") "pc" else mode)
      val explicit = request.optString("routeMode", "auto") == target
      if (!explicit && mode != "auto" && mode != target) return null
      if (target !in listOf("pc", "mostech")) return null
      val device = devices[target] ?: return null
      if (!device.optBoolean("online")) return null
      if (!explicit && mode == "auto" &&
        (target != "pc" || device.optJSONObject("stats")?.optString("presence")?.uppercase() != "AT_DESK")
      ) return null
      return target
    }

    fun confirmed(msg: JSONObject, target: String): Boolean =
      msg.optString("type") == "remote_command_ok" && msg.optString("target") == target &&
        msg.optString("status") == "done" && msg.optBoolean("ok")
  }
}

/** Ignore delayed loss of a previous default network during Wi-Fi / cellular handover. */
internal class DefaultNetwork<T : Any> {
  private var current: T? = null
  fun available(network: T): Boolean {
    if (current == network) return false
    current = network
    return true
  }
  fun lost(network: T): Boolean {
    if (current != network) return false
    current = null
    return true
  }
}
