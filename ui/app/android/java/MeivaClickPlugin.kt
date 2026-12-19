package com.meiva.app

import android.app.Activity
import android.app.NotificationManager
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

@InvokeArg
class NotificationIdArgs {
    var id: Int = Int.MIN_VALUE
    lateinit var tag: String
}

/**
 * Captures notification taps because the upstream notification plugin's event
 * can be lost before JavaScript starts on a cold launch. The tap intent is the
 * only reliable signal, so the bridge consumes this mailbox once it is ready.
 *
 * The tap intent carries only the numeric notification id, so the tag and
 * agent UUID of each shown notification are persisted by id before the
 * notification is posted. The lookup survives process death for a cold launch.
 *
 * The map is derived from currently shown notifications: retracting removes the
 * entry, remembering prunes entries no Android notification still shows, and the
 * stored payload count is bounded. The Rust hash is only the preferred id; when
 * another stored tag already owns it, allocation probes the next free id so two
 * tags never overwrite or retarget each other.
 */
@TauriPlugin
class MeivaClickPlugin(private val activity: Activity) : Plugin(activity) {
    private companion object {
        const val PREFIX_PAYLOAD = "i:"
        const val PREFIX_TAG = "t:"
    }

    private val prefs =
        activity.applicationContext.getSharedPreferences(
            MeivaNotificationContract.PREFERENCES_NAME,
            Context.MODE_PRIVATE,
        )
    private var pendingClick: Pair<String, String>? = null

    override fun load(webView: WebView) {
        super.load(webView)
        capture(activity.intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        capture(intent)
    }

    private fun payloadKey(id: Int): String = PREFIX_PAYLOAD + id.toString()

    private fun tagKey(tag: String): String = PREFIX_TAG + tag

    private fun parsePayload(id: Int): Pair<String, String>? =
        prefs.getString(payloadKey(id), null)
            ?.let { MeivaNotificationContract.decodePayload(it) }

    private fun storedId(tag: String): Int? =
        prefs.getString(tagKey(tag), null)?.toIntOrNull()

    private fun validTag(tag: String): Boolean =
        tag.isNotEmpty() && !tag.contains(MeivaNotificationContract.PAYLOAD_SEPARATOR)

    private fun validPayloadArgs(tag: String, agent: String): Boolean =
        validTag(tag) &&
            agent.isNotEmpty() &&
            !agent.contains(MeivaNotificationContract.PAYLOAD_SEPARATOR)

    private fun activeNotificationIds(): Set<Int>? {
        val manager =
            activity.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
                ?: return null
        return try {
            manager.activeNotifications.map { it.id }.toSet()
        } catch (_: SecurityException) {
            null
        }
    }

    private fun pruneStored(keepIds: Set<Int>) {
        val active = activeNotificationIds()
        val all = prefs.all
        val payloads = mutableMapOf<Int, String>()
        for ((key, value) in all) {
            if (!key.startsWith(PREFIX_PAYLOAD)) continue
            val id = key.removePrefix(PREFIX_PAYLOAD).toIntOrNull() ?: continue
            val decoded =
                (value as? String)?.let { MeivaNotificationContract.decodePayload(it) } ?: continue
            if (id in keepIds || active == null || id in active) payloads[id] = decoded.first
        }
        while (payloads.size >= MeivaNotificationContract.MAX_STORED_PAYLOADS) {
            val victim = payloads.keys.firstOrNull { it !in keepIds } ?: payloads.keys.first()
            payloads.remove(victim)
        }
        val editor = prefs.edit()
        for (key in all.keys) {
            if (key.startsWith(PREFIX_PAYLOAD)) {
                val id = key.removePrefix(PREFIX_PAYLOAD).toIntOrNull()
                if (id == null || id !in payloads) editor.remove(key)
            } else if (key.startsWith(PREFIX_TAG)) {
                val tag = key.removePrefix(PREFIX_TAG)
                val id = (all[key] as? String)?.toIntOrNull()
                if (id == null || payloads[id] != tag) editor.remove(key)
            }
        }
        editor.commit()
    }

    private fun allocateId(base: Int, tag: String): Int? {
        if (base < 0) return null
        var candidate = base
        var probes = 0
        while (probes <= MeivaNotificationContract.MAX_STORED_PAYLOADS) {
            val stored = prefs.getString(payloadKey(candidate), null)
            if (stored == null) return candidate
            val decoded = MeivaNotificationContract.decodePayload(stored)
            if (decoded != null && decoded.first == tag) return candidate
            candidate = if (candidate == Int.MAX_VALUE) 0 else candidate + 1
            probes += 1
        }
        return null
    }

    private fun store(targetId: Int, tag: String, agent: String): Boolean {
        val previousTag = parsePayload(targetId)?.first
        val editor = prefs.edit()
        editor.putString(
            payloadKey(targetId),
            MeivaNotificationContract.encodePayload(tag, agent),
        )
        editor.putString(tagKey(tag), targetId.toString())
        if (previousTag != null && previousTag != tag) editor.remove(tagKey(previousTag))
        return editor.commit()
    }

    @Command
    fun remember(invoke: Invoke) {
        val args = try {
            invoke.parseArgs(RememberNotificationArgs::class.java)
        } catch (_: Exception) {
            invoke.reject("invalid notification payload")
            return
        }
        if (args.id < 0 || !validPayloadArgs(args.tag, args.agent)) {
            invoke.reject("invalid notification payload")
            return
        }
        val existing = storedId(args.tag)?.takeIf { parsePayload(it)?.first == args.tag }
        pruneStored(keepIds = setOfNotNull(existing))
        val target = existing ?: allocateId(args.id, args.tag)
        if (target == null) {
            invoke.reject("could not allocate a notification id")
            return
        }
        if (!store(target, args.tag, args.agent)) {
            invoke.reject("could not store the notification payload")
            return
        }
        val result = JSObject()
        result.put(MeivaNotificationContract.ID_KEY, target)
        invoke.resolve(result)
    }

    @Command
    fun resolve(invoke: Invoke) {
        val args = try {
            invoke.parseArgs(NotificationIdArgs::class.java)
        } catch (_: Exception) {
            invoke.reject("invalid notification payload")
            return
        }
        if (args.id < 0 || !validTag(args.tag)) {
            invoke.reject("invalid notification payload")
            return
        }
        val result = JSObject()
        result.put(MeivaNotificationContract.ID_KEY, storedId(args.tag) ?: args.id)
        invoke.resolve(result)
    }

    @Command
    fun forget(invoke: Invoke) {
        val args = try {
            invoke.parseArgs(NotificationIdArgs::class.java)
        } catch (_: Exception) {
            invoke.reject("invalid notification payload")
            return
        }
        if (args.id < 0 || !validTag(args.tag)) {
            invoke.reject("invalid notification payload")
            return
        }
        val stored = storedId(args.tag)?.takeIf { parsePayload(it)?.first == args.tag }
        val matchingId = if (stored == null && parsePayload(args.id)?.first == args.tag) {
            args.id
        } else {
            stored
        }
        val target = matchingId ?: args.id
        val editor = prefs.edit()
        editor.remove(payloadKey(target))
        editor.remove(tagKey(args.tag))
        if (!editor.commit()) {
            invoke.reject("could not remove the notification payload")
            return
        }
        val result = JSObject()
        result.put(MeivaNotificationContract.ID_KEY, target)
        invoke.resolve(result)
    }

    private fun capture(intent: Intent) {
        if (intent.action != Intent.ACTION_MAIN) return
        val id =
            intent.getIntExtra(MeivaNotificationContract.NOTIFICATION_ID_EXTRA, Int.MIN_VALUE)
        if (id == Int.MIN_VALUE) return
        val payload = parsePayload(id) ?: return
        pendingClick = payload
    }

    @Command
    fun takePendingClick(invoke: Invoke) {
        val result = JSObject()
        val click = pendingClick
        pendingClick = null
        if (click != null) {
            result.put(MeivaNotificationContract.TAG_KEY, click.first)
            result.put(MeivaNotificationContract.AGENT_KEY, click.second)
        }
        invoke.resolve(result)
    }
}
