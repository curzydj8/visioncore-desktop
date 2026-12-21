package me.crozz.visioncore

import android.app.Service
import android.content.Intent
import android.graphics.PixelFormat
import android.os.Build
import android.os.IBinder
import android.view.Gravity
import android.view.MotionEvent
import android.view.WindowManager
import android.webkit.WebView
import android.webkit.WebViewClient

/** Floating-window end: draggable overlay WebView onto the same console
 *  backend, so Android state syncs with Web/Windows/Linux via WebSocket.
 *  Requires SYSTEM_ALERT_WINDOW granted by the user (checked in Activity). */
class OverlayService : Service() {
    private var wm: WindowManager? = null
    private var view: WebView? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (view != null) return START_STICKY
        val url = intent?.getStringExtra("console_url") ?: MainActivity.DEFAULT_URL
        wm = getSystemService(WINDOW_SERVICE) as WindowManager
        val web = WebView(this)
        web.settings.javaScriptEnabled = true
        web.settings.domStorageEnabled = true
        web.webViewClient = WebViewClient()
        web.loadUrl(url)
        val type = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O)
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
        else @Suppress("DEPRECATION") WindowManager.LayoutParams.TYPE_PHONE
        val params = WindowManager.LayoutParams(
            720, 1000, type,
            WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL,
            PixelFormat.TRANSLUCENT
        ).apply { gravity = Gravity.TOP or Gravity.END; x = 16; y = 120 }
        // Drag by touching the top strip of the overlay.
        var downX = 0f; var downY = 0f; var startX = 0; var startY = 0
        web.setOnTouchListener { _, ev ->
            if (ev.y < 80f) {
                when (ev.action) {
                    MotionEvent.ACTION_DOWN -> { downX = ev.rawX; downY = ev.rawY; startX = params.x; startY = params.y; true }
                    MotionEvent.ACTION_MOVE -> {
                        params.x = startX - (ev.rawX - downX).toInt()
                        params.y = startY + (ev.rawY - downY).toInt()
                        wm?.updateViewLayout(web, params); true
                    }
                    else -> false
                }
            } else false
        }
        wm?.addView(web, params)
        view = web
        return START_STICKY
    }

    override fun onDestroy() {
        view?.let { wm?.removeView(it); it.destroy() }
        view = null
        super.onDestroy()
    }
}
