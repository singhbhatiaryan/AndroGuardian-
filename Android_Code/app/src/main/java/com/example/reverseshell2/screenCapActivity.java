package com.example.reverseshell2;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.graphics.Bitmap;
import android.graphics.PixelFormat;
import android.hardware.display.DisplayManager;
import android.hardware.display.VirtualDisplay;
import android.media.Image;
import android.media.ImageReader;
import android.media.projection.MediaProjection;
import android.media.projection.MediaProjectionManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.Base64;
import android.util.DisplayMetrics;
import android.util.Log;
import android.view.WindowManager;

import java.io.ByteArrayOutputStream;
import java.nio.ByteBuffer;

/**
 * One-shot screen capture via MediaProjection.
 *
 * The system consent dialog always shows on stock Android (and a capture
 * indicator runs on Android 10+) -- silent screen capture is not possible
 * for third-party apps, by design. On consent the frame is grabbed through
 * an ImageReader, PNG-encoded, and sent as one protocol payload (empty
 * payload on decline/failure so the server can report cleanly).
 */
public class screenCapActivity extends Activity {

    static String TAG = "screenCapActivity";
    private static final int REQUEST_CAPTURE = 77;
    private static final long CAPTURE_DELAY_MS = 600;

    private MediaProjectionManager projectionManager;
    private MediaProjection projection;
    private VirtualDisplay virtualDisplay;
    private ImageReader imageReader;
    private boolean finished = false;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.LOLLIPOP) {
            sendPayload("");
            finish();
            return;
        }
        try {
            projectionManager = (MediaProjectionManager) getSystemService(Context.MEDIA_PROJECTION_SERVICE);
            startActivityForResult(projectionManager.createScreenCaptureIntent(), REQUEST_CAPTURE);
        } catch (Exception e) {
            Log.d(TAG, "cannot request capture: " + e);
            sendPayload("");
            finish();
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode != REQUEST_CAPTURE) {
            return;
        }
        if (resultCode != RESULT_OK || data == null) {
            // user declined the system prompt
            sendPayload("");
            finish();
            return;
        }
        try {
            capture(resultCode, data);
        } catch (Exception e) {
            Log.d(TAG, "capture failed: " + e);
            sendPayload("");
            cleanup();
            finish();
        }
    }

    @SuppressLint("WrongConstant")
    private void capture(int resultCode, Intent data) {
        projection = projectionManager.getMediaProjection(resultCode, data);

        WindowManager wm = (WindowManager) getSystemService(Context.WINDOW_SERVICE);
        DisplayMetrics metrics = new DisplayMetrics();
        wm.getDefaultDisplay().getRealMetrics(metrics);
        final int width = metrics.widthPixels;
        final int height = metrics.heightPixels;

        imageReader = ImageReader.newInstance(width, height, PixelFormat.RGBA_8888, 2);
        virtualDisplay = projection.createVirtualDisplay(
                "screencap", width, height, metrics.densityDpi,
                DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR,
                imageReader.getSurface(), null, null);

        // let the first frames arrive before grabbing one
        new Handler(Looper.getMainLooper()).postDelayed(new Runnable() {
            @Override
            public void run() {
                try {
                    Image image = imageReader.acquireLatestImage();
                    if (image == null) {
                        sendPayload("");
                        return;
                    }
                    Bitmap bitmap = imageToBitmap(image, width, height);
                    image.close();
                    if (bitmap == null) {
                        sendPayload("");
                        return;
                    }
                    ByteArrayOutputStream bos = new ByteArrayOutputStream();
                    bitmap.compress(Bitmap.CompressFormat.PNG, 100, bos);
                    bitmap.recycle();
                    sendPayload(Base64.encodeToString(bos.toByteArray(), Base64.DEFAULT));
                } catch (Exception e) {
                    Log.d(TAG, "frame grab failed: " + e);
                    sendPayload("");
                } finally {
                    cleanup();
                    finish();
                }
            }
        }, CAPTURE_DELAY_MS);
    }

    private Bitmap imageToBitmap(Image image, int width, int height) {
        Image.Plane[] planes = image.getPlanes();
        ByteBuffer buffer = planes[0].getBuffer();
        int pixelStride = planes[0].getPixelStride();
        int rowStride = planes[0].getRowStride();
        int rowPadding = rowStride - pixelStride * width;
        Bitmap bitmap = Bitmap.createBitmap(width + rowPadding / pixelStride, height,
                Bitmap.Config.ARGB_8888);
        bitmap.copyPixelsFromBuffer(buffer);
        return Bitmap.createBitmap(bitmap, 0, 0, width, height);
    }

    private void sendPayload(String payload) {
        if (finished) {
            return;
        }
        finished = true;
        proto.sendAsync(payload);
    }

    private void cleanup() {
        try {
            if (virtualDisplay != null) {
                virtualDisplay.release();
            }
            if (projection != null) {
                projection.stop();
            }
            if (imageReader != null) {
                imageReader.close();
            }
        } catch (Exception e) {
            Log.d(TAG, "cleanup: " + e);
        }
    }

    @Override
    protected void onDestroy() {
        cleanup();
        super.onDestroy();
    }
}
