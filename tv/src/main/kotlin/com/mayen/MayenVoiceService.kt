package com.mayen

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.service.voice.VoiceInteractionService
import android.service.voice.VoiceInteractionSession
import android.service.voice.VoiceInteractionSessionService
import android.speech.RecognitionService
import android.text.TextUtils
import android.util.Log
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView

private const val TAG = "mayen.tv.voice"
private const val AUTO_HIDE_MS = 4500L
private const val AUTO_HIDE_FAULT_MS = 6500L

// Sistem asistan hizmeti: TV açıkken sistem tarafından bağlı tutulur (`APP_AUTO_START allow`),
// çekirdeğe giden `/voice` WebSocket bağlantısını canlı tutar.
class MayenVoiceService : VoiceInteractionService() {
    override fun onReady() {
        super.onReady()
        Log.i(TAG, "MayenVoiceService ready")
        VoiceLink.ensureConnected(this)
    }

    override fun onShutdown() {
        Log.i(TAG, "MayenVoiceService shutdown")
        VoiceLink.stop()
        super.onShutdown()
    }
}

class MayenSessionService : VoiceInteractionSessionService() {
    override fun onNewSession(args: Bundle?): VoiceInteractionSession = MayenSession(this)
}

// Android 12 VoiceInteractionServiceInfo bir recognitionService tanımı bekler.
class MayenRecognitionService : RecognitionService() {
    override fun onStartListening(recognizerIntent: Intent?, listener: Callback?) {}
    override fun onCancel(listener: Callback?) {}
    override fun onStopListening(listener: Callback?) {}
}

// Kumanda mikrofon tuşuyla açılan oturum: odak çalmayan, METIS kutusuz alt şerit + PTT kaydı.
class MayenSession(context: Context) : VoiceInteractionSession(context) {
    private val main = Handler(Looper.getMainLooper())
    private var sheetView: LinearLayout? = null
    private var accentRail: View? = null
    private var markView: MarkView? = null
    private var statusView: TextView? = null
    private var subView: TextView? = null
    private var messageView: TextView? = null
    private var metaView: TextView? = null
    private var observed = false

    private val autoHide = Runnable {
        Log.i(TAG, "auto-hiding overlay bar")
        hide()
    }

    private val stateListener: (Snapshot) -> Unit = { snap ->
        render(snap)
        scheduleAutoHide(snap)
    }

    override fun onCreateContentView(): View {
        val density = context.resources.displayMetrics.density
        fun dp(value: Int) = (value * density).toInt()
        val fontRegular = Metis.regular(context)
        val fontBold = Metis.bold(context)

        val root = FrameLayout(context).apply {
            layoutParams = ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT,
            )
            setBackgroundColor(Color.TRANSPARENT)
        }

        // Kutusuz tam genişlik alt şerit: üstte tek 1dp saç kılı çizgi, solda uyarı/onayda 2dp sinyal
        val sheet = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Metis.BG_OVERLAY)
        }
        sheetView = sheet

        val topHairline = View(context).apply {
            setBackgroundColor(Metis.HAIRLINE)
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                maxOf(1, dp(1)),
            )
        }
        sheet.addView(topHairline)

        val contentRow = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            )
        }

        val rail = View(context).apply {
            setBackgroundColor(Metis.ACCENT)
            visibility = View.INVISIBLE
            layoutParams = LinearLayout.LayoutParams(dp(2), ViewGroup.LayoutParams.MATCH_PARENT)
        }
        accentRail = rail
        contentRow.addView(rail)

        val inner = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(44), dp(16), dp(44), dp(18))
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
        }

        val mark = MarkView(context).apply {
            layoutParams = LinearLayout.LayoutParams(dp(40), dp(40)).apply {
                marginEnd = dp(16)
            }
        }
        markView = mark

        val status = TextView(context).apply {
            typeface = fontBold
            setTextColor(Metis.FG)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            letterSpacing = -0.015f
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply {
                marginEnd = dp(20)
            }
        }
        statusView = status

        val pipe = View(context).apply {
            setBackgroundColor(Metis.HAIRLINE)
            layoutParams = LinearLayout.LayoutParams(maxOf(1, dp(1)), dp(20)).apply {
                marginEnd = dp(20)
            }
        }

        val textColumn = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
        }

        val sub = TextView(context).apply {
            typeface = fontRegular
            setTextColor(Metis.FG_2)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
            visibility = View.GONE
        }
        subView = sub

        val message = TextView(context).apply {
            typeface = fontRegular
            setTextColor(Metis.FG)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 17f)
            maxLines = 2
            ellipsize = TextUtils.TruncateAt.END
        }
        messageView = message

        textColumn.addView(sub)
        textColumn.addView(message)

        val meta = TextView(context).apply {
            typeface = fontRegular
            fontFeatureSettings = "tnum"
            setTextColor(Metis.FG_3)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply {
                marginStart = dp(20)
            }
        }
        metaView = meta

        inner.addView(mark)
        inner.addView(status)
        inner.addView(pipe)
        inner.addView(textColumn)
        inner.addView(meta)
        contentRow.addView(inner)
        sheet.addView(contentRow)

        val barParams = FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT,
            ViewGroup.LayoutParams.WRAP_CONTENT,
            Gravity.BOTTOM,
        )
        root.addView(sheet, barParams)
        return root
    }

    override fun onShow(args: Bundle?, showFlags: Int) {
        super.onShow(args, showFlags)
        Log.i(TAG, "onShow flags=$showFlags args=$args")
        main.removeCallbacks(autoHide)

        // TV uygulamasından (SmartTube, uydu menüsü) kumanda odağını çalma
        window?.window?.apply {
            addFlags(
                WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE
                    or WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL,
            )
            setDimAmount(0f)
            setBackgroundDrawableResource(android.R.color.transparent)
        }

        // İlk çizim sakin ve temiz başlar: önceki turun metni parlamaz
        UiState.update { it.copy(userText = "", assistantText = "", toolName = "", fault = "") }

        if (!observed) {
            observed = true
            UiState.observe(stateListener)
        }

        val granted = context.checkSelfPermission(Manifest.permission.RECORD_AUDIO) ==
            PackageManager.PERMISSION_GRANTED
        if (!granted) {
            UiState.update { it.copy(fault = "Mikrofon izni verilmedi") }
            return
        }
        VoiceLink.startPtt(context)
    }

    override fun onHide() {
        Log.i(TAG, "onHide")
        main.removeCallbacks(autoHide)
        if (observed) {
            observed = false
            UiState.remove(stateListener)
        }
        if (UiState.current.capturing) {
            VoiceLink.stopPtt(sendSilence = true)
        }
        UiState.update { it.copy(userText = "", assistantText = "", toolName = "", fault = "") }
        super.onHide()
    }

    private fun render(snap: Snapshot) {
        val alert = snap.fault.isNotEmpty() ||
            snap.connection == "lost" ||
            snap.connection == "disconnected" ||
            snap.sessionState == "awaiting_confirmation"

        sheetView?.setBackgroundColor(if (alert) Metis.BG_ALERT_OVERLAY else Metis.BG_OVERLAY)
        accentRail?.visibility = if (alert) View.VISIBLE else View.INVISIBLE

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
        markView?.setPose(pose)

        val label = when {
            snap.fault.isNotEmpty() -> "Hata"
            snap.connection == "connecting" -> "Bağlanıyor"
            snap.connection == "lost" || snap.connection == "disconnected" -> "Bağlı değil"
            snap.capturing -> "Dinliyor"
            snap.sessionState == "thinking" -> "Düşünüyor"
            snap.sessionState == "speaking" || snap.playing -> "Konuşuyor"
            snap.sessionState == "awaiting_confirmation" -> "Onay"
            else -> "Mayen"
        }
        statusView?.apply {
            text = label
            setTextColor(if (alert) Metis.ACCENT else Metis.FG)
        }

        val (subText, bodyText) = when {
            snap.fault.isNotEmpty() -> "" to snap.fault
            snap.capturing -> "" to snap.userText.ifEmpty { "Dinleniyor..." }
            snap.assistantText.isNotEmpty() -> snap.userText to snap.assistantText
            snap.sessionState == "speaking" || snap.playing ->
                "" to snap.userText.ifEmpty { "Yanıtlanıyor..." }
            snap.sessionState == "thinking" ->
                "" to snap.userText.ifEmpty { "İşleniyor..." }
            snap.userText.isNotEmpty() -> "" to snap.userText
            else -> "" to ""
        }
        subView?.apply {
            text = subText
            visibility = if (subText.isEmpty()) View.GONE else View.VISIBLE
        }
        messageView?.text = bodyText
        metaView?.text = snap.toolName
    }

    private fun scheduleAutoHide(snap: Snapshot) {
        main.removeCallbacks(autoHide)
        val busy = snap.capturing ||
            snap.playing ||
            snap.connection == "connecting" ||
            snap.sessionState == "listening" ||
            snap.sessionState == "thinking" ||
            snap.sessionState == "speaking" ||
            snap.sessionState == "awaiting_confirmation"
        if (!busy) {
            val delay = if (snap.fault.isNotEmpty()) AUTO_HIDE_FAULT_MS else AUTO_HIDE_MS
            main.postDelayed(autoHide, delay)
        }
    }
}
