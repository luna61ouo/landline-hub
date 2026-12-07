package org.landlinehub.app;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/** Start the background connection after boot / app update.  Exported because the
 *  system sends these; it reacts to nothing else, so other apps cannot use it. */
public class BootReceiver extends BroadcastReceiver {
    @Override public void onReceive(Context c, Intent i) {
        String a = i.getAction();
        if (!Intent.ACTION_BOOT_COMPLETED.equals(a) && !Intent.ACTION_MY_PACKAGE_REPLACED.equals(a)) return;
        if (Config.paired(c)) ListenService.start(c);
    }
}
