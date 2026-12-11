package mayen.phone

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.view.WindowInsets
import android.webkit.JavascriptInterface
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import androidx.webkit.WebViewAssetLoader

private const val BACKGROUND = "#0B0D11" // arayüzün zemini (desktop/)
private const val REQ_VOICE = 1

// Ekran: masaüstü istemcisinin arayüzü (desktop/), uygulamanın içinden açılır. Mesajlarını
// etkin bağlantıdan (`Link` ya da `TextLink`) alır; yalnızca kip, sunucu adresi, yazılı mesaj
// ve çıkış eylemlerini `mayenApp` köprüsüyle iletir.
class MainActivity : Activity() {
    private lateinit var page: WebView
    private var mediaPrompted = false

    companion object {
        var current: MainActivity? = null // çıkış hizmetten de istenir (bildirim)
            private set
    }

    // Sayfanın telefon uygulamasına çağırabildikleri (`desktop/src/screen.ts`)
    private inner class App {
        @JavascriptInterface
        fun quit() = runOnUiThread { quit(this@MainActivity) }

        @JavascriptInterface
        fun setMode(mode: String) = runOnUiThread { applyMode(mode) }

        @JavascriptInterface
        fun setServer(address: String) = runOnUiThread { applyServer(address) }

        @JavascriptInterface
        fun sendText(text: String) = runOnUiThread { TextSession.send(text) }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        current = this
        // Derlenmiş arayüz göreli yollarla açılır; file:// modül betiklerini yüklemez
        val assets = WebViewAssetLoader.Builder()
            .addPathHandler("/assets/", WebViewAssetLoader.AssetsPathHandler(this))
            .build()
        page = WebView(this).apply {
            setBackgroundColor(Color.parseColor(BACKGROUND))
            settings.javaScriptEnabled = true
            addJavascriptInterface(App(), "mayenApp")
            webViewClient = object : WebViewClient() {
                override fun shouldInterceptRequest(
                    view: WebView,
                    request: WebResourceRequest,
                ): WebResourceResponse? = assets.shouldInterceptRequest(request.url)

                override fun onPageFinished(view: WebView, url: String) = Screen.attach(view)
            }
            loadUrl("https://appassets.androidplatform.net/assets/index.html")
        }
        // Android 15'ten beri pencere ekranın kenarına uzanır; sistem çubukları ve klavye
        // sayfanın üstünü örtmesin. Boşluk WebView'ı taşıyan kaptadır.
        val frame = FrameLayout(this).apply {
            setBackgroundColor(Color.parseColor(BACKGROUND))
            addView(page)
            setOnApplyWindowInsetsListener { view, insets ->
                val bars = insets.getInsets(
                    WindowInsets.Type.systemBars()
                        or WindowInsets.Type.displayCutout()
                        or WindowInsets.Type.ime(),
                )
                view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
                WindowInsets.CONSUMED
            }
        }
        setContentView(frame)
        sync()
    }

    override fun onRequestPermissionsResult(code: Int, permissions: Array<out String>, results: IntArray) {
        if (code != REQ_VOICE) return
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
            Config.setMode(this, MODE_VOICE)
            Screen.reset()
            sync()
        } else {
            // Mikrofon izni verilmezse yazılı kipte kalınır
            Config.setMode(this, MODE_TEXT)
            sync()
        }
    }

    override fun onDestroy() {
        if (current === this) current = null
        Screen.detach(page)
        page.destroy()
        super.onDestroy()
    }

    private fun voicePermissions(): List<String> = buildList {
        add(Manifest.permission.RECORD_AUDIO)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            add(Manifest.permission.POST_NOTIFICATIONS)
        }
    }.filter { checkSelfPermission(it) != PackageManager.PERMISSION_GRANTED }

    private fun applyMode(requested: String) {
        val target = if (requested == MODE_VOICE) MODE_VOICE else MODE_TEXT
        if (target == MODE_VOICE) {
            val missing = voicePermissions()
            if (missing.isNotEmpty()) {
                requestPermissions(missing.toTypedArray(), REQ_VOICE)
                return
            }
        }
        if (Config.mode(this) == target) return
        Config.setMode(this, target)
        Screen.reset()
        sync()
    }

    private fun applyServer(raw: String) {
        val previous = Config.baseUrl(this)
        val saved = Config.setServer(this, raw)
        if (saved.isEmpty() || saved == previous) {
            Screen.appState(Config.mode(this), Config.displayServer(this))
            return
        }
        Screen.reset()
        sync()
    }

    private fun sync() {
        val mode = Config.mode(this)
        val base = Config.baseUrl(this)
        Screen.appState(mode, displayServer(base))
        if (base.isEmpty()) {
            TextSession.stop()
            stopService(Intent(this, VoiceService::class.java))
            return
        }
        if (mode == MODE_VOICE) {
            val missing = voicePermissions()
            if (missing.isNotEmpty()) {
                requestPermissions(missing.toTypedArray(), REQ_VOICE)
                return
            }
            TextSession.stop()
            // Medya yeteneği bildirim erişimiyle açılır; verilince bir sonraki bağlantıda bildirilir
            if (!mediaPrompted && !Media(this).available()) {
                mediaPrompted = true
                startActivity(Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS))
            }
            startForegroundService(Intent(this, VoiceService::class.java))
        } else {
            stopService(Intent(this, VoiceService::class.java))
            TextSession.ensure(Config.textUrl(this))
        }
    }
}
