package com.omargamal7.aigroupchat;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.Bundle;

/**
 * Receives the output of launch.sh --print from Termux. Termux fills our PendingIntent with a
 * "result" bundle holding stdout, stderr, exitCode, err and errmsg (TermuxConstants).
 */
public class TermuxResultReceiver extends BroadcastReceiver {
    @Override
    public void onReceive(Context context, Intent intent) {
        Bundle result = intent.getBundleExtra("result");
        MainActivity activity = MainActivity.current;
        if (activity != null) activity.onLauncherResult(result);
    }
}
