package expo.modules.sakurawake

import android.app.Activity
import android.app.AlertDialog
import android.app.KeyguardManager
import android.content.Context
import android.media.AudioManager
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.view.WindowManager
import android.widget.Toast
import java.util.concurrent.FutureTask
import java.util.concurrent.TimeUnit

/** Grants never leave this Android installation. Only the local settings dialog writes them. */
internal object PhoneQuick {
  @Volatile var foreground: (() -> Activity?)? = null
  @Volatile var wakeListening: (() -> Boolean)? = null
  @Volatile private var generation = 0L
  @Volatile var contactEpoch = 0L
    private set
  @Volatile private var aliasesChanged = -1L

  data class Result(val effect: String, val percent: Int? = null)
  val failed = Result("failed")

  private fun prefs(ctx: Context) = ctx.getSharedPreferences("sakura_phone_quick", Context.MODE_PRIVATE)
  private fun grants(ctx: Context) = prefs(ctx).getStringSet("allowed", null).orEmpty()

  @Synchronized fun revoke(ctx: Context) {
    generation++
    clearContacts(ctx, all = true)
  }

  fun voices(ctx: Context) = prefs(ctx).getStringSet("voice", null).orEmpty()

  fun trusts(ctx: Context, contact: PhoneContact) = voices(ctx).let {
    contact.promptKey() in it || contact.voiceKey() in it
  }

  @Synchronized fun trust(ctx: Context, contact: PhoneContact, enabled: Boolean, epoch: Long) {
    if (epoch != contactEpoch) return
    // Older builds stored the fingerprint alone. Upgrade it on the next explicit change.
    val current = voices(ctx) - contact.voiceKey()
    val next = if (enabled) current + contact.promptKey() else current - contact.promptKey()
    val edit = prefs(ctx).edit().putStringSet("voice", next)
    if (!enabled) edit.putStringSet("listen", listeners(ctx) - contact.promptKey())
      .putStringSet("announce", announcements(ctx) - contact.promptKey())
      .putStringSet("short_calls", shortCalls(ctx) - contact.promptKey())
    edit.apply()
  }

  @Synchronized fun forgetContacts(ctx: Context) = clearContacts(ctx, all = false)

  private fun clearContacts(ctx: Context, all: Boolean) {
    contactEpoch++
    aliasesChanged = SystemClock.elapsedRealtime()
    val edit = prefs(ctx).edit().remove("voice").remove("prompts").remove("aliases").remove("listen").remove("announce")
      .remove("short_calls")
    if (all) edit.remove("allowed")
    edit.apply()
  }

  @Synchronized fun removeContacts(ctx: Context, shortcuts: Set<String>, speech: Set<String>,
                                   immediate: Set<String>) {
    if (shortcuts.isEmpty() && speech.isEmpty() && immediate.isEmpty()) return
    contactEpoch++
    aliasesChanged = SystemClock.elapsedRealtime()
    prefs(ctx).edit().putStringSet("voice", voices(ctx) - speech)
      .putStringSet("aliases", CallAliases.without(aliases(ctx), shortcuts))
      .putStringSet("listen", listeners(ctx) - shortcuts - speech - immediate)
      .putStringSet("announce", announcements(ctx) - shortcuts - speech - immediate)
      .putStringSet("short_calls", shortCalls(ctx) - shortcuts - speech - immediate)
      .putStringSet("prompts", prompts(ctx) - shortcuts).apply()
  }

  fun prompts(ctx: Context) = prefs(ctx).getStringSet("prompts", null).orEmpty()

  @Synchronized fun togglePrompt(ctx: Context, key: String, enabled: Boolean, epoch: Long): Boolean {
    if (epoch != contactEpoch) return false
    val current = prompts(ctx)
    if (enabled && current.size >= 24 && key !in current) return false
    val next = if (enabled) current + key else current - key
    val edit = prefs(ctx).edit().putStringSet("prompts", next)
    if (!enabled) {
      aliasesChanged = SystemClock.elapsedRealtime()
      edit.putStringSet("listen", listeners(ctx) - key)
      edit.putStringSet("announce", announcements(ctx) - key)
      edit.putStringSet("short_calls", shortCalls(ctx) - key)
      edit.putStringSet("aliases", CallAliases.without(aliases(ctx), setOf(key)))
    }
    return edit.commit()
  }

  fun aliases(ctx: Context) = prefs(ctx).getStringSet("aliases", null).orEmpty()

  fun alias(ctx: Context, req: PhoneRequest): String? =
    if (req.created <= aliasesChanged) "" else CallAliases.lookup(aliases(ctx), req.arg)

  @Synchronized fun setAlias(ctx: Context, contact: PhoneContact, label: String?, epoch: Long): Boolean {
    val key = contact.promptKey()
    if (epoch != contactEpoch || key !in prompts(ctx) || !PhoneTrusted.allowed(ctx)) return false
    val old = aliases(ctx)
    val next = if (label == null) CallAliases.without(old, setOf(key))
      else CallAliases.assign(old, contact, label) ?: return false
    contactEpoch++
    aliasesChanged = SystemClock.elapsedRealtime()
    if (prefs(ctx).edit().putStringSet("aliases", next).commit()) return true
    // commit() can update the in-memory view even on a failed disk write.
    prefs(ctx).edit().putStringSet("aliases", old).apply()
    return false
  }

  fun listeners(ctx: Context) = prefs(ctx).getStringSet("listen", null).orEmpty()
  fun announcements(ctx: Context) = prefs(ctx).getStringSet("announce", null).orEmpty()
  fun shortCalls(ctx: Context) = prefs(ctx).getStringSet("short_calls", null).orEmpty()

  fun listenOnPrompt(ctx: Context, contact: PhoneContact) = contact.promptKey().let {
    it in prompts(ctx) && it in listeners(ctx) && trusts(ctx, contact)
  }

  @Synchronized fun setListenOnPrompt(ctx: Context, contact: PhoneContact, on: Boolean, epoch: Long): Boolean {
    val key = contact.promptKey()
    if (epoch != contactEpoch || !PhoneTrusted.allowed(ctx) ||
      (on && (key !in prompts(ctx) || !trusts(ctx, contact)))) return false
    val next = if (on) listeners(ctx) + key else listeners(ctx) - key
    val edit = prefs(ctx).edit().putStringSet("listen", next)
    if (!on) edit.putStringSet("announce", announcements(ctx) - key)
      .putStringSet("short_calls", shortCalls(ctx) - key)
    if (edit.commit()) return true
    prefs(ctx).edit().putStringSet("listen", next - key)
      .putStringSet("short_calls", shortCalls(ctx) - key)
      .putStringSet("announce", announcements(ctx) - key).apply()
    return false
  }

  @Synchronized fun setAnnouncement(ctx: Context, contact: PhoneContact, on: Boolean, epoch: Long): Boolean {
    if (epoch != contactEpoch || !PhoneTrusted.allowed(ctx) || (on && !listenOnPrompt(ctx, contact))) return false
    val key = contact.promptKey()
    val next = if (on) announcements(ctx) + key else announcements(ctx) - key
    if (prefs(ctx).edit().putStringSet("announce", next).commit()) return true
    prefs(ctx).edit().putStringSet("announce", next - key).apply()
    return false
  }

  @Synchronized fun setShortCall(ctx: Context, contact: PhoneContact, on: Boolean, epoch: Long): Boolean {
    if (epoch != contactEpoch || !PhoneTrusted.allowed(ctx) || (on && !listenOnPrompt(ctx, contact))) return false
    val key = contact.promptKey()
    val next = if (on) shortCalls(ctx) + key else shortCalls(ctx) - key
    contactEpoch++
    if (prefs(ctx).edit().putStringSet("short_calls", next).commit()) return true
    prefs(ctx).edit().putStringSet("short_calls", next - key).apply()
    return false
  }

  @Synchronized private fun save(ctx: Context, epoch: Long, keys: Set<String>): Boolean {
    if (generation != epoch || !unlocked(ctx)) return false
    generation++
    prefs(ctx).edit().putStringSet("allowed", keys).apply()
    return true
  }

  fun unlocked(ctx: Context) =
    ctx.getSystemService(KeyguardManager::class.java)?.isDeviceLocked == false &&
      ctx.getSystemService(KeyguardManager::class.java)?.isKeyguardLocked == false &&
      ctx.getSystemService(PowerManager::class.java)?.isInteractive == true

  private fun appKey(ctx: Context, app: PhoneTools.App): String? {
    val component = app.intent.component ?: return null
    if (component.packageName == ctx.packageName) return null
    val info = runCatching { ctx.packageManager.getPackageInfo(component.packageName, 0) }.getOrNull()
      ?: return null
    if (info.firstInstallTime <= 0 || info.lastUpdateTime <= 0) return null
    return "app:${component.flattenToString()}:${info.firstInstallTime}:${info.lastUpdateTime}"
  }

  fun configure(host: Activity) {
    val epoch = generation
    Thread({
      val options = mutableListOf(QuickPolicy.VOLUME to "Громкость мультимедиа до 50%",
        QuickPolicy.MEDIA to "Кнопки плеера")
      val apps = runCatching { PhoneTools.apps(host) }.getOrDefault(emptyList())
      for (app in apps) {
        if (host.isDestroyed || host.isFinishing) return@Thread
        val key = appKey(host, app) ?: continue
        options.add(key to "${app.label} · ${app.packageName}")
      }
      host.runOnUiThread {
        if (host.isDestroyed || host.isFinishing || !host.hasWindowFocus() || !unlocked(host)) return@runOnUiThread
        val checked = BooleanArray(options.size) { options[it].first in grants(host) }
        fun update(keys: Set<String>) {
          val message = if (save(host, epoch, keys)) "Разрешения сохранены на телефоне"
            else "Настройки изменились. Откройте список заново."
          Toast.makeText(host, message, Toast.LENGTH_SHORT).show()
        }
        val dialog = AlertDialog.Builder(host)
          .setTitle("Без подтверждения на разблокированном телефоне")
          .setMultiChoiceItems(options.map { it.second }.toTypedArray(), checked) { _, i, on -> checked[i] = on }
          .setPositiveButton("Сохранить") { _, _ ->
            update(options.indices.filter { checked[it] }.map { options[it].first }.toSet())
          }.setNeutralButton("Запретить всё") { _, _ -> revoke(host) }
          .setNegativeButton("Отмена", null).create()
        dialog.window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        dialog.window?.decorView?.filterTouchesWhenObscured = true
        dialog.show()
      }
    }, "SakuraAppPermissions").start()
  }

  // Persist the opaque id before attempting a side effect. Never retry a failed or uncertain send.
  @Synchronized fun claim(ctx: Context, id: String): Boolean {
    val store = prefs(ctx)
    val ids = QuickPolicy.recent(store.getString("recent", "").orEmpty(), id) ?: return false
    return store.edit().putString("recent", ids).commit()
  }

  private fun allowed(ctx: Context, req: PhoneRequest, key: String? = null) =
    QuickPolicy.allow(req, grants(ctx), SakuraNativeTransport.isPhoneRequestActive(req),
      unlocked(ctx), SystemClock.elapsedRealtime(), key)

  /** null means the ordinary confirmation is still required. A failed operation is never offered twice. */
  fun dispatch(ctx: Context, req: PhoneRequest): Result? {
    if (!req.quick) return null
    if (req.id in prefs(ctx).getString("recent", "").orEmpty().split('|')) return failed
    if (req.action == QuickPolicy.APP) return launchApp(ctx, req)
    if (!allowed(ctx, req)) return null
    val audio = ctx.getSystemService(AudioManager::class.java) ?: return null
    val stream = AudioManager.STREAM_MUSIC
    val max = audio.getStreamMaxVolume(stream)
    if (max !in 1..100000 || audio.mode != AudioManager.MODE_NORMAL) return null
    if (req.action == QuickPolicy.MEDIA) {
      if (req.arg != "pause" && audio.getStreamVolume(stream) > max / 2) return null
      if (!claim(ctx, req.id) || !allowed(ctx, req)) return failed
      PhoneTools.media(ctx, req.arg)
      return Result("media_dispatched")
    }
    if (audio.isVolumeFixed) return null
    val target = QuickPolicy.volumeIndex(max, req.arg.toInt())
    if (!claim(ctx, req.id) || !allowed(ctx, req)) return failed
    if (audio.getStreamMaxVolume(stream) != max) return failed
    audio.setStreamVolume(stream, target, AudioManager.FLAG_SHOW_UI)
    if (audio.getStreamVolume(stream) != target || audio.getStreamMaxVolume(stream) != max) return failed
    return Result("volume_set", (target * 100 + max / 2) / max)
  }

  private fun launchApp(ctx: Context, req: PhoneRequest): Result? {
    if (!SakuraNativeTransport.phoneUiActive() || foreground == null ||
        grants(ctx).none { it.startsWith("app:") } || !unlocked(ctx)) return null
    val app = PhoneTools.apps(ctx, req.arg).singleOrNull() ?: return null
    if (!PhoneRequest.exactApp(req.arg, app.label)) return null
    val key = appKey(ctx, app) ?: return null
    if (!allowed(ctx, req, key)) return null
    if (!claim(ctx, req.id)) return failed
    // The WebSocket listener runs on an OkHttp worker. Only the visible Activity may launch.
    val task = FutureTask<Result?> {
      val host = foreground?.invoke()
      when {
        !SakuraNativeTransport.phoneUiActive() || host == null || host.isDestroyed ||
          host.isFinishing || !host.hasWindowFocus() -> null
        appKey(ctx, app) != key || !allowed(ctx, req, key) -> failed
        else -> {
          host.startActivity(app.intent)
          Result("app_dispatched")
        }
      }
    }
    if (Looper.getMainLooper() == Looper.myLooper()) task.run()
    else Handler(Looper.getMainLooper()).post(task)
    return try { task.get(1, TimeUnit.SECONDS) }
    finally { task.cancel(false) }
  }
}
