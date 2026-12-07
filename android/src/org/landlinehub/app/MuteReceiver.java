package org.landlinehub.app;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/** The "Silence" notification action.  Not exported: only this app's own
 *  notification can silence the ringer. */
public class MuteReceiver extends BroadcastReceiver {
    static final String ACTION_MUTE = "org.landlinehub.app.MUTE";

    @Override public void onReceive(Context c, Intent i) {
        if (ACTION_MUTE.equals(i.getAction())) Ringer.mute(c);
    }
}
