package com.mayen

import android.content.Context
import android.os.Handler
import android.os.Looper
import android.util.Log
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

private const val TAG = "mayen.tv.link"
private const val VOICE_SCHEMA_VERSION = 2 // ports/channels.py
private const val SCREEN_SCHEMA_VERSION = 2 // ports/screen.py
private const val RETRY_MS = 3000L

// Çekirdekle kalıcı `/voice` WebSocket bağlantısı. Arka planda canlı kalır (PTT'de el sıkışma
// gecikmesi olmaz ve oturum bağlamı korunur); yalnızca PTT sırasında mikrofon PCM'i yollar.
object VoiceLink {
    private val http = OkHttpClient.Builder()
        .pingInterval(30, TimeUnit.SECONDS)
        .build()
    private val main = Handler(Looper.getMainLooper())
    private val commands = Executors.newCachedThreadPool()

    private var appContext: Context? = null
    private var speaker: Speaker? = null
    private var media: Media? = null
    private var apps: Apps? = null
    private var currentUrl: String = ""
    private var socket: WebSocket? = null
    private var listener: Listener? = null
    private var audioOut: AudioOut? = null
    private var mic: MicCapture? = null
    private var inputRate: Int = 16000
    private var ready: Boolean = false
    private var pendingPtt: Boolean = false

    @Volatile
    private var stopped = true

    @Synchronized
    fun ensureConnected(context: Context) {
        appContext = context.applicationContext
        val url = Config.voiceUrl(context)
        val shown = Config.displayServer(context)
        UiState.update { it.copy(server = shown) }
        if (url.isEmpty()) {
            UiState.update { it.copy(connection = "disconnected", fault = "") }
            return
        }
        if (!stopped && url == currentUrl && socket != null) return
        reconnect(context)
    }

    @Synchronized
    fun reconnect(context: Context) {
        appContext = context.applicationContext
        val url = Config.voiceUrl(context)
        val shown = Config.displayServer(context)
        closeSocket()
        currentUrl = url
        UiState.update {
            it.copy(
                server = shown,
                connection = if (url.isEmpty()) "disconnected" else "connecting",
                sessionState = "idle",
                capturing = false,
                fault = "",
            )
        }
        if (url.isEmpty()) {
            stopped = true
            return
        }
        stopped = false
        connectNow()
    }

    @Synchronized
    fun stop() {
        stopped = true
        pendingPtt = false
        main.removeCallbacksAndMessages(null)
        closeSocket()
        UiState.update {
            it.copy(connection = "disconnected", sessionState = "idle", capturing = false, playing = false)
        }
    }

    @Synchronized
    fun startPtt(context: Context) {
        appContext = context.applicationContext
        val url = Config.voiceUrl(context)
        if (url.isEmpty()) {
            UiState.update { it.copy(fault = "Sunucu adresi ayarlı değil") }
            return
        }
        UiState.update {
            it.copy(
                userText = "",
                assistantText = "",
                toolName = "",
                fault = "",
            )
        }
        if (stopped || url != currentUrl || socket == null) {
            pendingPtt = true
            reconnect(context)
            return
        }
        if (!ready) {
            pendingPtt = true
            return
        }
        beginCaptureLocked()
    }

    @Synchronized
    fun stopPtt(sendSilence: Boolean = true) {
        pendingPtt = false
        mic?.stop(sendSilence)
        mic = null
        UiState.update { it.copy(capturing = false) }
    }

    @Synchronized
    private fun connectNow() {
        if (stopped || currentUrl.isEmpty()) return
        UiState.update { it.copy(connection = "connecting") }
        val request = try {
            Request.Builder().url(currentUrl).build()
        } catch (e: IllegalArgumentException) {
            Log.e(TAG, "invalid url: $e")
            UiState.update { it.copy(connection = "lost", fault = "Geçersiz sunucu adresi") }
            return
        }
        val activeListener = Listener()
        listener = activeListener
        socket = http.newWebSocket(request, activeListener)
    }

    @Synchronized
    private fun closeSocket() {
        ready = false
        mic?.stop(sendSilence = false)
        mic = null
        audioOut?.stop()
        audioOut = null
        listener = null
        socket?.close(1000, null)
        socket = null
    }

    @Synchronized
    private fun beginCaptureLocked() {
        val ws = socket ?: return
        if (!ready) {
            pendingPtt = true
            return
        }
        pendingPtt = false
        // Önceki çalan ses varsa anında sustur
        audioOut?.clear()
        mic?.stop(sendSilence = false)
        mic = null

        val capture = MicCapture(
            sampleRate = inputRate,
            onSpeechStart = {
                // Yalnızca gerçek konuşma algılandığında çekirdeğe wake yolla; BLE mikrofon
                // boş kalırsa çekirdekte hayalet tur ve 20 sn zaman aşımı açılmasın (§5.1)
                synchronized(VoiceLink) {
                    if (socket === ws && ready) {
                        ws.send(JSONObject().put("type", "wake").toString())
                    }
                }
            },
            send = { pcm ->
                synchronized(VoiceLink) {
                    if (socket === ws && ready) {
                        ws.send(pcm.toByteString())
                    }
                }
            },
            routed = { route ->
                synchronized(VoiceLink) {
                    if (socket === ws && ready) {
                        ws.send(
                            JSONObject()
                                .put("type", "audio_input")
                                .put("source", route.source)
                                .put("name", route.name)
                                .toString(),
                        )
                    }
                }
            },
            onFinished = {
                synchronized(VoiceLink) {
                    mic = null
                }
                UiState.update { it.copy(capturing = false) }
            },
        )
        if (capture.start()) {
            mic = capture
            UiState.update {
                it.copy(
                    capturing = true,
                    userText = "",
                    assistantText = "",
                    toolName = "",
                    fault = "",
                )
            }
        } else {
            UiState.update { it.copy(capturing = false, fault = "Mikrofon açılamadı") }
        }
    }

    private fun respond(command: JSONObject): String? {
        val id = command.optString("id").ifEmpty { return null }
        val capability = command.optString("capability")
        val action = command.optString("action")
        val args = command.optJSONObject("args") ?: JSONObject()
        val result = try {
            val handled = when (capability) {
                "speaker" -> speaker?.takeIf { it.available() }?.handle(action, args)
                "media" -> media?.takeIf { it.available() }?.handle(action, args)
                "apps" -> apps?.takeIf { it.available() }?.handle(action, args)
                else -> Result.unsupported("no such capability '$capability'")
            }
            handled ?: Result.unsupported("unknown action '$action' for '$capability'")
        } catch (e: Exception) {
            Log.w(TAG, "command $capability.$action failed: $e")
            Result.error(e.message ?: e.javaClass.simpleName)
        }
        Log.i(TAG, "command $capability.$action -> ${result.status}${result.error?.let { " ($it)" } ?: ""}")
        return JSONObject()
            .put("type", "command_result")
            .put("id", id)
            .put("status", result.status)
            .put("data", result.data)
            .apply { result.error?.let { put("error", it) } }
            .toString()
    }

    private class Listener : WebSocketListener() {
        override fun onMessage(webSocket: WebSocket, text: String) {
            synchronized(VoiceLink) {
                if (listener !== this) return
                if (!ready) {
                    handleHello(webSocket, text)
                    return
                }
            }
            handleMessage(webSocket, text)
        }

        override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
            if (bytes.size % 2 != 0) {
                Log.w(TAG, "dropped odd-sized PCM message")
                return
            }
            val out = synchronized(VoiceLink) {
                if (listener !== this) null else audioOut
            }
            out?.play(bytes.toByteArray())
        }

        override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
            webSocket.close(1000, null)
        }

        override fun onClosed(webSocket: WebSocket, code: Int, reason: String) =
            onEnded("closed: $code $reason")

        override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) =
            onEnded(t.message ?: t.javaClass.simpleName)

        private fun handleHello(webSocket: WebSocket, text: String) {
            val (inRate, outRate) = try {
                val hello = JSONObject(text)
                val version = hello.getInt("schema_version")
                require(version == VOICE_SCHEMA_VERSION) {
                    "schema_version $version, expected $VOICE_SCHEMA_VERSION"
                }
                hello.getInt("input_sample_rate") to hello.getInt("output_sample_rate")
            } catch (e: Exception) {
                Log.e(TAG, "malformed hello: $e")
                webSocket.close(1002, "malformed hello")
                UiState.update { it.copy(fault = "Protokol uyumsuz") }
                return
            }
            val ctx = appContext ?: return
            inputRate = inRate
            audioOut?.stop()
            audioOut = AudioOut(ctx, outRate).also(AudioOut::start)
            val spk = Speaker(ctx).also { speaker = it }
            val med = Media(ctx).also { media = it }
            val appLauncher = Apps(ctx).also { apps = it }
            val caps = JSONArray().apply {
                if (spk.available()) put("speaker")
                if (med.available()) put("media")
                if (appLauncher.available()) put("apps")
            }
            Log.i(TAG, "capabilities: $caps")
            webSocket.send(
                JSONObject()
                    .put("type", "capabilities")
                    .put("capabilities", caps)
                    .toString(),
            )
            ready = true
            Log.i(TAG, "connected: in=${inRate}Hz out=${outRate}Hz")
            UiState.update { it.copy(connection = "live", fault = "") }
            if (pendingPtt) {
                beginCaptureLocked()
            }
        }

        private fun handleMessage(webSocket: WebSocket, text: String) {
            val msg = try {
                JSONObject(text)
            } catch (_: JSONException) {
                Log.w(TAG, "dropped non-JSON message: ${text.take(40)}")
                return
            }
            when (msg.optString("type")) {
                "command" -> {
                    commands.execute {
                        respond(msg)?.let { reply ->
                            val live = synchronized(VoiceLink) {
                                if (listener === this && socket === webSocket) webSocket else null
                            }
                            live?.send(reply)
                        }
                    }
                }
                "state" -> {
                    if (msg.optInt("schema_version", -1) != SCREEN_SCHEMA_VERSION) return
                    val state = msg.optString("state", "idle")
                    if (state == "thinking" || state == "speaking") {
                        // Çekirdek konuşmayı bitirdi saydı; mikrofon açıksa sessizlik yollamadan kapat
                        stopPtt(sendSilence = false)
                    }
                    UiState.update { snap ->
                        snap.copy(
                            sessionState = state,
                            fault = if (state == "listening" || state == "thinking") "" else snap.fault,
                        )
                    }
                }
                "utterance" -> {
                    if (msg.optInt("schema_version", -1) != SCREEN_SCHEMA_VERSION) return
                    val party = msg.optString("party")
                    val spoken = msg.optString("text").trim()
                    if (spoken.isEmpty()) return
                    UiState.update { snap ->
                        when (party) {
                            "person" -> snap.copy(userText = spoken)
                            "assistant" -> snap.copy(assistantText = spoken)
                            else -> snap
                        }
                    }
                }
                "tool" -> {
                    if (msg.optInt("schema_version", -1) != SCREEN_SCHEMA_VERSION) return
                    val tool = msg.optString("tool")
                    if (tool.isNotEmpty()) {
                        UiState.update { it.copy(toolName = tool) }
                    }
                }
                "fault" -> {
                    if (msg.optInt("schema_version", -1) != SCREEN_SCHEMA_VERSION) return
                    val part = msg.optString("part")
                    val detail = msg.optString("detail")
                    val label = if (part.isNotEmpty()) "$part: $detail" else detail
                    UiState.update { it.copy(fault = label) }
                }
            }
        }

        private fun onEnded(why: String) {
            Log.i(TAG, "connection ended: $why")
            val shouldRetry = synchronized(VoiceLink) {
                if (listener !== this) return
                ready = false
                mic?.stop(sendSilence = false)
                mic = null
                audioOut?.stop()
                audioOut = null
                socket = null
                listener = null
                !stopped
            }
            UiState.update {
                it.copy(
                    connection = if (shouldRetry) "lost" else "disconnected",
                    sessionState = "idle",
                    capturing = false,
                    playing = false,
                )
            }
            if (shouldRetry) {
                main.postDelayed({ synchronized(VoiceLink) { connectNow() } }, RETRY_MS)
            }
        }
    }
}
