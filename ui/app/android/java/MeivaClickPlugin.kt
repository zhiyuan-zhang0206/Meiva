package com.meiva.app

import android.app.Activity
import android.content.Context
import android.content.Intent
import android.webkit.WebView
import app.tauri.annotation.Command
import app.tauri.annotation.InvokeArg
import app.tauri.annotation.TauriPlugin
import app.tauri.plugin.Invoke
import app.tauri.plugin.JSObject
import app.tauri.plugin.Plugin

@InvokeArg
class RememberNotificationArgs {
    var id: Int = Int.MIN_VALUE
    lateinit var tag: String
    lateinit var agent: String
}

/**
 * Captures notification taps because the upstream notification plugin's event
 * can be lost before JavaScript starts on a cold launch. The tap intent is the
 * only reliable signal, so the bridge consumes this mailbox once it is ready.
 *
 * The tap intent carries only the numeric notification id, so the tag and
 * agent UUID of each shown notification are persisted by id before the
 * notification is posted. The lookup survives process death for a cold launch.
 */
@TauriPlugin
class MeivaClickPlugin(private val activity: Activity) : Plugin(activity) {
    private companion object {
        const val PREFERENCES_NAME = "meiva.notification_clicks"
        const val NOTIFICATION_ID_EXTRA = "NotificationId"
        const val PAYLOAD_SEPARATOR = "\n"
    }

    private val prefs =
        activity.applicationContext.getSharedPreferences(PREFERENCES_NAME, Context.MODE_PRIVATE)
    private var pendingClick: Pair<String, String>? = null

    override fun load(webView: WebView) {
        super.load(webView)
        capture(activity.intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        capture(intent)
    }

    @Command
    fun remember(invoke: Invoke) {
        val args = try {
            invoke.parseArgs(RememberNotificationArgs::class.java)
        } catch (_: Exception) {
            invoke.reject("invalid notification payload")
            return
        }
        if (
            args.id == Int.MIN_VALUE ||
                args.tag.isBlank() ||
                args.agent.isBlank() ||
                args.tag.contains(PAYLOAD_SEPARATOR) ||
                args.agent.contains(PAYLOAD_SEPARATOR)
        ) {
            invoke.reject("invalid notification payload")
            return
        }
        val stored = args.tag + PAYLOAD_SEPARATOR + args.agent
        if (!prefs.edit().putString(args.id.toString(), stored).commit()) {
            invoke.reject("could not store the notification payload")
            return
        }
        invoke.resolve()
    }

    private fun capture(intent: Intent) {
        if (intent.action != Intent.ACTION_MAIN) return
        val id = intent.getIntExtra(NOTIFICATION_ID_EXTRA, Int.MIN_VALUE)
        if (id == Int.MIN_VALUE) return
        val stored = prefs.getString(id.toString(), null) ?: return
        val parts = stored.split(PAYLOAD_SEPARATOR, limit = 2)
        if (parts.size != 2 || parts[0].isEmpty() || parts[1].isEmpty()) return
        pendingClick = Pair(parts[0], parts[1])
    }

    @Command
    fun takePendingClick(invoke: Invoke) {
        val result = JSObject()
        val click = pendingClick
        pendingClick = null
        if (click != null) {
            result.put("tag", click.first)
            result.put("agent", click.second)
        }
        invoke.resolve(result)
    }
}
