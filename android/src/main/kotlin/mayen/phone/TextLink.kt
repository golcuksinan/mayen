package mayen.phone

import android.os.Handler
import android.os.Looper
import android.util.Log
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONException
import org.json.JSONObject

private const val TEXT_TAG = "mayen.text"
private const val TEXT_RETRY_MS = 2000L

// Çekirdeğin yazılı kanalı (§7, §13): `/text?screen=1` bağlantısı. Mikrofon ya da ses
// donanımı açmaz; gelen ekran mesajlarını (`schema_version` taşıyanlar) sayfaya iletir,
// yazılı mesajları `WireMessage` biçiminde gönderir. Bozuk mesaj istemciyi öldürmez.
class TextLink(private val url: String) {
    private val http = OkHttpClient()
    private val main = Handler(Looper.getMainLooper())

    @Volatile
    private var stopped = false

    @Volatile
    private var socket: WebSocket? = null

    fun start() = connect()

    fun send(text: String) {
        val clean = text.trim()
        if (clean.isEmpty()) return
        val payload = JSONObject()
            .put("type", "text")
            .put("text", clean)
            .toString()
        socket?.send(payload)
    }

    fun stop() {
        stopped = true
        main.removeCallbacksAndMessages(null)
        socket?.close(1000, null)
        socket = null
    }

    private fun connect() {
        if (stopped) return
        Screen.connection("connecting")
        val request = try {
            Request.Builder().url(url).build()
        } catch (e: IllegalArgumentException) {
            Log.e(TEXT_TAG, "invalid url: $e")
            Screen.connection("lost")
            return
        }
        socket = http.newWebSocket(request, Listener())
    }

    private inner class Listener : WebSocketListener() {
        override fun onOpen(webSocket: WebSocket, response: Response) {
            if (stopped) {
                webSocket.close(1000, null)
                return
            }
            Log.i(TEXT_TAG, "connected")
            Screen.connection("live")
        }

        override fun onMessage(webSocket: WebSocket, text: String) {
            val message = try {
                JSONObject(text)
            } catch (_: JSONException) {
                Log.w(TEXT_TAG, "dropped a message that is not JSON: ${text.take(40)}")
                return
            }
            // Ekran mesajları `schema_version` taşır (`ports/screen.py`); ham `WireMessage`
            // akış parçaları atlanır çünkü tamamlanmış söz `utterance` ile gelir.
            if (message.has("schema_version")) {
                Screen.message(text)
            }
        }

        override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
            webSocket.close(1000, null)
        }

        override fun onClosed(webSocket: WebSocket, code: Int, reason: String) =
            end("closed: $code $reason")

        override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) =
            end("$t")

        private fun end(why: String) {
            Log.i(TEXT_TAG, "connection ended: $why")
            if (stopped) return
            Screen.connection("lost")
            main.postDelayed(::connect, TEXT_RETRY_MS)
        }
    }
}

// Etkinlik yeniden oluşturulsa da yazılı oturum kopmasın (§7: bağlantı ekrandan bağımsız yaşar).
object TextSession {
    private var link: TextLink? = null
    private var currentUrl: String? = null

    fun ensure(url: String) {
        if (url.isEmpty()) {
            stop()
            return
        }
        if (link != null && currentUrl == url) return
        stop()
        currentUrl = url
        link = TextLink(url).also(TextLink::start)
    }

    fun send(text: String) {
        link?.send(text)
    }

    fun stop() {
        link?.stop()
        link = null
        currentUrl = null
    }
}
