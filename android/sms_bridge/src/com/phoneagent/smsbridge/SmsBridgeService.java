package com.phoneagent.smsbridge;

import android.app.Service;
import android.content.Intent;
import android.database.Cursor;
import android.net.Uri;
import android.os.IBinder;
import android.telephony.SmsManager;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.Set;
import java.util.concurrent.ConcurrentLinkedQueue;

public class SmsBridgeService extends Service {
    public static final int PORT = 18765;

    private static final ConcurrentLinkedQueue<JSONObject> INCOMING_QUEUE = new ConcurrentLinkedQueue<>();
    private volatile boolean running = false;
    private ServerSocket serverSocket;
    private Thread acceptThread;

    public static void enqueueIncoming(String sender, String body, long timestampMs) {
        try {
            JSONObject obj = new JSONObject();
            obj.put("id", "rx-" + timestampMs + "-" + Math.abs((sender + body).hashCode()));
            obj.put("sender", sender);
            obj.put("body", body);
            obj.put("timestamp", timestampMs);
            INCOMING_QUEUE.add(obj);
            while (INCOMING_QUEUE.size() > 100) {
                INCOMING_QUEUE.poll();
            }
        } catch (Exception ignored) {
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (!running) {
            running = true;
            acceptThread = new Thread(this::serveLoop, "sms-bridge-http");
            acceptThread.start();
        }
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        running = false;
        if (serverSocket != null) {
            try {
                serverSocket.close();
            } catch (IOException ignored) {
            }
        }
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    private void serveLoop() {
        try {
            serverSocket = new ServerSocket(PORT, 16, InetAddress.getByName("127.0.0.1"));
            while (running) {
                Socket client = serverSocket.accept();
                new Thread(() -> handleClient(client), "sms-bridge-req").start();
            }
        } catch (IOException ignored) {
        }
    }

    private void handleClient(Socket socket) {
        try (Socket s = socket) {
            s.setSoTimeout(5000);
            BufferedInputStream in = new BufferedInputStream(s.getInputStream());
            OutputStream out = s.getOutputStream();

            String requestLine = readLine(in);
            if (requestLine == null || requestLine.isEmpty()) {
                return;
            }
            String[] parts = requestLine.split(" ");
            String method = parts.length > 0 ? parts[0] : "GET";
            String path = parts.length > 1 ? parts[1] : "/";

            int contentLength = 0;
            String header;
            while ((header = readLine(in)) != null && !header.isEmpty()) {
                int idx = header.indexOf(':');
                if (idx > 0) {
                    String k = header.substring(0, idx).trim().toLowerCase();
                    String v = header.substring(idx + 1).trim();
                    if ("content-length".equals(k)) {
                        try {
                            contentLength = Integer.parseInt(v);
                        } catch (NumberFormatException ignored) {
                        }
                    }
                }
            }

            byte[] reqBody = new byte[0];
            if (contentLength > 0 && contentLength < 65536) {
                reqBody = readExact(in, contentLength);
            }

            if ("GET".equals(method) && path.startsWith("/health")) {
                writeJson(out, 200, "{\"ok\":true}");
                return;
            }

            if ("GET".equals(method) && path.startsWith("/poll")) {
                long since = parseSince(path);
                JSONObject resp = new JSONObject();
                resp.put("ok", true);
                resp.put("messages", collectMessages(since));
                writeJson(out, 200, resp.toString());
                return;
            }

            if ("POST".equals(method) && path.startsWith("/send")) {
                JSONObject req = new JSONObject(new String(reqBody, StandardCharsets.UTF_8));
                String to = req.optString("to", "").trim();
                String body = req.optString("body", "").trim();
                if (to.isEmpty() || body.isEmpty()) {
                    writeJson(out, 400, "{\"ok\":false,\"error\":\"missing to or body\"}");
                    return;
                }
                SmsManager mgr = SmsManager.getDefault();
                ArrayList<String> smsParts = mgr.divideMessage(body);
                if (smsParts.size() <= 1) {
                    mgr.sendTextMessage(to, null, body, null, null);
                } else {
                    mgr.sendMultipartTextMessage(to, null, smsParts, null, null);
                }
                JSONObject resp = new JSONObject();
                resp.put("ok", true);
                resp.put("parts", smsParts.size());
                writeJson(out, 200, resp.toString());
                return;
            }

            writeJson(out, 404, "{\"ok\":false,\"error\":\"not found\"}");
        } catch (Exception e) {
            try {
                JSONObject err = new JSONObject();
                err.put("ok", false);
                err.put("error", String.valueOf(e.getMessage()));
                writeJson(socket.getOutputStream(), 500, err.toString());
            } catch (Exception ignored) {
            }
        }
    }

    private long parseSince(String path) {
        int q = path.indexOf("since=");
        if (q < 0) {
            return 0L;
        }
        String tail = path.substring(q + 6);
        int amp = tail.indexOf('&');
        if (amp >= 0) {
            tail = tail.substring(0, amp);
        }
        try {
            return Long.parseLong(tail.trim());
        } catch (NumberFormatException e) {
            return 0L;
        }
    }

    private JSONArray collectMessages(long sinceMs) {
        JSONArray arr = new JSONArray();
        Set<String> seen = new HashSet<>();

        JSONObject item;
        while ((item = INCOMING_QUEUE.poll()) != null) {
            long ts = item.optLong("timestamp", 0L);
            if (ts >= sinceMs) {
                String sig = item.optString("sender") + "|" + item.optString("body");
                if (seen.add(sig)) {
                    arr.put(item);
                }
            }
        }

        if (sinceMs > 0) {
            Cursor cursor = null;
            try {
                cursor = getContentResolver().query(
                        Uri.parse("content://sms/inbox"),
                        new String[]{"_id", "address", "body", "date"},
                        "date > ?",
                        new String[]{String.valueOf(sinceMs)},
                        "date ASC"
                );
                if (cursor != null) {
                    while (cursor.moveToNext()) {
                        String id = "db-" + cursor.getString(0);
                        String sender = cursor.getString(1);
                        String body = cursor.getString(2);
                        long date = cursor.getLong(3);
                        if (sender == null) sender = "";
                        if (body == null) body = "";
                        String sig = sender + "|" + body;
                        if (seen.add(sig)) {
                            JSONObject obj = new JSONObject();
                            obj.put("id", id);
                            obj.put("sender", sender);
                            obj.put("body", body);
                            obj.put("timestamp", date);
                            arr.put(obj);
                        }
                    }
                }
            } catch (Exception ignored) {
            } finally {
                if (cursor != null) {
                    cursor.close();
                }
            }
        }
        return arr;
    }

    private static String readLine(InputStream in) throws IOException {
        ByteArrayOutputStream buf = new ByteArrayOutputStream();
        int b;
        while ((b = in.read()) != -1) {
            if (b == '\n') {
                break;
            }
            if (b != '\r') {
                buf.write(b);
            }
        }
        if (b == -1 && buf.size() == 0) {
            return null;
        }
        return buf.toString(StandardCharsets.UTF_8.name());
    }

    private static byte[] readExact(InputStream in, int length) throws IOException {
        byte[] buf = new byte[length];
        int off = 0;
        while (off < length) {
            int n = in.read(buf, off, length - off);
            if (n <= 0) {
                break;
            }
            off += n;
        }
        return buf;
    }

    private static void writeJson(OutputStream out, int status, String json) throws IOException {
        byte[] body = json.getBytes(StandardCharsets.UTF_8);
        String reason = status == 200 ? "OK" : (status == 400 ? "Bad Request" : (status == 404 ? "Not Found" : "Error"));
        String headers = "HTTP/1.1 " + status + " " + reason + "\r\n"
                + "Content-Type: application/json; charset=utf-8\r\n"
                + "Content-Length: " + body.length + "\r\n"
                + "Connection: close\r\n\r\n";
        out.write(headers.getBytes(StandardCharsets.US_ASCII));
        out.write(body);
        out.flush();
    }
}
