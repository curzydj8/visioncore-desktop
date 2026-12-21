package me.crozz.visioncore

import android.app.Activity
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.provider.Settings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Toast

/** Full-screen end: WebView onto the shared console backend.
 *  Server URL/token come from intent extras or defaults; token is never logged. */
class MainActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val url = intent.getStringExtra("console_url") ?: DEFAULT_URL
        val web = WebView(this)
        web.settings.javaScriptEnabled = true
        web.settings.domStorageEnabled = true
        web.webViewClient = WebViewClient()
        setContentView(web)
        web.loadUrl(url)
        maybeStartOverlay(url)
    }

    private fun maybeStartOverlay(url: String) {
        if (Settings.canDrawOverlays(this)) {
            startService(Intent(this, OverlayService::class.java).putExtra("console_url", url))
        } else {
            Toast.makeText(this, "悬浮窗未授权：设置>应用>VisionCore>显示在其他应用上层", Toast.LENGTH_LONG).show()
            // Guide user to the grant screen; do not force.
            startActivity(
                Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION, Uri.parse("package:$packageName"))
            )
        }
    }

    companion object { const val DEFAULT_URL = "http://127.0.0.1:8772/" }
}
