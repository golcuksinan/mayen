package com.mayen

import android.os.Handler
import android.os.Looper
import java.util.concurrent.CopyOnWriteArraySet

data class Snapshot(
    val server: String = "",
    val connection: String = "disconnected",
    val sessionState: String = "idle",
    val capturing: Boolean = false,
    val playing: Boolean = false,
    val userText: String = "",
    val assistantText: String = "",
    val toolName: String = "",
    val fault: String = "",
)

// Alt şerit (`MayenSession`) ve ayar ekranı (`MainActivity`) bu tek durum kaynağını dinler.
object UiState {
    private val main = Handler(Looper.getMainLooper())
    private val listeners = CopyOnWriteArraySet<(Snapshot) -> Unit>()

    @Volatile
    var current: Snapshot = Snapshot()
        private set

    fun observe(listener: (Snapshot) -> Unit) {
        listeners.add(listener)
        val snap = current
        main.post { listener(snap) }
    }

    fun remove(listener: (Snapshot) -> Unit) {
        listeners.remove(listener)
    }

    fun update(transform: (Snapshot) -> Snapshot) {
        main.post {
            val next = transform(current)
            if (next != current) {
                current = next
                for (listener in listeners) listener(next)
            }
        }
    }
}
