package com.mayen

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.os.Bundle
import android.provider.Settings
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.inputmethod.EditorInfo
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView

private const val REQ_AUDIO = 1

// TV ayar ve durum ekranı: METIS kutusuz kanvas, D-pad uyumlu, WebView'suz.
// Sunucu adresi buradan ya da
// `adb shell am start -n com.mayen/.MainActivity --es server 192.168.1.X:8765` ile ayarlanır.
class MainActivity : Activity() {
    private lateinit var rootView: LinearLayout
    private lateinit var markView: MarkView
    private lateinit var stateText: TextView
    private lateinit var detailText: TextView
    private lateinit var serverInput: EditText
    private lateinit var systemText: TextView

    private val listener: (Snapshot) -> Unit = { snap ->
        val faulted = snap.fault.isNotEmpty() || snap.connection == "lost"
        rootView.setBackgroundColor(if (faulted) Metis.BG_ALERT else Metis.BG)

        val pose = when {
            snap.fault.isNotEmpty() -> MarkPose.FAULT
            snap.connection == "lost" || snap.connection == "disconnected" -> MarkPose.OFFLINE
            snap.connection == "connecting" -> MarkPose.THINKING
            snap.capturing -> MarkPose.LISTENING
            snap.sessionState == "thinking" -> MarkPose.THINKING
            snap.sessionState == "speaking" || snap.playing -> MarkPose.SPEAKING
            snap.sessionState == "awaiting_confirmation" -> MarkPose.AWAITING
            else -> MarkPose.IDLE
        }
        markView.setPose(pose)

        // Sessizlik = sağlıklı: normal durum sakin ikincil tonda, yalnızca sorunlu durum sinyal alır
        val stateLabel = when {
            snap.fault.isNotEmpty() -> snap.fault
            snap.connection == "lost" -> "Bağlantı koptu, yeniden deneniyor"
            snap.connection == "disconnected" -> "Sunucu adresi girilmedi"
            snap.connection == "connecting" -> "Bağlanıyor"
            snap.capturing -> "Dinliyor"
            snap.sessionState == "thinking" -> "Düşünüyor"
            snap.sessionState == "speaking" || snap.playing -> "Konuşuyor"
            else -> "Bağlı"
        }
        stateText.text = stateLabel
        stateText.setTextColor(if (faulted) Metis.ACCENT else Metis.FG_2)

        detailText.text = when {
            snap.assistantText.isNotEmpty() -> snap.assistantText
            snap.userText.isNotEmpty() -> snap.userText
            else -> "Kumandadaki mikrofon tuşuna basıp konuşabilirsiniz."
        }
        detailText.setTextColor(if (snap.assistantText.isNotEmpty()) Metis.FG else Metis.FG_3)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        applyIntentServer(intent)

        val d = resources.displayMetrics.density
        fun dp(v: Int) = (v * d).toInt()
        val fontRegular = Metis.regular(this)
        val fontBold = Metis.bold(this)
        val fontExtraBold = Metis.extraBold(this)

        rootView = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Metis.BG)
            setPadding(dp(56), dp(48), dp(56), dp(48))
            layoutParams = ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT,
            )
        }

        // Başlık + açıklama (.m-title-pipe): M | MAYEN | TV
        val header = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }

        markView = MarkView(this).apply {
            layoutParams = LinearLayout.LayoutParams(dp(42), dp(42)).apply {
                marginEnd = dp(16)
            }
        }
        header.addView(markView)

        val brand = TextView(this).apply {
            text = "MAYEN"
            typeface = fontExtraBold
            setTextColor(Metis.FG)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 24f)
            letterSpacing = 0.08f
        }
        header.addView(brand)

        header.addView(
            View(this).apply {
                setBackgroundColor(Metis.HAIRLINE_STRONG)
                layoutParams = LinearLayout.LayoutParams(maxOf(1, dp(1)), dp(20)).apply {
                    marginStart = dp(18)
                    marginEnd = dp(18)
                }
            },
        )

        val subtitle = TextView(this).apply {
            text = "TV"
            typeface = fontRegular
            setTextColor(Metis.FG_2)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 20f)
        }
        header.addView(subtitle)
        rootView.addView(header)

        // Yatay 1dp saç kılı ayırıcı
        rootView.addView(
            View(this).apply {
                setBackgroundColor(Metis.HAIRLINE)
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    maxOf(1, dp(1)),
                ).apply {
                    topMargin = dp(24)
                    bottomMargin = dp(28)
                }
            },
        )

        stateText = TextView(this).apply {
            typeface = fontBold
            setTextColor(Metis.FG_2)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            letterSpacing = -0.015f
        }
        rootView.addView(stateText)

        detailText = TextView(this).apply {
            typeface = fontRegular
            setTextColor(Metis.FG_3)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            setPadding(0, dp(6), 0, dp(36))
        }
        rootView.addView(detailText)

        val label = TextView(this).apply {
            text = "Çekirdek sunucu adresi"
            typeface = fontRegular
            setTextColor(Metis.FG_2)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
        }
        rootView.addView(label)

        // Kutusuz, yalnızca alt çizgili giriş (.m-input)
        serverInput = EditText(this).apply {
            setText(Config.displayServer(this@MainActivity))
            typeface = fontRegular
            fontFeatureSettings = "tnum"
            setTextColor(Metis.FG)
            setHintTextColor(Metis.FG_3)
            hint = "192.168.1.100:8765"
            isSingleLine = true
            imeOptions = EditorInfo.IME_ACTION_DONE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 18f)
            background = Metis.underlineInput(d)
            setPadding(0, dp(10), 0, dp(12))
            layoutParams = LinearLayout.LayoutParams(
                dp(460),
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply {
                topMargin = dp(4)
                bottomMargin = dp(28)
            }
        }
        rootView.addView(serverInput)

        val row = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }

        // 3 buton hiyerarşisi: birincil dolu, ikincil çerçeveli, üçüncül metin
        val saveBtn = makeButton("Kaydet ve bağlan", Metis.BTN_FILL_FG, fontBold, Metis.solidButton(d)) {
            val saved = Config.setServer(this, serverInput.text.toString())
            if (saved.isEmpty()) {
                UiState.update { it.copy(fault = "Geçersiz sunucu adresi") }
            } else {
                serverInput.setText(displayServer(saved))
                VoiceLink.reconnect(this)
            }
        }
        val testBtn = makeButton("Dinle", Metis.FG, fontRegular, Metis.outlineButton(d)) {
            if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), REQ_AUDIO)
            } else {
                VoiceLink.startPtt(this)
            }
        }
        val stopBtn = makeButton("Durdur", Metis.FG_2, fontRegular, Metis.textButton(d)) {
            VoiceLink.stopPtt(sendSilence = true)
        }
        row.addView(saveBtn)
        row.addView(testBtn)
        row.addView(stopBtn)
        rootView.addView(row)

        rootView.addView(
            View(this).apply {
                setBackgroundColor(Metis.HAIRLINE)
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    maxOf(1, dp(1)),
                ).apply {
                    topMargin = dp(36)
                    bottomMargin = dp(18)
                }
            },
        )

        systemText = TextView(this).apply {
            typeface = fontRegular
            setTextColor(Metis.FG_3)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
        }
        rootView.addView(systemText)

        setContentView(rootView)
        refreshChecklist()
        VoiceLink.ensureConnected(this)
    }

    override fun onNewIntent(intent: Intent?) {
        super.onNewIntent(intent)
        if (intent != null && applyIntentServer(intent)) {
            serverInput.setText(Config.displayServer(this))
            VoiceLink.reconnect(this)
        }
    }

    override fun onStart() {
        super.onStart()
        UiState.observe(listener)
        refreshChecklist()
    }

    override fun onStop() {
        UiState.remove(listener)
        super.onStop()
    }

    override fun onRequestPermissionsResult(code: Int, permissions: Array<out String>, results: IntArray) {
        if (code == REQ_AUDIO) refreshChecklist()
    }

    private fun applyIntentServer(intent: Intent): Boolean {
        val raw = intent.getStringExtra("server")?.trim().orEmpty()
        if (raw.isEmpty()) return false
        return Config.setServer(this, raw).isNotEmpty()
    }

    private fun refreshChecklist() {
        val micOk = checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED
        val assistant = Settings.Secure.getString(contentResolver, "voice_interaction_service").orEmpty()
        val assistOk = assistant.startsWith("$packageName/")
        val issues = buildList {
            if (!micOk) add("Mikrofon izni eksik")
            if (!assistOk) add("Varsayılan asistan seçili değil")
        }
        if (issues.isEmpty()) {
            systemText.text = "Mikrofon ve sistem asistanı hazır"
            systemText.setTextColor(Metis.FG_3)
        } else {
            systemText.text = issues.joinToString(" · ")
            systemText.setTextColor(Metis.ACCENT)
        }
    }

    private fun makeButton(
        label: String,
        textColor: Int,
        font: android.graphics.Typeface,
        bg: android.graphics.drawable.Drawable,
        onClick: () -> Unit,
    ): Button {
        val d = resources.displayMetrics.density
        fun dp(v: Int) = (v * d).toInt()
        return Button(this).apply {
            text = label
            typeface = font
            isAllCaps = false
            setTextColor(textColor)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            background = bg
            stateListAnimator = null
            minHeight = dp(42)
            setPadding(dp(22), dp(10), dp(22), dp(10))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply {
                marginEnd = dp(12)
            }
            setOnClickListener { onClick() }
        }
    }
}
