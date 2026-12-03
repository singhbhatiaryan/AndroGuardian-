package com.example.reverseshell2.Payloads;

import android.app.Activity;
import android.content.Context;
import android.location.Location;
import android.location.LocationListener;
import android.location.LocationManager;
import android.os.Bundle;
import android.util.Log;

import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

import static android.content.Context.LOCATION_SERVICE;

/**
 * Location lookup with per-call state.
 *
 * The old version kept latitude/longitude in fields that were never reset
 * (stale results across calls), discarded every listener update, and read
 * the fields immediately after an async request (empty results). This waits
 * (bounded) for a fresh fix per call and returns local results only.
 */
public class locationManager {

    Context context;
    Activity activity;

    LocationManager mLocationManager;
    boolean isGPSEnabled = false;
    boolean isNetworkEnabled = false;

    public locationManager(Context context, Activity activity) {
        this.context = context;
        this.activity = activity;
    }

    public void location_init() {
        mLocationManager = (LocationManager) context.getSystemService(LOCATION_SERVICE);
        try {
            isGPSEnabled = mLocationManager.isProviderEnabled(LocationManager.GPS_PROVIDER);
            isNetworkEnabled = mLocationManager.isProviderEnabled(LocationManager.NETWORK_PROVIDER);
        } catch (Exception e) {
            isGPSEnabled = false;
            isNetworkEnabled = false;
        }
    }

    /** Bounded wait for a fresh fix on one provider; falls back to last known. */
    private Location waitForFix(String provider, long timeoutMs) {
        Location last = null;
        try {
            last = mLocationManager.getLastKnownLocation(provider);
        } catch (SecurityException e) {
            return null;
        }
        if (last != null && System.currentTimeMillis() - last.getTime() < 120000) {
            return last;  // recent enough
        }
        final Location[] holder = new Location[1];
        final CountDownLatch latch = new CountDownLatch(1);
        final String targetProvider = provider;
        final LocationListener listener = new LocationListener() {
            @Override
            public void onLocationChanged(Location location) {
                holder[0] = location;
                latch.countDown();
            }

            @Override
            public void onStatusChanged(String s, int i, Bundle bundle) {
            }

            @Override
            public void onProviderEnabled(String s) {
            }

            @Override
            public void onProviderDisabled(String s) {
            }
        };
        // requestLocationUpdates needs a looper thread: post it to the UI thread
        activity.runOnUiThread(new Runnable() {
            @Override
            public void run() {
                try {
                    mLocationManager.requestLocationUpdates(targetProvider, 0, 0, listener);
                } catch (Exception e) {
                    Log.d("locationManager", "requestLocationUpdates: " + e);
                    latch.countDown();
                }
            }
        });
        try {
            latch.await(timeoutMs, TimeUnit.MILLISECONDS);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
        activity.runOnUiThread(new Runnable() {
            @Override
            public void run() {
                try {
                    mLocationManager.removeUpdates(listener);
                } catch (Exception ignored) {
                }
            }
        });
        return holder[0] != null ? holder[0] : last;
    }

    public String getLocation() {
        location_init();
        Location fix = null;
        String whichOne = "";
        if (mLocationManager == null) {
            return "Not able to get Network Location and GPS is disbled\n";
        }
        if (isGPSEnabled) {
            whichOne = "GPS Location\n";
            fix = waitForFix(LocationManager.GPS_PROVIDER, 10000);
        }
        if (fix == null && isNetworkEnabled) {
            whichOne = "Network Location\n";
            fix = waitForFix(LocationManager.NETWORK_PROVIDER, 10000);
        }
        if (fix != null) {
            return whichOne + "Latitude is " + fix.getLatitude() + "\n"
                    + "Longitude is " + fix.getLongitude() + "\n";
        }
        return "Not able to get Network Location and GPS is disbled\n";
    }
}
