package com.omargamal7.aigroupchat;

import android.Manifest;
import android.app.Activity;
import android.app.PendingIntent;
import android.content.ActivityNotFoundException;
import android.content.ClipData;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.database.Cursor;
import android.graphics.Bitmap;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.provider.OpenableColumns;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.webkit.JavascriptInterface;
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

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.ArrayList;
import java.util.List;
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
    static final int REQ_NOTIFY = 3;
    static final int REQ_SAVE_DOCUMENT = 4;
    static final long LAUNCH_TIMEOUT_MS = 30_000;
    static final int MAX_AUTO_RETRIES = 2;
    static final int MAX_UPLOAD = 25 * 1024 * 1024;   // same limit as the server
    static final int MAX_SHARED_FILES = 6;            // same limit as one message

    /** The live activity; TermuxResultReceiver hands Termux's reply to it. */
    static MainActivity current;
    /** The chat is on screen. WaitService only posts "Replies ready" when it isn't. */
    static volatile boolean visible;

    private final Handler ui = new Handler(Looper.getMainLooper());
    private final ExecutorService io = Executors.newSingleThreadExecutor();
    private SharedPreferences prefs;

    private WebView web;
    private LinearLayout overlay;
    private ProgressBar spinner;
    private TextView message;
    private LinearLayout buttons;
    private ValueCallback<Uri[]> pendingFiles;
    private PendingDownload pendingDownload;

    private String chatUrl;          // last URL (with token) printed by launch.sh
    private boolean pageLoaded;      // the WebView currently shows a working chat page
    private boolean loadFailed;      // the current page load hit a network error
    private int autoRetries;         // automatic restarts since the last good page load
    private int launchSeq;           // id of the latest RUN_COMMAND request
    private int launchInFlight;      // id we're waiting on, 0 = none
    private boolean launchQuiet;     // the request in flight is only a background token check
    private Intent pendingShare;     // files/text shared into the app, waiting for the chat page

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        prefs = getSharedPreferences("aigc", MODE_PRIVATE);
        chatUrl = prefs.getString("chat_url", null);
        buildUi();
        current = this;
        connect();
        handleShare(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleShare(intent);
    }

    @Override
    protected void onResume() {
        super.onResume();
        current = this;
        visible = true;
        web.onResume();
        if (pageLoaded) checkStillUp();
    }

    @Override
    protected void onPause() {
        visible = false;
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
            boolean up = serverUp(chatUrl);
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
            boolean up = serverUp(chatUrl);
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
            final String candidate = url;
            io.execute(() -> {
                boolean trusted = serverUp(candidate);
                ui.post(() -> {
                    if (isFinishing() || isDestroyed()) return;
                    if (!trusted) {
                        showStatus("Local server identity could not be verified. Restart the trusted server.", true);
                        return;
                    }
                    boolean changed = !candidate.equals(chatUrl);
                    chatUrl = candidate;
                    prefs.edit().putString("chat_url", candidate).apply();
                    if (!pageLoaded || changed) showChat(candidate);
                });
            });
            return;
        }
        if (quiet && pageLoaded) return;   // background check failed but the page works: leave it
        String detail = notEmpty(errmsg) ? errmsg : notEmpty(err) ? err : notEmpty(out) ? out : "";
        showStatus(getString(R.string.start_failed, detail.trim()), true);
    }

    private static boolean notEmpty(String s) {
        return s != null && !s.trim().isEmpty();
    }

    /** Verify the listener before loading a token-bearing URL. Call off the main thread. */
    private static boolean serverUp(String url) {
        if (url == null) return false;
        Uri uri = Uri.parse(url);
        if (!"http".equals(uri.getScheme()) || !"127.0.0.1".equals(uri.getHost())
                || uri.getPort() != 8765) return false;
        return ServerIdentity.verify(SERVER, uri.getQueryParameter("t"));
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
        web.addJavascriptInterface(new Bridge(), "AIGCApp");   // the page calls AIGCApp.turnStarted()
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

    private static final class PendingDownload {
        final String url, token;
        PendingDownload(String url, String token) { this.url = url; this.token = token; }
    }

    /** Save authenticated downloads through SAF; never pass a bearer URL to another app. */
    private void download(String url, String userAgent, String contentDisposition, String mimeType, long length) {
        Uri source = Uri.parse(url);
        String path = source.getPath();
        if (!"http".equals(source.getScheme()) || !"127.0.0.1".equals(source.getHost())
                || source.getPort() != 8765 || source.getUserInfo() != null
                || !("/api/file".equals(path) || "/api/export".equals(path)) || chatUrl == null) {
            Toast.makeText(this, "Unsupported download source", Toast.LENGTH_SHORT).show();
            return;
        }
        if (pendingDownload != null) return;
        Uri.Builder safe = Uri.parse(SERVER).buildUpon().path(path).clearQuery();
        for (String key : new String[]{"chat", "id"}) {
            String value = source.getQueryParameter(key);
            if (value != null) safe.appendQueryParameter(key, value);
        }
        String token = Uri.parse(chatUrl).getQueryParameter("t");
        if (token == null) return;
        String safeUrl = safe.build().toString();
        String type = mimeType == null || mimeType.isEmpty() ? "application/octet-stream" : mimeType.split(";")[0];
        String name = URLUtil.guessFileName(safeUrl, contentDisposition, type);
        Intent save = new Intent(Intent.ACTION_CREATE_DOCUMENT)
                .addCategory(Intent.CATEGORY_OPENABLE).setType(type)
                .putExtra(Intent.EXTRA_TITLE, name);
        pendingDownload = new PendingDownload(safeUrl, token);
        try {
            startActivityForResult(save, REQ_SAVE_DOCUMENT);
        } catch (ActivityNotFoundException e) {
            pendingDownload = null;
            Toast.makeText(this, "No document picker available", Toast.LENGTH_SHORT).show();
        }
    }

    private void saveDownload(PendingDownload request, Uri destination) {
        io.execute(() -> {
            HttpURLConnection c = null;
            boolean ok = false;
            try {
                if (!ServerIdentity.verify(SERVER, request.token)) throw new IOException("Untrusted local server");
                c = (HttpURLConnection) new URL(request.url).openConnection();
                c.setInstanceFollowRedirects(false);
                c.setConnectTimeout(3000);
                c.setReadTimeout(60000);
                c.setRequestProperty("X-Token", request.token);
                if (c.getResponseCode() != 200) throw new IOException("Download failed");
                try (InputStream in = c.getInputStream();
                     OutputStream out = getContentResolver().openOutputStream(destination, "wt")) {
                    if (out == null) throw new IOException("Destination unavailable");
                    byte[] buffer = new byte[65536];
                    int n;
                    while ((n = in.read(buffer)) != -1) out.write(buffer, 0, n);
                    out.flush();
                }
                ok = true;
            } catch (Exception ignored) {
                // Do not display a URL or token in diagnostics.
            } finally {
                if (c != null) c.disconnect();
            }
            final boolean saved = ok;
            ui.post(() -> Toast.makeText(this, saved ? "File saved" : "Download failed; destination may be incomplete", Toast.LENGTH_SHORT).show());
        });
    }

    private void openExternally(Uri uri) {
        String scheme = uri.getScheme();
        if (!"http".equals(scheme) && !"https".equals(scheme)) return;
        String host = uri.getHost();
        if ("127.0.0.1".equals(host) || "localhost".equalsIgnoreCase(host) || "::1".equals(host)) return;
        String token = chatUrl == null ? null : Uri.parse(chatUrl).getQueryParameter("t");
        if (token != null && !token.isEmpty() && uri.toString().contains(token)) return;
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, uri));
        } catch (ActivityNotFoundException ignored) {
            // nothing can open it
        }
    }

    // ---- "Replies ready" notification -------------------------------------------------------

    /** Called from the chat page. */
    private class Bridge {
        @JavascriptInterface
        public void turnStarted() {
            ui.post(MainActivity.this::onTurnStarted);
        }
    }

    /** The AIs started replying: keep an eye on the turn so we can say when it's done. */
    private void onTurnStarted() {
        if (chatUrl == null || isFinishing()) return;
        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
                && !prefs.getBoolean("asked_notify", false)) {
            prefs.edit().putBoolean("asked_notify", true).apply();     // ask once, never nag
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, REQ_NOTIFY);
        }
        try {
            startForegroundService(new Intent(this, WaitService.class).putExtra(WaitService.EXTRA_URL, chatUrl));
        } catch (RuntimeException ignored) {
            // no notification this time; the chat itself is unaffected
        }
    }

    // ---- sharing files and text into the app ------------------------------------------------

    private void handleShare(Intent intent) {
        if (intent == null) return;
        String action = intent.getAction();
        if (!Intent.ACTION_SEND.equals(action) && !Intent.ACTION_SEND_MULTIPLE.equals(action)) return;
        pendingShare = intent;
        setIntent(new Intent(this, MainActivity.class));   // don't handle it twice if the activity is recreated
        if (pageLoaded) deliverShare();
    }

    /** Upload the shared files to the chat server and drop them (and any text) into the message box. */
    private void deliverShare() {
        final Intent intent = pendingShare;
        pendingShare = null;
        if (intent == null || chatUrl == null) return;
        final String token = Uri.parse(chatUrl).getQueryParameter("t");
        final List<Uri> uris = sharedUris(intent);
        final String text = sharedText(intent);
        if (uris.isEmpty() && text.isEmpty()) return;
        Toast.makeText(this, uris.isEmpty() ? getString(R.string.share_text)
                : getString(R.string.share_files, uris.size()), Toast.LENGTH_SHORT).show();
        io.execute(() -> {
            JSONArray files = new JSONArray();
            JSONArray errors = new JSONArray();
            for (Uri u : uris) {
                String name = displayName(u);
                try {
                    files.put(upload(u, name, token));
                } catch (Exception e) {
                    errors.put(name + ": " + e.getMessage());
                }
            }
            JSONObject payload = new JSONObject();
            try {
                payload.put("text", text);
                payload.put("files", files);
                payload.put("errors", errors);
            } catch (JSONException ignored) {
                // only plain strings and arrays go in
            }
            ui.post(() -> web.evaluateJavascript("window.aigcShared && window.aigcShared(" + payload + ")", null));
        });
    }

    @SuppressWarnings("deprecation")
    private static List<Uri> sharedUris(Intent intent) {
        List<Uri> out = new ArrayList<>();
        if (Intent.ACTION_SEND_MULTIPLE.equals(intent.getAction())) {
            ArrayList<Uri> list = intent.getParcelableArrayListExtra(Intent.EXTRA_STREAM);
            if (list != null) for (Uri u : list) if (u != null) out.add(u);
        } else {
            Uri u = intent.getParcelableExtra(Intent.EXTRA_STREAM);
            if (u != null) out.add(u);
        }
        ClipData clip = intent.getClipData();
        if (out.isEmpty() && clip != null) {
            for (int i = 0; i < clip.getItemCount(); i++) {
                Uri u = clip.getItemAt(i).getUri();
                if (u != null) out.add(u);
            }
        }
        return out.size() > MAX_SHARED_FILES ? new ArrayList<>(out.subList(0, MAX_SHARED_FILES)) : out;
    }

    private static String sharedText(Intent intent) {
        CharSequence t = intent.getCharSequenceExtra(Intent.EXTRA_TEXT);
        String text = t == null ? "" : t.toString().trim();
        String subject = intent.getStringExtra(Intent.EXTRA_SUBJECT);
        if (subject != null && !subject.trim().isEmpty() && !text.contains(subject.trim())) {
            text = subject.trim() + (text.isEmpty() ? "" : "\n" + text);
        }
        return text;
    }

    private String displayName(Uri uri) {
        String name = null;
        try (Cursor c = getContentResolver().query(uri, new String[]{OpenableColumns.DISPLAY_NAME}, null, null, null)) {
            if (c != null && c.moveToFirst()) name = c.getString(0);
        } catch (RuntimeException ignored) {
            // fall back to the last path segment
        }
        if (name == null || name.trim().isEmpty()) name = uri.getLastPathSegment();
        return name == null || name.trim().isEmpty() ? "shared-file" : name;
    }

    /** POST one shared file to /api/upload (same as the page's own upload). Returns the server's JSON. */
    private JSONObject upload(Uri uri, String name, String token) throws IOException, JSONException {
        byte[] data;
        try (InputStream in = getContentResolver().openInputStream(uri)) {
            if (in == null) throw new IOException(getString(R.string.share_unreadable));
            ByteArrayOutputStream buf = new ByteArrayOutputStream();
            byte[] chunk = new byte[64 * 1024];
            int n;
            while ((n = in.read(chunk)) != -1) {
                buf.write(chunk, 0, n);
                if (buf.size() > MAX_UPLOAD) throw new IOException(getString(R.string.share_too_big));
            }
            data = buf.toByteArray();
        }
        if (data.length == 0) throw new IOException(getString(R.string.share_empty));
        if (!ServerIdentity.verify(SERVER, token)) throw new IOException("Local server identity could not be verified.");
        HttpURLConnection c = (HttpURLConnection) new URL(SERVER + "api/upload").openConnection();
        try {
            c.setRequestMethod("POST");
            c.setInstanceFollowRedirects(false);
            c.setDoOutput(true);
            c.setConnectTimeout(3000);
            c.setReadTimeout(60000);
            c.setRequestProperty("X-Token", token == null ? "" : token);
            c.setRequestProperty("X-Filename", Uri.encode(name));
            c.setRequestProperty("Content-Type", "application/octet-stream");
            c.setFixedLengthStreamingMode(data.length);
            try (OutputStream out = c.getOutputStream()) {
                out.write(data);
            }
            int code = c.getResponseCode();
            String body = readAll(code < 400 ? c.getInputStream() : c.getErrorStream());
            if (code != 200) throw new IOException("HTTP " + code + " " + body);
            return new JSONObject(body);
        } finally {
            c.disconnect();
        }
    }

    static String readAll(InputStream in) throws IOException {
        if (in == null) return "";
        try (InputStream s = in) {
            ByteArrayOutputStream b = new ByteArrayOutputStream();
            byte[] chunk = new byte[8192];
            int n;
            while ((n = s.read(chunk)) != -1) b.write(chunk, 0, n);
            return b.toString("UTF-8");
        }
    }

    // ---- file picker ------------------------------------------------------------------------

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        if (requestCode == REQ_SAVE_DOCUMENT) {
            PendingDownload request = pendingDownload;
            pendingDownload = null;
            if (request != null && resultCode == RESULT_OK && data != null && data.getData() != null) {
                saveDownload(request, data.getData());
            }
            return;
        }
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
                if (pendingShare != null) deliverShare();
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
