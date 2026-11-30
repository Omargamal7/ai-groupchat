package com.omargamal7.aigroupchat;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.net.Uri;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;

import org.json.JSONObject;

import java.net.HttpURLConnection;
import java.net.URL;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Runs while the AIs are replying. It polls the chat server, shows what's happening ("Round 2 of 5"),
 * and when the turn is over and the chat isn't on screen, posts "Replies ready". It's a foreground
 * service so Android keeps it running while you're in another app.
 */
public class WaitService extends Service {

    static final String EXTRA_URL = "url";
    private static final String CH_WAIT = "waiting";
    private static final String CH_DONE = "replies";
    private static final int ID_WAIT = 1;
    private static final int ID_DONE = 2;

    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService io = Executors.newSingleThreadExecutor();
    private String token;
    private boolean running;
    private int failures;
    private String shownJob;

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        channels();
        Notification n = waiting(getString(R.string.waiting));
        if (Build.VERSION.SDK_INT >= 29) startForeground(ID_WAIT, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
        else startForeground(ID_WAIT, n);
        String url = intent == null ? null : intent.getStringExtra(EXTRA_URL);
        if (url != null) token = Uri.parse(url).getQueryParameter("t");
        if (token == null) {
            stopNow();
            return START_NOT_STICKY;
        }
        nm().cancel(ID_DONE);
        failures = 0;
        if (!running) {
            running = true;
            main.postDelayed(this::tick, 1500);
        }
        return START_NOT_STICKY;
    }

    @Override
    public void onDestroy() {
        running = false;
        io.shutdownNow();
        super.onDestroy();
    }

    private void tick() {
        if (!running) return;
        io.execute(() -> {
            JSONObject s = fetchState();
            main.post(() -> onState(s));
        });
    }

    private void onState(JSONObject s) {
        if (!running) return;
        if (s == null) {
            if (++failures >= 5) finish(getString(R.string.server_stopped), null);
            else main.postDelayed(this::tick, 3000);
            return;
        }
        failures = 0;
        if (!s.optBoolean("busy")) {
            finish(getString(R.string.replies_ready), s.optString("title", ""));
            return;
        }
        String job = s.optString("job", "");
        if (!job.equals(shownJob)) {
            shownJob = job;
            nm().notify(ID_WAIT, waiting(job.isEmpty() ? getString(R.string.waiting) : job));
        }
        main.postDelayed(this::tick, 2000);
    }

    private void finish(String title, String text) {
        running = false;
        if (!MainActivity.visible) {
            Notification done = builder(CH_DONE)
                    .setContentTitle(title)
                    .setContentText(text == null || text.isEmpty() ? null : text)
                    .setContentIntent(openApp(0))
                    .setAutoCancel(true)
                    .build();
            nm().notify(ID_DONE, done);
        }
        stopNow();
    }

    private void stopNow() {
        running = false;
        stopForeground(STOP_FOREGROUND_REMOVE);
        stopSelf();
    }

    /** /api/state with a huge `since`, so only the status comes back, not the messages. */
    private JSONObject fetchState() {
        HttpURLConnection c = null;
        try {
            if (!ServerIdentity.verify(MainActivity.SERVER, token)) return null;
            c = (HttpURLConnection) new URL(MainActivity.SERVER + "api/state?since=2147483647").openConnection();
            c.setInstanceFollowRedirects(false);
            c.setConnectTimeout(2000);
            c.setReadTimeout(5000);
            c.setRequestProperty("X-Token", token);
            if (c.getResponseCode() != 200) return null;
            return new JSONObject(MainActivity.readAll(c.getInputStream()));
        } catch (Exception e) {
            return null;
        } finally {
            if (c != null) c.disconnect();
        }
    }

    private NotificationManager nm() {
        return (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
    }

    private void channels() {
        NotificationManager m = nm();
        m.createNotificationChannel(new NotificationChannel(CH_WAIT, getString(R.string.channel_waiting),
                NotificationManager.IMPORTANCE_LOW));
        m.createNotificationChannel(new NotificationChannel(CH_DONE, getString(R.string.channel_replies),
                NotificationManager.IMPORTANCE_DEFAULT));
    }

    private PendingIntent openApp(int requestCode) {
        Intent open = new Intent(this, MainActivity.class)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        return PendingIntent.getActivity(this, requestCode, open,
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
    }

    private Notification.Builder builder(String channel) {
        return new Notification.Builder(this, channel).setSmallIcon(android.R.drawable.stat_notify_chat);
    }

    private Notification waiting(String text) {
        return builder(CH_WAIT)
                .setContentTitle(getString(R.string.app_name))
                .setContentText(text)
                .setOngoing(true)
                .setContentIntent(openApp(1))
                .build();
    }
}
