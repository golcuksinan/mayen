package com.mayen

import android.animation.ArgbEvaluator
import android.animation.ValueAnimator
import android.content.Context
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.Path
import android.graphics.RectF
import android.view.View
import android.view.animation.AccelerateDecelerateInterpolator
import android.view.animation.LinearInterpolator

// Mayen 3 parçalı M işareti (desktop/src/Mark.tsx, 67.06 × 58).
// Durum geçişleri yaylanmasız `Metis.EASE` eğrisiyle (450 ms, fault/offline 900 ms) akıcı
// interpolasyon yapar; boştayken hiç animasyon çalışmaz (%0 CPU). Köşe parantezi yok.
enum class MarkPose {
    IDLE,
    LISTENING,
    THINKING,
    SPEAKING,
    AWAITING,
    FAULT,
    OFFLINE,
}

private data class PoseTarget(
    val dx: Float,
    val vDy: Float,
    val barColor: Int,
    val vColor: Int,
    val barAlpha: Float,
    val vAlpha: Float,
    val ringAlpha: Float,
)

class MarkView(context: Context) : View(context) {
    private val barPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val vPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val ringPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.BUTT
    }
    private val vPath = Path()
    private val ringRect = RectF()
    private val argb = ArgbEvaluator()

    private var pose: MarkPose = MarkPose.IDLE
    private var cur = targetFor(MarkPose.IDLE)
    private var from = cur
    private var to = cur

    private var breath: Float = 0f
    private var spinDeg: Float = 0f

    private var transitionAnim: ValueAnimator? = null
    private var loopAnim: ValueAnimator? = null
    private var spinAnim: ValueAnimator? = null

    fun setPose(next: MarkPose) {
        if (pose == next) return
        pose = next

        from = cur
        to = targetFor(next)
        val durationMs = if (next == MarkPose.FAULT || next == MarkPose.OFFLINE) 900L else 450L

        transitionAnim?.cancel()
        transitionAnim = ValueAnimator.ofFloat(0f, 1f).apply {
            duration = durationMs
            interpolator = Metis.EASE
            addUpdateListener { anim ->
                val t = anim.animatedValue as Float
                cur = PoseTarget(
                    dx = lerp(from.dx, to.dx, t),
                    vDy = lerp(from.vDy, to.vDy, t),
                    barColor = argb.evaluate(t, from.barColor, to.barColor) as Int,
                    vColor = argb.evaluate(t, from.vColor, to.vColor) as Int,
                    barAlpha = lerp(from.barAlpha, to.barAlpha, t),
                    vAlpha = lerp(from.vAlpha, to.vAlpha, t),
                    ringAlpha = lerp(from.ringAlpha, to.ringAlpha, t),
                )
                invalidate()
            }
            start()
        }

        loopAnim?.cancel()
        loopAnim = null
        breath = 0f
        if (next == MarkPose.SPEAKING || next == MarkPose.AWAITING) {
            loopAnim = ValueAnimator.ofFloat(0f, 1f).apply {
                duration = if (next == MarkPose.SPEAKING) 1100L else 1600L
                repeatMode = ValueAnimator.REVERSE
                repeatCount = ValueAnimator.INFINITE
                interpolator = AccelerateDecelerateInterpolator()
                addUpdateListener {
                    breath = it.animatedValue as Float
                    invalidate()
                }
                start()
            }
        }

        if (next == MarkPose.THINKING) {
            if (spinAnim == null) {
                spinAnim = ValueAnimator.ofFloat(0f, 360f).apply {
                    duration = 2400L
                    repeatCount = ValueAnimator.INFINITE
                    interpolator = LinearInterpolator()
                    addUpdateListener {
                        spinDeg = it.animatedValue as Float
                        invalidate()
                    }
                    start()
                }
            }
        } else {
            spinAnim?.cancel()
            spinAnim = null
        }
    }

    override fun onDetachedFromWindow() {
        transitionAnim?.cancel()
        loopAnim?.cancel()
        spinAnim?.cancel()
        transitionAnim = null
        loopAnim = null
        spinAnim = null
        super.onDetachedFromWindow()
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val w = width.toFloat()
        val h = height.toFloat()
        if (w <= 0f || h <= 0f) return

        val size = minOf(w, h)
        val cx = w / 2f
        val cy = h / 2f

        // Eksik çizgili ince halka (`Mark.tsx` Ring): yalnızca düşünürken yavaşça döner
        if (cur.ringAlpha > 0.01f) {
            val radius = size * 0.44f
            ringRect.set(cx - radius, cy - radius, cx + radius, cy + radius)
            ringPaint.color = Metis.FG_3
            ringPaint.alpha = (cur.ringAlpha * 255f).toInt().coerceIn(0, 255)
            ringPaint.strokeWidth = maxOf(1f, size * 0.032f)
            canvas.save()
            canvas.rotate(spinDeg - 90f, cx, cy)
            canvas.drawArc(ringRect, 0f, 310f, false, ringPaint)
            canvas.restore()
        }

        // Ölçüler: Mark.tsx (67.06 × 58, dikme 12.69)
        val unitW = 67.06f
        val unitH = 58f
        val barW = 12.69f
        val scale = (size * 0.56f) / unitW

        canvas.save()
        canvas.translate(cx, cy)
        canvas.scale(scale, scale)
        canvas.translate(-unitW / 2f, -unitH / 2f)

        val leftScaleY = if (pose == MarkPose.SPEAKING) 1f - 0.10f * breath else 1f
        val rightScaleY = if (pose == MarkPose.SPEAKING) 1f - 0.10f * (1f - breath) else 1f
        val awaitingVAlpha = if (pose == MarkPose.AWAITING) 1f - 0.65f * breath else 1f

        barPaint.color = cur.barColor
        barPaint.alpha = (cur.barAlpha * 255f).toInt().coerceIn(0, 255)

        // Sol dikme
        canvas.save()
        canvas.translate(-cur.dx, unitH / 2f)
        canvas.scale(1f, leftScaleY)
        canvas.drawRect(0f, -unitH / 2f, barW, unitH / 2f, barPaint)
        canvas.restore()

        // Sağ dikme
        canvas.save()
        canvas.translate(cur.dx, unitH / 2f)
        canvas.scale(1f, rightScaleY)
        canvas.drawRect(unitW - barW, -unitH / 2f, unitW, unitH / 2f, barPaint)
        canvas.restore()

        // Ayrık V
        vPaint.color = cur.vColor
        vPaint.alpha = (cur.vAlpha * awaitingVAlpha * 255f).toInt().coerceIn(0, 255)
        vPath.reset()
        vPath.moveTo(19.94f, 5.04f + cur.vDy)
        vPath.lineTo(33.53f, 23.96f + cur.vDy)
        vPath.lineTo(47.12f, 5.04f + cur.vDy)
        vPath.lineTo(47.12f, 25.04f + cur.vDy)
        vPath.lineTo(33.53f, 43.96f + cur.vDy)
        vPath.lineTo(19.94f, 25.04f + cur.vDy)
        vPath.close()
        canvas.drawPath(vPath, vPaint)

        canvas.restore()
    }

    private fun targetFor(p: MarkPose): PoseTarget = when (p) {
        MarkPose.IDLE -> PoseTarget(0f, 0f, Metis.FG, Metis.FG_3, 1f, 1f, 0.30f)
        MarkPose.LISTENING -> PoseTarget(3f, -2f, Metis.FG, Metis.ACCENT, 1f, 1f, 0.65f)
        MarkPose.THINKING -> PoseTarget(0f, 0f, Metis.FG, Metis.FG, 1f, 1f, 0.85f)
        MarkPose.SPEAKING -> PoseTarget(0f, 0f, Metis.FG, Metis.ACCENT, 1f, 1f, 0.65f)
        MarkPose.AWAITING -> PoseTarget(0f, 0f, Metis.ACCENT, Metis.ACCENT, 1f, 1f, 0.65f)
        MarkPose.FAULT -> PoseTarget(0f, 58f - 43.96f, Metis.FG, Metis.ACCENT, 0.45f, 1f, 0.45f)
        MarkPose.OFFLINE -> PoseTarget(12f, 10f, Metis.FG, Metis.FG_3, 0.35f, 0.35f, 0f)
    }

    private fun lerp(a: Float, b: Float, t: Float): Float = a + (b - a) * t
}
