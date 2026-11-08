package com.omargamal7.aigroupchat;

import android.app.Activity;
import android.app.DownloadManager;
import android.app.PendingIntent;
import android.content.ActivityNotFoundException;
import android.content.ClipData;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.os.Handler;
import android.os.Looper;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.webkit.URLUtil;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.TextView;
import android.widget.Toast;

import java.net.HttpURLConnection;
import java.net.URL;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * AI Group Chat for Android: a full-screen window onto the group chat server that runs in Termux.
 *
 * The three AI CLIs and their subscription logins live in Termux, so this app doesn't run them.
 * Whenever it can't reach the server, it asks Termux (RUN_COMMAND intent) to run
 * ~/ai-groupchat/launch.sh --print, which starts the server if needed and prints the chat URL
 * with its access token. Termux sends that output back through a PendingIntent.
 */
public class MainActivity extends Activity {

    static final String TERMUX_PACKAGE = "com.termux";
    static final String PERMISSION_RUN_COMMAND = "com.termux.permission.RUN_COMMAND";
    static final String LAUNCHER = "/data/data/com.termux/files/home/ai-groupchat/launch.sh";
    static final String TERMUX_HOME = "/data/data/com.termux/files/home";
    static final String SERVER = "http://127.0.0.1:8765/";
    static final int REQ_PERMISSION = 1;
    static final int REQ_FILES = 2;
    static final long LAUNCH_TIMEOUT_MS = 30_000;
    static final int MAX_AUTO_RETRIES = 2;

    /** The live activity; TermuxResultReceiver hands Termux's reply to it. */
    static MainActivity current;

    private final Handler ui = new Handler(Looper.getMainLooper());
    private final ExecutorService io = Executors.newSingleThreadExecutor();
    private SharedPreferences prefs;

    private WebView web;
    private LinearLayout overlay;
    private ProgressBar spinner;
    private TextView message;
    private LinearLayout buttons;
    private ValueCallback<Uri[]> pendingFiles;

    private String chatUrl;          // last URL (with token) printed by launch.sh
    private boolean pageLoaded;      // the WebView currently shows a working chat page
    private boolean loadFailed;      // the current page load hit a network error
    private int autoRetries;         // automatic restarts since the last good page load
    private int launchSeq;           // id of the latest RUN_COMMAND request
    private int launchInFlight;      // id we're waiting on, 0 = none
    private boolean launchQuiet;     // the request in flight is only a background token check

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        prefs = getSharedPreferences("aigc", MODE_PRIVATE);
        chatUrl = prefs.getString("chat_url", null);
        buildUi();
        current = this;
        connect();
    }

    @Override
    protected void onResume() {
        super.onResume();
        current = this;
        web.onResume();
        if (pageLoaded) checkStillUp();
    }

    @Override
    protected void onPause() {
        web.onPause();
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        if (current == this) current = null;
        io.shutdownNow();
        web.destroy();
        super.onDestroy();
    }

    @Override
    public void onBackPressed() {
        if (web.canGoBack()) web.goBack();
        else super.onBackPressed();
    }

    // ---- connecting -------------------------------------------------------------------------

    /** Show the chat: load the saved URL at once if the server answers, otherwise start it. */
    private void connect() {
        io.execute(() -> {
            boolean up = serverUp();
            ui.post(() -> {
                if (isFinishing() || isDestroyed()) return;
                if (up && chatUrl != null) {
                    showChat(chatUrl);
                    launch(true);   // confirm the token in the background (also takes Termux's wake lock)
                } else {
                    showStatus(getString(R.string.starting), false);
                    launch(false);
                }
            });
        });
    }

    /** Back from the background: if the server died meanwhile, bring it back and reload. */
    private void checkStillUp() {
        io.execute(() -> {
            boolean up = serverUp();
            if (!up) ui.post(() -> {
                if (isFinishing() || isDestroyed()) return;
                pageLoaded = false;
                showStatus(getString(R.string.reconnecting), false);
                launch(false);
            });
        });
    }

    /** Ask Termux to run launch.sh --print. The reply arrives in onLauncherResult(). */
    private void launch(boolean quiet) {
        if (checkSelfPermission(PERMISSION_RUN_COMMAND) != PackageManager.PERMISSION_GRANTED) {
            if (!quiet) showStatus(getString(R.string.need_permission), true);
            requestPermissions(new String[]{PERMISSION_RUN_COMMAND}, REQ_PERMISSION);
            return;
        }
        if (launchInFlight != 0) {
            if (!quiet) launchQuiet = false;
            return;
        }
        final int seq = ++launchSeq;
        launchInFlight = seq;
        launchQuiet = quiet;

        Intent reply = new Intent(this, TermuxResultReceiver.class);
        int flags = PendingIntent.FLAG_ONE_SHOT
                | (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S ? PendingIntent.FLAG_MUTABLE : 0);
        PendingIntent pending = PendingIntent.getBroadcast(this, seq, reply, flags);

        Intent cmd = new Intent("com.termux.RUN_COMMAND");
        cmd.setClassName(TERMUX_PACKAGE, "com.termux.app.RunCommandService");
        cmd.putExtra("com.termux.RUN_COMMAND_PATH", LAUNCHER);
        cmd.putExtra("com.termux.RUN_COMMAND_ARGUMENTS", new String[]{"--print"});
        cmd.putExtra("com.termux.RUN_COMMAND_WORKDIR", TERMUX_HOME);
        cmd.putExtra("com.termux.RUN_COMMAND_BACKGROUND", true);
        cmd.putExtra("com.termux.RUN_COMMAND_PENDING_INTENT", pending);
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) startForegroundService(cmd);
            else startService(cmd);
        } catch (RuntimeException e) {
            launchInFlight = 0;
            if (!quiet || !pageLoaded) {
                showStatus(getString(R.string.termux_unreachable, String.valueOf(e.getMessage())), true);
            }
            return;
        }
        ui.postDelayed(() -> {
            if (launchInFlight != seq) return;
            launchInFlight = 0;
            if (!pageLoaded) showStatus(getString(R.string.termux_timeout), true);
        }, LAUNCH_TIMEOUT_MS);
    }

    /** Called by TermuxResultReceiver with Termux's result bundle (stdout, stderr, exitCode, err, errmsg). */
    void onLauncherResult(Bundle result) {
        boolean quiet = launchQuiet;
        launchInFlight = 0;
        String out = result == null ? "" : result.getString("stdout", "");
        String err = result == null ? "" : result.getString("stderr", "");
        String errmsg = result == null ? getString(R.string.no_result) : result.getString("errmsg", "");

        String url = null;
        for (String line : (out == null ? "" : out).split("\n")) {
            line = line.trim();
            if (line.startsWith("http://127.0.0.1:") && line.contains("?t=") && !line.endsWith("?t=")) url = line;
        }
        if (url != null) {
            boolean changed = !url.equals(chatUrl);
            chatUrl = url;
            prefs.edit().putString("chat_url", url).apply();
            if (!pageLoaded || changed) showChat(url);
            return;
        }
        if (quiet && pageLoaded) return;   // background check failed but the page works: leave it
        String detail = notEmpty(errmsg) ? errmsg : notEmpty(err) ? err : notEmpty(out) ? out : "";
        showStatus(getString(R.string.start_failed, detail.trim()), true);
    }

    private static boolean notEmpty(String s) {
        return s != null && !s.trim().isEmpty();
    }

    /** True if anything answers on the server port. Call off the main thread. */
    private static boolean serverUp() {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(SERVER).openConnection();
            c.setConnectTimeout(1500);
            c.setReadTimeout(3000);
            c.setUseCaches(false);
            return c.getResponseCode() > 0;
        } catch (Exception e) {
            return false;
        } finally {
            if (c != null) c.disconnect();
        }
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode != REQ_PERMISSION) return;
        if (grantResults.length > 0 && grantResults[0] == PackageManager.PERMISSION_GRANTED) {
            showStatus(getString(R.string.starting), false);
            launch(false);
        } else {
            showStatus(getString(R.string.need_permission), true);
        }
    }

    // ---- UI ---------------------------------------------------------------------------------

    private void showChat(String url) {
        overlay.setVisibility(View.GONE);
        web.loadUrl(url);
    }

    private void showStatus(String text, boolean error) {
        overlay.setVisibility(View.VISIBLE);
        spinner.setVisibility(error ? View.GONE : View.VISIBLE);
        buttons.setVisibility(error ? View.VISIBLE : View.GONE);
        message.setText(text);
    }

    private int dp(int v) {
        return Math.round(TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, v, getResources().getDisplayMetrics()));
    }

    private void buildUi() {
        FrameLayout root = new FrameLayout(this);

        web = new WebView(this);
        web.setBackgroundColor(getColor(R.color.bg));
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(false);
        web.setWebViewClient(new ChatClient());
        web.setWebChromeClient(new ChatChrome());
        web.setDownloadListener(this::download);
        root.addView(web, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));

        overlay = new LinearLayout(this);
        overlay.setOrientation(LinearLayout.VERTICAL);
        overlay.setGravity(Gravity.CENTER);
        overlay.setBackgroundColor(getColor(R.color.bg));
        overlay.setPadding(dp(32), dp(32), dp(32), dp(32));
        overlay.setClickable(true);   // keep taps from reaching the page underneath

        spinner = new ProgressBar(this);
        overlay.addView(spinner);

        message = new TextView(this);
        message.setTextColor(getColor(R.color.fg));
        message.setTextSize(TypedValue.COMPLEX_UNIT_SP, 16);
        message.setGravity(Gravity.CENTER);
        message.setPadding(0, dp(16), 0, dp(16));
        overlay.addView(message);

        buttons = new LinearLayout(this);
        buttons.setOrientation(LinearLayout.HORIZONTAL);
        buttons.setGravity(Gravity.CENTER);
        Button retry = new Button(this);
        retry.setText(R.string.retry);
        retry.setOnClickListener(v -> {
            autoRetries = 0;
            showStatus(getString(R.string.starting), false);
            launch(false);
        });
        Button openTermux = new Button(this);
        openTermux.setText(R.string.open_termux);
        openTermux.setOnClickListener(v -> {
            Intent i = getPackageManager().getLaunchIntentForPackage(TERMUX_PACKAGE);
            if (i != null) startActivity(i);
        });
        buttons.addView(retry);
        buttons.addView(openTermux);
        overlay.addView(buttons);

        root.addView(overlay, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        setContentView(root);
        showStatus(getString(R.string.starting), false);
    }

    /** Exports and non-inline attachments: save them to Downloads. */
    private void download(String url, String userAgent, String contentDisposition, String mimeType, long length) {
        String name = URLUtil.guessFileName(url, contentDisposition, mimeType);
        try {
            DownloadManager.Request req = new DownloadManager.Request(Uri.parse(url));
            req.setTitle(name);
            if (mimeType != null) req.setMimeType(mimeType);
            req.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
            req.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, name);
            ((DownloadManager) getSystemService(DOWNLOAD_SERVICE)).enqueue(req);
            Toast.makeText(this, getString(R.string.downloading, name), Toast.LENGTH_SHORT).show();
        } catch (RuntimeException e) {
            openExternally(Uri.parse(url));
        }
    }

    private void openExternally(Uri uri) {
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, uri));
        } catch (ActivityNotFoundException ignored) {
            // nothing can open it
        }
    }

    // ---- file picker ------------------------------------------------------------------------

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        if (requestCode != REQ_FILES) {
            super.onActivityResult(requestCode, resultCode, data);
            return;
        }
        if (pendingFiles == null) return;
        Uri[] uris = null;
        if (resultCode == RESULT_OK && data != null) {
            ClipData clip = data.getClipData();
            if (clip != null && clip.getItemCount() > 0) {
                uris = new Uri[clip.getItemCount()];
                for (int i = 0; i < uris.length; i++) uris[i] = clip.getItemAt(i).getUri();
            } else if (data.getData() != null) {
                uris = new Uri[]{data.getData()};
            }
        }
        pendingFiles.onReceiveValue(uris);
        pendingFiles = null;
    }

    private class ChatChrome extends WebChromeClient {
        @Override
        public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
            if (pendingFiles != null) pendingFiles.onReceiveValue(null);
            pendingFiles = callback;
            Intent pick = params.createIntent();
            if (params.getMode() == FileChooserParams.MODE_OPEN_MULTIPLE) {
                pick.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
            }
            try {
                startActivityForResult(pick, REQ_FILES);
                return true;
            } catch (ActivityNotFoundException e) {
                pendingFiles = null;
                Toast.makeText(MainActivity.this, R.string.no_file_picker, Toast.LENGTH_SHORT).show();
                return false;
            }
        }
    }

    // ---- navigation -------------------------------------------------------------------------

    private class ChatClient extends WebViewClient {
        @Override
        public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
            Uri u = request.getUrl();
            String scheme = u.getScheme();
            if (u.toString().startsWith(SERVER) || "blob".equals(scheme) || "data".equals(scheme)) return false;
            openExternally(u);   // links in replies open in your browser
            return true;
        }

        @Override
        public void onPageStarted(WebView view, String url, Bitmap favicon) {
            loadFailed = false;
        }

        @Override
        public void onPageFinished(WebView view, String url) {
            if (!loadFailed && url != null && url.startsWith(SERVER)) {
                pageLoaded = true;
                autoRetries = 0;
                overlay.setVisibility(View.GONE);
            }
        }

        @Override
        public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
            if (!request.isForMainFrame()) return;
            loadFailed = true;
            pageLoaded = false;
            if (autoRetries < MAX_AUTO_RETRIES) {
                autoRetries++;
                showStatus(getString(R.string.reconnecting), false);
                launch(false);
            } else {
                showStatus(getString(R.string.cant_connect), true);
            }
        }
    }
}
