package com.mayen

import android.content.Context
import java.net.URI

private const val PREFS = "mayen_tv"
private const val KEY_SERVER = "server"
private const val DEFAULT_PORT = 8765

// Çalışma zamanı ayarları: çekirdeğin sunucu adresi SharedPreferences'ta saklanır.
// `local.properties` içindeki `mayen.url` yalnızca geliştirici için isteğe bağlı başlangıç değeridir.
object Config {
    fun baseUrl(context: Context): String {
        val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        if (prefs.contains(KEY_SERVER)) {
            return prefs.getString(KEY_SERVER, "").orEmpty()
        }
        return normalizeServer(BuildConfig.CORE_URL)
    }

    fun displayServer(context: Context): String = displayServer(baseUrl(context))

    fun setServer(context: Context, raw: String): String {
        val normalized = normalizeServer(raw)
        if (normalized.isEmpty()) return ""
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_SERVER, normalized)
            .apply()
        return normalized
    }

    fun voiceUrl(context: Context): String {
        val base = baseUrl(context)
        return if (base.isEmpty()) "" else "$base/voice"
    }
}

fun normalizeServer(raw: String): String {
    var text = raw.trim()
    if (text.isEmpty()) return ""
    text = when {
        text.startsWith("http://", ignoreCase = true) -> "ws://" + text.substring(7)
        text.startsWith("https://", ignoreCase = true) -> "wss://" + text.substring(8)
        !text.contains("://") -> "ws://$text"
        else -> text
    }
    val uri = try {
        URI(text)
    } catch (_: Exception) {
        return ""
    }
    val scheme = uri.scheme?.lowercase() ?: return ""
    if (scheme != "ws" && scheme != "wss") return ""
    val host = uri.host?.takeIf { it.isNotBlank() } ?: return ""
    val port = when {
        uri.port > 0 -> ":${uri.port}"
        scheme == "ws" -> ":$DEFAULT_PORT"
        else -> ""
    }
    val rawPath = (uri.rawPath ?: "").trimEnd('/')
    val basePath = when {
        rawPath.endsWith("/voice") -> rawPath.removeSuffix("/voice")
        rawPath.endsWith("/text") -> rawPath.removeSuffix("/text")
        else -> rawPath
    }.trimEnd('/')
    return "$scheme://$host$port$basePath"
}

fun displayServer(baseUrl: String): String =
    if (baseUrl.startsWith("ws://")) baseUrl.removePrefix("ws://") else baseUrl
