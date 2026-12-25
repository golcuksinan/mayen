package com.mayen

import android.annotation.SuppressLint
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import kotlin.math.roundToInt
import kotlin.math.sqrt

private const val TAG = "mayen.tv.mic"
private const val PCM = AudioFormat.ENCODING_PCM_16BIT

// 20 ms blok: VAD ve ağ için en düşük gecikme (android/Audio.kt ve clients/mic.py ile aynı)
private const val BLOCK_MS = 20

// Soğuk başlangıç ve kaynak geçişi: BLE remote-submix açılışında ~200 ms DC sıçraması/tık
// görülür (55. oturum ölçümü). Başlangıçta ve `remote_submix` geçişinde kısa süre atılır.
private const val DROP_MS = 220
private const val ROUTE_SETTLE_MS = 180

// 1. derece yüksek geçiren DC giderici (16 kHz'de kesim ~12,7 Hz; konuşmaya dokunmaz)
private const val DC_R = 0.995

// PTT bırakıldığında veya konuşma bitince sunucudaki Silero VAD + Smart Turn'ün söz sonunu
// hemen görmesi için arkaya eklenen sıfır PCM sessizlik.
private const val TRAILING_SILENCE_MS = 1400
private const val SILENCE_CHUNK_MS = 50

// Güvenlik tavanı ve yerel sessizlik bitiş eşiği (tek basışlı PTT kullanımı için)
private const val MAX_CAPTURE_MS = 15_000L
private const val NO_SPEECH_STOP_MS = 4500L
private const val PRE_ROLL_BLOCKS = 18 // 18 × 20 ms = 360 ms (onay penceresi + ilk hece)
private const val SPEECH_CONFIRM_BLOCKS = 6 // 6 × 20 ms = 120 ms kesintisiz konuşma (tuş tıkını eler)
private const val SPEECH_RMS = 450.0
private const val SILENCE_RMS = 200.0
private const val SILENCE_STOP_MS = 1600L
private const val DEAD_STREAM_RMS = 5.0
private const val DEAD_STREAM_STOP_MS = 700L

data class MicRoute(val source: String, val name: String)

fun describeRoute(device: AudioDeviceInfo?): MicRoute {
    val source = when (device?.type) {
        null -> "unknown"
        AudioDeviceInfo.TYPE_REMOTE_SUBMIX -> "remote_submix"
        AudioDeviceInfo.TYPE_BUILTIN_MIC -> "builtin_mic"
        AudioDeviceInfo.TYPE_WIRED_HEADSET -> "wired_headset"
        AudioDeviceInfo.TYPE_USB_HEADSET, AudioDeviceInfo.TYPE_USB_DEVICE -> "usb_headset"
        AudioDeviceInfo.TYPE_BLUETOOTH_SCO -> "bluetooth_headset"
        AudioDeviceInfo.TYPE_BLE_HEADSET -> "ble_headset"
        else -> "type_${device.type}"
    }
    return MicRoute(source, device?.productName?.toString().orEmpty())
}

// BLE kumanda mikrofonu yakalayıcı: `VOICE_RECOGNITION` @ 16 kHz mono PCM, DC giderici,
// başlangıç geçişi kırpma ve bitişte sunucu VAD'ı için sessizlik tamponu.
class MicCapture(
    private val sampleRate: Int,
    private val onSpeechStart: () -> Unit,
    private val send: (ByteArray) -> Unit,
    private val routed: (MicRoute) -> Unit,
    private val onFinished: () -> Unit,
) {
    private val main = Handler(Looper.getMainLooper())
    private val blockSamples = sampleRate * BLOCK_MS / 1000
    private val blockBytes = blockSamples * 2
    private var record: AudioRecord? = null
    private var worker: Thread? = null
    private var lastRoute: MicRoute? = null

    @Volatile
    private var active = false

    @Volatile
    private var padSilenceOnStop = true

    @Volatile
    private var routeSettledAtMs = 0L

    @SuppressLint("MissingPermission")
    fun start(): Boolean {
        val minBuf = AudioRecord.getMinBufferSize(sampleRate, AudioFormat.CHANNEL_IN_MONO, PCM)
        val built = try {
            AudioRecord.Builder()
                .setAudioSource(MediaRecorder.AudioSource.VOICE_RECOGNITION)
                .setAudioFormat(
                    AudioFormat.Builder()
                        .setEncoding(PCM)
                        .setSampleRate(sampleRate)
                        .setChannelMask(AudioFormat.CHANNEL_IN_MONO)
                        .build(),
                )
                .setBufferSizeInBytes(maxOf(blockBytes * 6, minBuf))
                .build()
        } catch (e: Exception) {
            Log.e(TAG, "AudioRecord build failed: $e")
            return false
        }
        if (built.state != AudioRecord.STATE_INITIALIZED) {
            Log.e(TAG, "AudioRecord not initialized (state=${built.state})")
            built.release()
            return false
        }
        record = built
        active = true
        padSilenceOnStop = true
        built.addOnRoutingChangedListener({ reportRoute(built) }, main)
        try {
            built.startRecording()
        } catch (e: Exception) {
            Log.e(TAG, "startRecording failed: $e")
            active = false
            built.release()
            record = null
            return false
        }
        main.post { reportRoute(built) }
        worker = Thread({ captureLoop(built) }, "mayen-tv-mic").apply { start() }
        return true
    }

    fun stop(sendSilence: Boolean = true) {
        padSilenceOnStop = sendSilence
        active = false
    }

    private fun reportRoute(rec: AudioRecord) {
        val route = describeRoute(rec.routedDevice)
        if (route == lastRoute) return
        lastRoute = route
        if (route.source == "remote_submix") {
            routeSettledAtMs = SystemClock.elapsedRealtime() + ROUTE_SETTLE_MS
        }
        Log.i(TAG, "mic routed: ${route.source} (${route.name})")
        routed(route)
    }

    private fun captureLoop(rec: AudioRecord) {
        val raw = ShortArray(blockSamples)
        val out = ByteArray(blockBytes)
        var prevX = 0.0
        var prevY = 0.0
        val dropSamples = sampleRate * DROP_MS / 1000
        var seenSamples = 0L
        var sentBlocks = 0
        var heardSpeech = false
        var speechStreak = 0
        var silentSinceMs = 0L
        var deadSinceMs = 0L
        val preRoll = ArrayDeque<ByteArray>(PRE_ROLL_BLOCKS + 1)
        val startedMs = SystemClock.elapsedRealtime()
        routeSettledAtMs = 0L

        try {
            while (active) {
                val n = rec.read(raw, 0, blockSamples)
                if (n <= 0) {
                    if (n < 0) Log.w(TAG, "AudioRecord read error: $n")
                    break
                }
                val now = SystemClock.elapsedRealtime()
                var sumSq = 0.0
                for (i in 0 until n) {
                    val x = raw[i].toDouble()
                    val y = x - prevX + DC_R * prevY
                    prevX = x
                    prevY = y
                    val clamped = y.roundToInt().coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt())
                    out[i * 2] = (clamped and 0xFF).toByte()
                    out[i * 2 + 1] = ((clamped shr 8) and 0xFF).toByte()
                    sumSq += clamped.toDouble() * clamped.toDouble()
                }
                seenSamples += n
                if (seenSamples <= dropSamples) continue

                val rms = sqrt(sumSq / n)
                val chunk = if (n == blockSamples) out.copyOf() else out.copyOf(n * 2)

                if (!heardSpeech) {
                    if (now < routeSettledAtMs) {
                        speechStreak = 0
                        continue
                    }
                    if (preRoll.size >= PRE_ROLL_BLOCKS) preRoll.removeFirst()
                    preRoll.addLast(chunk)
                    if (rms >= SPEECH_RMS) {
                        speechStreak++
                        if (speechStreak >= SPEECH_CONFIRM_BLOCKS) {
                            heardSpeech = true
                            silentSinceMs = 0L
                            deadSinceMs = 0L
                            Log.i(TAG, "Speech confirmed (rms=${rms.toInt()}), flushing ${preRoll.size} pre-roll blocks")
                            onSpeechStart()
                            while (preRoll.isNotEmpty()) {
                                send(preRoll.removeFirst())
                                sentBlocks++
                            }
                        }
                    } else {
                        speechStreak = 0
                        if (now - startedMs >= NO_SPEECH_STOP_MS) {
                            Log.i(TAG, "No speech detected within ${NO_SPEECH_STOP_MS}ms, stopping quietly")
                            break
                        }
                    }
                } else {
                    send(chunk)
                    sentBlocks++
                    if (rms >= SPEECH_RMS) {
                        silentSinceMs = 0L
                        deadSinceMs = 0L
                    } else {
                        if (rms < DEAD_STREAM_RMS) {
                            if (deadSinceMs == 0L) deadSinceMs = now
                            if (now - deadSinceMs >= DEAD_STREAM_STOP_MS) {
                                Log.i(TAG, "BLE mic stream ended (zero frames), stopping capture")
                                break
                            }
                        } else {
                            deadSinceMs = 0L
                        }
                        if (rms < SILENCE_RMS) {
                            if (silentSinceMs == 0L) silentSinceMs = now
                            if (now - silentSinceMs >= SILENCE_STOP_MS) {
                                Log.i(TAG, "Silence detected after speech, stopping capture")
                                break
                            }
                        } else {
                            silentSinceMs = 0L
                        }
                    }
                }
                if (now - startedMs >= MAX_CAPTURE_MS) {
                    Log.i(TAG, "Max capture duration reached, stopping capture")
                    break
                }
            }
        } finally {
            active = false
            try {
                rec.stop()
            } catch (_: IllegalStateException) {
            }
            rec.release()
            record = null
            Log.i(TAG, "Capture finished: sentBlocks=$sentBlocks heardSpeech=$heardSpeech padSilence=$padSilenceOnStop")
            if (padSilenceOnStop && sentBlocks > 0) {
                sendTrailingSilence()
            }
            onFinished()
        }
    }

    private fun sendTrailingSilence() {
        val chunkBytes = (sampleRate * SILENCE_CHUNK_MS / 1000) * 2
        val chunks = TRAILING_SILENCE_MS / SILENCE_CHUNK_MS
        val silence = ByteArray(chunkBytes)
        for (i in 0 until chunks) {
            send(silence)
        }
    }
}
