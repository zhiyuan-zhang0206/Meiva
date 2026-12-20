package com.meiva.app

import android.app.Activity
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.webkit.WebView
import app.tauri.annotation.Command
import app.tauri.annotation.InvokeArg
import app.tauri.annotation.TauriPlugin
import app.tauri.plugin.Invoke
import app.tauri.plugin.JSObject
import app.tauri.plugin.Plugin

@InvokeArg
class RenderNotificationArgs {
    lateinit var mode: String
    lateinit var tag: String
    lateinit var agent: String
    lateinit var title: String
    lateinit var body: String
}

@TauriPlugin
class MeivaClickPlugin(private val activity: Activity) : Plugin(activity) {
    private companion object {
        const val NOTIFICATION_ID = 0
        const val TAP_ACTION = "com.meiva.app.OPEN_NOTIFICATION"
        const val ALERT_CHANNEL = "default"
        const val QUIET_CHANNEL = "meiva_updates"
    }

    private val manager = requireNotNull(activity.getSystemService(NotificationManager::class.java))
    private var pendingClick: Pair<String, String>? = null
    private var webView: WebView? = null

    override fun load(webView: WebView) {
        super.load(webView)
        this.webView = webView
        capture(activity.intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        if (capture(intent)) {
            webView?.evaluateJavascript("window.dispatchEvent(new Event('meiva-notification-tap'));", null)
        }
    }

    private fun capture(intent: Intent): Boolean {
        if (intent.action != TAP_ACTION) return false
        val tag = intent.getStringExtra(MeivaNotificationContract.TAG_KEY) ?: return false
        val agent = intent.getStringExtra(MeivaNotificationContract.AGENT_KEY) ?: return false
        pendingClick = Pair(tag, agent)
        intent.removeExtra(MeivaNotificationContract.TAG_KEY)
        intent.removeExtra(MeivaNotificationContract.AGENT_KEY)
        return true
    }

    private fun tap(args: RenderNotificationArgs): PendingIntent {
        // Android compares intent data for identity and ignores extras.
        val intent = Intent(activity, activity.javaClass)
            .setAction(TAP_ACTION)
            .setData(Uri.Builder().scheme("meiva-notification").authority("tap").appendPath(args.tag).build())
            .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP)
            .putExtra(MeivaNotificationContract.TAG_KEY, args.tag)
            .putExtra(MeivaNotificationContract.AGENT_KEY, args.agent)
        return PendingIntent.getActivity(
            activity, 0, intent, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
    }

    @Suppress("DEPRECATION")
    private fun post(args: RenderNotificationArgs, quiet: Boolean) {
        val builder = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = if (quiet) {
                NotificationChannel(QUIET_CHANNEL, "Updates", NotificationManager.IMPORTANCE_LOW)
            } else {
                NotificationChannel(ALERT_CHANNEL, "Alerts", NotificationManager.IMPORTANCE_DEFAULT)
            }
            manager.createNotificationChannel(channel)
            Notification.Builder(activity, channel.id)
        } else {
            Notification.Builder(activity).setDefaults(if (quiet) 0 else Notification.DEFAULT_ALL)
        }
        val notification = builder
            .setSmallIcon(android.R.drawable.ic_dialog_info)
            .setContentTitle(args.title)
            .setContentText(args.body)
            .setStyle(Notification.BigTextStyle().bigText(args.body))
            .setContentIntent(tap(args))
            .setAutoCancel(true)
            .setOnlyAlertOnce(quiet)
            .build()
        manager.notify(args.tag, NOTIFICATION_ID, notification)
    }

    @Command
    fun render(invoke: Invoke) {
        val args = invoke.parseArgs(RenderNotificationArgs::class.java)
        try {
            when (args.mode) {
                "alert" -> post(args, quiet = false)
                "replace" -> {
                    if (manager.activeNotifications.any { it.tag == args.tag && it.id == NOTIFICATION_ID }) {
                        post(args, quiet = true)
                    }
                }
                "retract" -> manager.cancel(args.tag, NOTIFICATION_ID)
                else -> {
                    invoke.reject("invalid notification mode")
                    return
                }
            }
            invoke.resolve()
        } catch (error: SecurityException) {
            invoke.reject(error.message ?: "notification permission unavailable")
        }
    }

    @Command
    fun takePendingClick(invoke: Invoke) {
        val result = JSObject()
        pendingClick?.let { (tag, agent) ->
            result.put(MeivaNotificationContract.TAG_KEY, tag)
            result.put(MeivaNotificationContract.AGENT_KEY, agent)
        }
        pendingClick = null
        invoke.resolve(result)
    }
}
