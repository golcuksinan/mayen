package com.mayen

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioTrack
import android.os.SystemClock
import android.util.Log
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

private const val TAG = "mayen.tv.audio"
private const val PCM = AudioFormat.ENCODING_PCM_16BIT
private const val HOLD_MS = 200
private const val POLL_MS = 20L
private const val FOCUS_RELEASE_DELAY_MS = 400L

// TV ses çıkışı: `MODE_NORMAL` + `USAGE_ASSISTANT` + `AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK`.
// Çekirdek 24 kHz 16-bit mono PCM yollar; çalma başlayınca uydu/SmartTube sesini kısar,
// çalma bitince odağı hemen geri bırakır.
class AudioOut(
    context: Context,
    private val sampleRate: Int,
) {
    private val manager = context.getSystemService(AudioManager::class.java)
    private val attributes = AudioAttributes.Builder()
        .setUsage(AudioAttributes.USAGE_ASSISTANT)
        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
        .build()
    private val focusRequest = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
        .setAudioAttributes(attributes)
        .setWillPauseWhenDucked(false)
        .setOnAudioFocusChangeListener { change ->
            Log.d(TAG, "audio focus change: $change")
        }
        .build()

    private val queue = LinkedBlockingQueue<ByteArray>()
    private val trackLock = Any()
    private val clearRequested = AtomicBoolean(false)
    private var track: AudioTrack? = null
    private var player: Thread? = null

    @Volatile
    private var running = false

    @Volatile
    private var hasFocus = false

    @Volatile
    var isPlaying: Boolean = false
        private set

    fun start() {
        val minBuf = AudioTrack.getMinBufferSize(sampleRate, AudioFormat.CHANNEL_OUT_MONO, PCM)
        val built = AudioTrack.Builder()
            .setAudioAttributes(attributes)
            .setAudioFormat(
                AudioFormat.Builder()
                    .setEncoding(PCM)
                    .setSampleRate(sampleRate)
                    .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                    .build(),
            )
            .setTransferMode(AudioTrack.MODE_STREAM)
            .setBufferSizeInBytes(maxOf(minBuf * 2, sampleRate * 2 * HOLD_MS / 1000))
            .build()
        synchronized(trackLock) {
            track = built
        }
        running = true
        built.play()
        player = Thread(::loop, "mayen-tv-play").apply { start() }
    }

    fun play(pcm: ByteArray) {
        if (running && pcm.isNotEmpty()) {
            queue.put(pcm)
        }
    }

    // Yeni PTT açıldığında çalan eski cevabı anında susturur
    fun clear() {
        queue.clear()
        clearRequested.set(true)
        synchronized(trackLock) {
            track?.let {
                try {
                    it.pause()
                    it.flush()
                    it.play()
                } catch (e: IllegalStateException) {
                    Log.w(TAG, "flush failed: $e")
                }
            }
        }
        abandonFocus()
        setPlaying(false)
    }

    fun stop() {
        running = false
        queue.clear()
        player?.interrupt()
        player?.join(1000)
        player = null
        synchronized(trackLock) {
            track?.let {
                try {
                    it.stop()
                } catch (_: IllegalStateException) {
                }
                it.release()
            }
            track = null
        }
        abandonFocus()
        setPlaying(false)
    }

    private fun requestFocus() {
        if (hasFocus) return
        val result = manager.requestAudioFocus(focusRequest)
        hasFocus = result == AudioManager.AUDIOFOCUS_REQUEST_GRANTED
        Log.i(TAG, "requestAudioFocus(MAY_DUCK): granted=$hasFocus (code=$result)")
    }

    private fun abandonFocus() {
        if (!hasFocus) return
        hasFocus = false
        manager.abandonAudioFocusRequest(focusRequest)
        Log.i(TAG, "abandonAudioFocus")
    }

    private fun setPlaying(active: Boolean) {
        if (isPlaying == active) return
        isPlaying = active
        UiState.update { it.copy(playing = active) }
    }

    private fun loop() {
        val held = ArrayList<ByteArray>()
        var heldBytes = 0
        var since = 0L
        var writtenFrames = 0L
        var lastWriteMs = 0L
        val enoughBytes = sampleRate * 2 * HOLD_MS / 1000

        fun writeChunk(data: ByteArray) {
            val current = synchronized(trackLock) { track } ?: return
            requestFocus()
            setPlaying(true)
            val wrote = current.write(data, 0, data.size)
            if (wrote > 0) {
                writtenFrames += wrote / 2
                lastWriteMs = SystemClock.elapsedRealtime()
            }
        }

        fun flushHeld() {
            for (chunk in held) writeChunk(chunk)
            held.clear()
            heldBytes = 0
        }

        while (running) {
            if (clearRequested.getAndSet(false)) {
                held.clear()
                heldBytes = 0
                writtenFrames = 0
                lastWriteMs = 0
            }
            val pcm = try {
                queue.poll(POLL_MS, TimeUnit.MILLISECONDS)
            } catch (_: InterruptedException) {
                break
            }
            if (clearRequested.getAndSet(false)) {
                held.clear()
                heldBytes = 0
                writtenFrames = 0
                lastWriteMs = 0
                continue
            }
            val current = synchronized(trackLock) { track } ?: break
            val head = current.playbackHeadPosition.toLong().and(0xFFFFFFFFL)
            val pendingFrames = writtenFrames - head

            if (pcm == null) {
                if (held.isNotEmpty() && SystemClock.elapsedRealtime() - since >= HOLD_MS) {
                    flushHeld()
                } else if (
                    isPlaying &&
                    held.isEmpty() &&
                    pendingFrames <= 0 &&
                    lastWriteMs > 0 &&
                    SystemClock.elapsedRealtime() - lastWriteMs >= FOCUS_RELEASE_DELAY_MS
                ) {
                    abandonFocus()
                    setPlaying(false)
                }
                continue
            }

            if (pendingFrames > 0 && held.isEmpty()) {
                writeChunk(pcm)
                continue
            }
            if (held.isEmpty()) since = SystemClock.elapsedRealtime()
            held.add(pcm)
            heldBytes += pcm.size
            if (heldBytes >= enoughBytes) flushHeld()
        }
    }
}
