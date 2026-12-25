package com.mayen

import android.content.Context
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.Drawable
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.LayerDrawable
import android.graphics.drawable.StateListDrawable
import android.view.animation.PathInterpolator

// METIS Design Language (`../metis-design/tokens.json` — `gece` atmosferi).
// 3 ton + 1 sinyal (#F04664); gökkuşağı durum renkleri, gölge, gradyan ve köşe parantezi yok.
object Metis {
    val BG = Color.parseColor("#060B11")
    val BG_OVERLAY = Color.parseColor("#F2060B11")
    val BG_ALERT = Color.parseColor("#11080B")
    val BG_ALERT_OVERLAY = Color.parseColor("#F511080B")

    val FG = Color.parseColor("#E8EDF4")
    val FG_2 = Color.parseColor("#99E8EDF4") // %60
    val FG_3 = Color.parseColor("#57E8EDF4") // %34

    val HAIRLINE = Color.parseColor("#1FE8EDF4") // %12
    val HAIRLINE_STRONG = Color.parseColor("#4DE8EDF4") // %30
    val HOVER = Color.parseColor("#14E8EDF4")

    val ACCENT = Color.parseColor("#F04664")
    val ACCENT_SOFT = Color.parseColor("#1FF04664") // %12

    val BTN_FILL = Color.parseColor("#E8EDF4")
    val BTN_FILL_FG = Color.parseColor("#060B11")

    // Yaylanmasız eğri: cubic-bezier(0.2, 0.7, 0.2, 1)
    val EASE = PathInterpolator(0.2f, 0.7f, 0.2f, 1f)

    fun regular(context: Context): Typeface = context.resources.getFont(R.font.montserrat_regular)
    fun bold(context: Context): Typeface = context.resources.getFont(R.font.montserrat_bold)
    fun extraBold(context: Context): Typeface = context.resources.getFont(R.font.montserrat_extrabold)

    // Yalnızca alt çizgili metin girişi (.m-input)
    fun underlineInput(density: Float): Drawable {
        fun dp(v: Int) = (v * density).toInt()
        fun line(color: Int, heightPx: Int): Drawable {
            val stroke = GradientDrawable().apply { setColor(color) }
            val bg = GradientDrawable().apply { setColor(Color.TRANSPARENT) }
            return LayerDrawable(arrayOf(bg, stroke)).apply {
                setLayerInset(1, 0, dp(42), 0, 0)
                setLayerHeight(1, maxOf(1, heightPx))
                setLayerGravity(1, android.view.Gravity.BOTTOM)
            }
        }
        return StateListDrawable().apply {
            addState(intArrayOf(android.R.attr.state_focused), line(FG, dp(2)))
            addState(intArrayOf(), line(HAIRLINE_STRONG, dp(1)))
        }
    }

    // Dolu birincil buton (.m-btn-solid, 5px radius)
    fun solidButton(density: Float): Drawable {
        val r = 5f * density
        val focused = GradientDrawable().apply {
            setColor(BTN_FILL)
            cornerRadius = r
            setStroke((2f * density).toInt(), ACCENT)
        }
        val normal = GradientDrawable().apply {
            setColor(BTN_FILL)
            cornerRadius = r
        }
        return StateListDrawable().apply {
            addState(intArrayOf(android.R.attr.state_focused), focused)
            addState(intArrayOf(), normal)
        }
    }

    // İnce çerçeveli ikincil buton (.m-btn-outline, 5px radius)
    fun outlineButton(density: Float): Drawable {
        val r = 5f * density
        val focused = GradientDrawable().apply {
            setColor(HOVER)
            cornerRadius = r
            setStroke((1.5f * density).toInt(), FG)
        }
        val normal = GradientDrawable().apply {
            setColor(Color.TRANSPARENT)
            cornerRadius = r
            setStroke(maxOf(1, density.toInt()), HAIRLINE_STRONG)
        }
        return StateListDrawable().apply {
            addState(intArrayOf(android.R.attr.state_focused), focused)
            addState(intArrayOf(), normal)
        }
    }

    // Çerçevesiz üçüncül buton (.m-btn-text)
    fun textButton(density: Float): Drawable {
        val r = 5f * density
        val focused = GradientDrawable().apply {
            setColor(HOVER)
            cornerRadius = r
            setStroke(maxOf(1, density.toInt()), HAIRLINE_STRONG)
        }
        val normal = GradientDrawable().apply {
            setColor(Color.TRANSPARENT)
            cornerRadius = r
        }
        return StateListDrawable().apply {
            addState(intArrayOf(android.R.attr.state_focused), focused)
            addState(intArrayOf(), normal)
        }
    }
}
