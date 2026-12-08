package ru.sevsu.moodleoffline;

import android.app.Notification;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.graphics.drawable.Icon;
import android.net.Uri;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.PowerManager;
import android.provider.Settings;
import android.util.Log;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;

import java.io.File;

/**
 * Служба переднего плана: внутри неё работает Python-программа (локальный сервер окна, таймер «жив ли Moodle», автообновление).
 * Пока служба жива, слежение идёт и с закрытым окном. Постоянное уведомление обязательно — так Android разрешает работу в фоне.
 */
public class ServerService extends Service {
    static final String ACTION_STOP = "ru.sevsu.moodleoffline.STOP";
    private static final int NOTE_ID = 1;
    private static final String TAG = "MoodleOffline";
    private static volatile ServerService active;

    private Thread worker;
    private PowerManager.WakeLock downloadWakeLock;
    private String downloadTitle = "";
    private String downloadText = "";
    private int downloadPercent;

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && ACTION_STOP.equals(intent.getAction())) {
            stopPython();
            return START_NOT_STICKY;
        }
        active = this;
        promote();
        boolean selftest = intent != null && intent.getBooleanExtra("selftest", false);
        synchronized (ServerState.class) {
            if (worker == null || !worker.isAlive()) {
                ServerState.url = null;
                ServerState.error = null;
                startWorker(selftest);
            }
        }
        return START_STICKY;
    }

    private Notification notification() {
        Intent open = new Intent(this, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_NEW_TASK);
        PendingIntent openPi = PendingIntent.getActivity(this, 0, open, PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        Intent stop = new Intent(this, ServerService.class).setAction(ACTION_STOP);
        PendingIntent stopPi = PendingIntent.getService(this, 1, stop, PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        Notification.Builder b = Build.VERSION.SDK_INT >= 26 ? new Notification.Builder(this, Bridge.CH_SERVICE) : new Notification.Builder(this);
        boolean downloading = !downloadTitle.isEmpty();
        b.setSmallIcon(R.drawable.ic_notify)
                .setContentTitle(downloading ? downloadTitle : "Moodle Offline работает")
                .setContentText(downloading ? downloadText : "Слежение за Moodle и автообновление по вашему таймеру")
                .setProgress(downloading ? 100 : 0, downloading ? downloadPercent : 0, false)
                .setOngoing(true)
                .setPriority(Notification.PRIORITY_LOW)
                .setOnlyAlertOnce(true)
                .setShowWhen(false)
                .setContentIntent(openPi)
                .setStyle(new Notification.BigTextStyle().bigText(downloading ? downloadText :
                        "Слежение за Moodle и автообновление по вашему таймеру"))
                .addAction(new Notification.Action.Builder(Icon.createWithResource(this, R.drawable.ic_notify), "Остановить", stopPi).build());
        if (downloading && !Bridge.isBatteryExempt()) {
            Intent settings = new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                    Uri.fromParts("package", getPackageName(), null));
            PendingIntent settingsPi = PendingIntent.getActivity(this, 2, settings,
                    PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
            b.addAction(new Notification.Action.Builder(Icon.createWithResource(this, R.drawable.ic_notify),
                    "Работа в фоне", settingsPi).build());
        }
        return b.build();
    }

    private synchronized void promote() {
        Notification n = notification();
        if (Build.VERSION.SDK_INT >= 29) {
            int types = Build.VERSION.SDK_INT >= 34 ? ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE : 0;
            if (!downloadTitle.isEmpty()) types |= ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC;
            startForeground(NOTE_ID, n, types);
        } else {
            startForeground(NOTE_ID, n);
        }
    }

    public static boolean downloadStatus(String title, String text, int percent) {
        ServerService service = active;
        if (service == null) return false;
        try {
            return service.updateDownload(title, text, percent);
        } catch (RuntimeException e) {
            Log.w(TAG, "Не удалось обновить состояние загрузки", e);
            return false;
        }
    }

    private synchronized boolean updateDownload(String title, String text, int percent) {
        if (active != this) return false;
        boolean modeChanged = downloadTitle.isEmpty() != title.isEmpty();
        if (title.isEmpty()) {
            if (downloadWakeLock != null && downloadWakeLock.isHeld()) downloadWakeLock.release();
        } else {
            if (downloadWakeLock == null) {
                PowerManager power = getSystemService(PowerManager.class);
                downloadWakeLock = power.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "MoodleOffline:download");
                downloadWakeLock.setReferenceCounted(false);
            }
            if (!downloadWakeLock.isHeld()) downloadWakeLock.acquire();
        }
        if (!title.equals(downloadTitle) || !text.equals(downloadText) || percent != downloadPercent) {
            downloadTitle = title;
            downloadText = text;
            downloadPercent = percent;
            if (modeChanged) promote();
            else getSystemService(NotificationManager.class).notify(NOTE_ID, notification());
        }
        return true;
    }

    private void startWorker(final boolean selftest) {
        ServerState.running = true;
        final Context ctx = getApplicationContext();
        final ServerService self = this;
        worker = new Thread(new Runnable() {
            @Override
            public void run() {
                try {
                    File ui = Bridge.copyUi(ctx);
                    PyObject main = Python.getInstance().getModule("apk_main");
                    main.callAttr("run", self, ctx.getFilesDir().getAbsolutePath(), ui.getAbsolutePath(), selftest);
                } catch (Throwable t) {
                    Log.e(TAG, "Python остановился с ошибкой", t);
                    ServerState.error = Log.getStackTraceString(t);
                } finally {
                    ServerState.running = false;
                    ServerState.url = null;
                }
                if (ServerState.error == null) {
                    // программу остановили штатно — службе больше нечего делать
                    new Handler(Looper.getMainLooper()).post(new Runnable() {
                        @Override
                        public void run() {
                            stopForeground(true);
                            stopSelf();
                        }
                    });
                }
            }
        }, "moodle-python");
        worker.start();
    }

    /** Вызывается из Python, когда локальный сервер готов. */
    public void onServerReady(String url) {
        ServerState.url = url;
    }

    private void stopPython() {
        new Thread(new Runnable() {
            @Override
            public void run() {
                try {
                    Python.getInstance().getModule("apk_main").callAttr("stop");
                } catch (Throwable t) {
                    Log.e(TAG, "stop", t);
                }
            }
        }, "moodle-stop").start();
    }

    @Override
    public synchronized void onDestroy() {
        if (active == this) active = null;
        if (downloadWakeLock != null && downloadWakeLock.isHeld()) downloadWakeLock.release();
        Bridge.setWakeLock(false);
        super.onDestroy();
    }
}
