package expo.modules.sakurawake

import android.app.SearchManager
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.provider.CalendarContract

/** No remote intent strings, package names, components or URI grants. */
internal object PhoneHandoff {
  private const val CREATE_NOTE = "com.google.android.gms.actions.CREATE_NOTE"
  private const val NOTE_TEXT = "com.google.android.gms.actions.extra.TEXT"
  enum class Mode(val label: String) {
    SEARCH("Поиск"), MAP("Поиск на карте"), WEB("Поиск в интернете"), NOTE("Создание заметки"),
    SHARE("Передача текста"), MAIL("Черновик письма"), MANUAL("Открыть без передачи запроса"),
    RESULTS("Показать результаты"), EVENT("Черновик события")
  }

  class Request(val action: String, val app: String, val text: String, val draft: MailDraft? = null,
                val event: CalendarDraft? = null,
                val links: List<PhoneLink>? = if (action == "phone.search") PhoneLink.forSearch(app, text) else null) {
    fun modes(): List<Mode> = if (links != null) listOf(Mode.RESULTS) else when (action) {
      "phone.search" -> listOf(Mode.SEARCH, Mode.MAP, Mode.WEB)
      "phone.share" -> listOf(Mode.SHARE)
      "phone.note" -> listOf(Mode.NOTE)
      "phone.mail" -> listOf(Mode.MAIL)
      "phone.event", "phone.event_place" -> listOf(Mode.EVENT)
      else -> emptyList()
    }

    fun matches(label: String, pkg: String) = app == "*" || PhoneRequest.matchesApp(app, label) ||
      (pkg == "com.google.android.apps.maps" && PhoneRequest.matchesApp(app, "Google Maps"))

    fun namedExactly(label: String) = app != "*" && PhoneRequest.exactApp(app, label)

    fun intent(mode: Mode, link: PhoneLink? = null): Intent = when (mode) {
      Mode.RESULTS -> {
        require(link != null && links?.contains(link) == true)
        if (link.url == null) {
          Intent(Intent.ACTION_PROCESS_TEXT).setType("text/plain")
            .putExtra(Intent.EXTRA_PROCESS_TEXT, text).putExtra(Intent.EXTRA_PROCESS_TEXT_READONLY, true)
        } else Intent(Intent.ACTION_VIEW, Uri.parse(link.url)).apply {
          if (link.isBrowser) addCategory(Intent.CATEGORY_BROWSABLE)
        }
      }
      Mode.SEARCH -> Intent(Intent.ACTION_SEARCH).putExtra(SearchManager.QUERY, text)
      Mode.EVENT -> Intent(Intent.ACTION_INSERT, CalendarContract.Events.CONTENT_URI).apply {
        val item = checkNotNull(event)
        putExtra(CalendarContract.Events.TITLE, item.title)
        item.place?.let { putExtra(CalendarContract.Events.EVENT_LOCATION, it) }
        putExtra(CalendarContract.EXTRA_EVENT_BEGIN_TIME, item.start)
        putExtra(CalendarContract.EXTRA_EVENT_END_TIME, item.end)
      }
      Mode.WEB -> Intent(Intent.ACTION_WEB_SEARCH).putExtra(SearchManager.QUERY, text)
      Mode.MAP -> Intent(Intent.ACTION_VIEW, Uri.parse("geo:0,0?q=" + Uri.encode(text)))
      Mode.NOTE -> Intent(CREATE_NOTE).setType("text/plain").putExtra(NOTE_TEXT, text)
      Mode.SHARE -> Intent(Intent.ACTION_SEND).setType("text/plain").putExtra(Intent.EXTRA_TEXT, text)
      Mode.MAIL -> Intent(Intent.ACTION_SENDTO, Uri.parse("mailto:")).apply {
        val message = checkNotNull(draft)
        message.recipient?.let { putExtra(Intent.EXTRA_EMAIL, arrayOf(it)) }
        putExtra(Intent.EXTRA_SUBJECT, message.subject)
        putExtra(Intent.EXTRA_TEXT, message.body)
      }
      Mode.MANUAL -> Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER)
    }
  }

  data class Target(val label: String, val component: ComponentName, val mode: Mode,
                    val installed: Long, val updated: Long, val link: PhoneLink? = null) {
    val title get() = link?.title ?: mode.label
  }

  fun from(req: PhoneRequest): Request = when (req.action) {
    "phone.note" -> Request(req.action, "*", req.arg)
    "phone.mail" -> checkNotNull(MailDraft.parse(req.arg)).let { Request(req.action, "*", it.preview, it) }
    "phone.route" -> checkNotNull(PhoneRoute.parse(req.arg)).let { Request(req.action, "*", it.preview, links = it.links) }
    "phone.event", "phone.event_place" -> checkNotNull(req.event).let { Request(req.action, "*", it.preview, event = it) }
    "phone.search", "phone.share" ->
      Request(req.action, req.arg.substringBefore('\n').trim(), req.arg.substringAfter('\n').trim())
    else -> error("Not an application request")
  }

  private fun resolve(ctx: Context, req: Request, mode: Mode, pkgFilter: String? = null,
                      link: PhoneLink? = null, mime: String? = null): List<Target> {
    val pm = ctx.packageManager
    val intent = when (mode) {
      Mode.MAIL -> Intent(Intent.ACTION_SENDTO, Uri.parse("mailto:"))
      Mode.EVENT -> Intent(Intent.ACTION_INSERT, CalendarContract.Events.CONTENT_URI)
      Mode.SHARE -> Intent(Intent.ACTION_SEND).setType(mime ?: "text/plain")
      else -> req.intent(mode, link)
    }
    intent.setPackage(pkgFilter)
    // Searchable activities commonly omit CATEGORY_DEFAULT.
    val flags = when (mode) {
      Mode.SHARE, Mode.MAP, Mode.MAIL, Mode.RESULTS, Mode.EVENT -> PackageManager.MATCH_DEFAULT_ONLY
      else -> 0
    }
    return pm.queryIntentActivities(intent, flags).mapNotNull { item ->
      val info = item.activityInfo
      val pkg = info.packageName
      if (pkgFilter != null && pkgFilter != pkg) return@mapNotNull null
      if (link != null && !link.accepts(pkg, info.name)) return@mapNotNull null
      if (!info.exported || !info.enabled || !info.applicationInfo.enabled || pkg == ctx.packageName ||
          (info.permission != null && ctx.checkSelfPermission(info.permission) != PackageManager.PERMISSION_GRANTED))
        return@mapNotNull null
      val label = info.applicationInfo.loadLabel(pm).toString().trim()
      if (label.length !in 1..80 || label.any { it.isISOControl() || it.category == CharCategory.FORMAT ||
          it.category == CharCategory.LINE_SEPARATOR || it.category == CharCategory.PARAGRAPH_SEPARATOR } ||
          (link == null && !req.matches(label, pkg))) return@mapNotNull null
      val app = runCatching { pm.getPackageInfo(pkg, 0) }.getOrNull() ?: return@mapNotNull null
      if (app.firstInstallTime <= 0 || app.lastUpdateTime <= 0) return@mapNotNull null
      Target(label, ComponentName(pkg, info.name), mode, app.firstInstallTime, app.lastUpdateTime, link)
    }.distinctBy { it.component.packageName }
  }

  /** Resolve with a type alone. No document or URI is attached until the owner confirms the target. */
  fun attachments(ctx: Context, app: AttachmentApp, mime: String): List<Target> {
    if (mime !in PhoneTools.supported) return emptyList()
    val probe = Request("phone.sendfile", "*", "")
    return app.packages.flatMap { resolve(ctx, probe, Mode.SHARE, it, mime = mime) }
  }

  fun calendarAvailable(ctx: Context) =
    resolve(ctx, Request("phone.event", "*", ""), Mode.EVENT).isNotEmpty()

  fun searchAvailable(ctx: Context, app: String): Boolean {
    val probe = Request("phone.search", app, "1")
    return probe.links.orEmpty().any { link ->
      !link.browserFallback && resolve(ctx, probe, Mode.RESULTS, link.pkg, link).isNotEmpty()
    }
  }

  fun choices(ctx: Context, req: Request): List<Target> {
    req.links?.let { links ->
      fun candidates(fallback: Boolean) = links.filter { it.browserFallback == fallback }
        .flatMap { resolve(ctx, req, Mode.RESULTS, it.pkg, it) }
      return candidates(false).ifEmpty { candidates(true) }
    }
    val supported = req.modes().flatMap { resolve(ctx, req, it) }
    val choices = when {
      supported.isNotEmpty() -> supported
      req.action == "phone.search" && req.app != "*" -> resolve(ctx, req, Mode.MANUAL)
      req.action == "phone.note" -> resolve(ctx, req, Mode.SHARE)
      else -> emptyList()
    }
    return choices.sortedWith(compareBy({ it.label.lowercase() }, { it.mode }))
  }

  /** Re-resolve after local confirmation. Never substitute a different package or activity. */
  fun recheck(ctx: Context, req: Request, selected: Target): Intent? {
    if (selected !in resolve(ctx, req, selected.mode, selected.component.packageName, selected.link)) return null
    return req.intent(selected.mode, selected.link).setComponent(selected.component)
  }
}
