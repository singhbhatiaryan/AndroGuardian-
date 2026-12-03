package com.example.reverseshell2;

import java.io.BufferedOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.Socket;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Wire protocol v2.
 *
 * After one plain banner line ("ANDRORAT2 &lt;model&gt;") every message in
 * both directions is a length-prefixed frame:
 *
 *   &lt;decimal byte length&gt;\n&lt;utf-8 payload of exactly that length&gt;
 *
 * No in-band sentinels, so payloads can contain anything; frame boundaries
 * are exact. All writes go through one lock (and, for sendAsync, one FIFO
 * worker) so concurrent payload threads can never interleave bytes.
 */
public final class proto {

    public static final String BANNER = "ANDRORAT2";
    private static final int MAX_FRAME = 32 * 1024 * 1024;

    private static final Object writeLock = new Object();
    private static final ExecutorService sender = Executors.newSingleThreadExecutor();

    private static InputStream in;
    private static OutputStream out;
    private static boolean ready;

    private proto() {
    }

    public static void open(Socket socket, String model) throws IOException {
        synchronized (writeLock) {
            in = socket.getInputStream();
            out = new BufferedOutputStream(socket.getOutputStream());
            ready = true;
            out.write((BANNER + " " + model + "\n").getBytes("UTF-8"));
            out.flush();
        }
    }

    public static void close() {
        synchronized (writeLock) {
            ready = false;
            in = null;
            out = null;
        }
    }

    public static boolean isReady() {
        return ready;
    }

    /** Send one framed message. Blocks on the socket; use from worker threads. */
    public static void send(String message) throws IOException {
        byte[] data = message.getBytes("UTF-8");
        synchronized (writeLock) {
            if (!ready || out == null) {
                throw new IOException("socket not open");
            }
            out.write((Integer.toString(data.length) + "\n").getBytes("UTF-8"));
            out.write(data);
            out.flush();
        }
    }

    /**
     * Fire-and-forget send on a single FIFO worker: safe from the main
     * thread, and message order is preserved across all callers.
     */
    public static void sendAsync(final String message) {
        sender.execute(new Runnable() {
            @Override
            public void run() {
                try {
                    send(message);
                } catch (IOException e) {
                    e.printStackTrace();
                }
            }
        });
    }

    /**
     * Read the next frame. Returns null on end of stream. Only ever called
     * from the single connection thread.
     */
    public static String recv() throws IOException {
        InputStream stream = in;
        if (stream == null) {
            throw new IOException("socket not open");
        }
        String header = readLine(stream);
        if (header == null) {
            return null;
        }
        int length;
        try {
            length = Integer.parseInt(header.trim());
        } catch (NumberFormatException e) {
            throw new IOException("corrupt frame header: " + header);
        }
        if (length < 0 || length > MAX_FRAME) {
            throw new IOException("frame length out of range: " + length);
        }
        byte[] buffer = new byte[length];
        int got = 0;
        while (got < length) {
            int n = stream.read(buffer, got, length - got);
            if (n < 0) {
                return null;
            }
            got += n;
        }
        return new String(buffer, "UTF-8");
    }

    private static String readLine(InputStream stream) throws IOException {
        StringBuilder sb = new StringBuilder();
        int c;
        while ((c = stream.read()) != -1) {
            if (c == '\n') {
                return sb.toString();
            }
            sb.append((char) c);
        }
        return sb.length() == 0 ? null : sb.toString();
    }
}
