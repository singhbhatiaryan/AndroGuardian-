#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Web console for the AndroRAT server.

Stdlib-only HTTP server (no pip dependencies) serving the console UI from
web/ plus a small JSON API + SSE live stream:

  GET  /                      console UI
  GET  /static/...            css/js assets
  GET  /api/state             runtime state snapshot
  GET  /api/logs              filterable events (?level=&q=&limit=)
  GET  /api/logs/export       whole session log as text/plain
  POST /api/logs/clear        clear the in-memory ring buffer
  GET  /api/errors            grouped warn/error tracker
  GET  /api/dumps             dump gallery metadata
  GET  /api/dump/<name>       dump file bytes (safe basenames only)
  GET  /api/stream            SSE event stream
  POST /api/command           queue an interpreter command {"command": "..."}

Bind stays on 127.0.0.1 by default; --web-host/--web-token exist for when
the console must be reachable elsewhere (token = ?token=... or
Authorization: Bearer).
"""

import base64
import hmac
import json
import mimetypes
import os
import queue
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _QuietServer(ThreadingHTTPServer):
    """Thread-per-request server that treats dropped connections as normal
    traffic (browser preconnects, closed tabs, HTTPS probes) instead of
    printing a socketserver traceback into the operator's console."""
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)
from urllib.parse import urlparse, parse_qs, unquote

WEB_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
}

DUMP_TYPES = {
    ".jpg": "image", ".jpeg": "image", ".png": "image", ".gif": "image",
    ".mp4": "video", ".m4a": "audio", ".mp3": "audio", ".3gp": "audio",
    ".txt": "text", ".log": "text",
}


def dump_type(name):
    ext = os.path.splitext(name)[1].lower()
    return DUMP_TYPES.get(ext, "file")


class ConsoleServer:
    def __init__(self, state, event_log, command_queue, dumps_dir="Dumps",
                 host="127.0.0.1", port=8787, token=None):
        self.state = state
        self.log = event_log
        self.command_queue = command_queue
        self.dumps_dir = dumps_dir
        self.host = host
        self.port = port
        self.token = token
        self.httpd = None
        self._thread = None

    def start(self):
        owner = self

        class Handler(_Handler):
            # NB: must reference a *different* name than the attribute --
            # `console = console` inside a class body raises NameError
            console = owner

        self.httpd = _QuietServer((self.host, self.port), Handler)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever,
                                        name="web-console", daemon=True)
        self._thread.start()
        self.log.info("web", "console listening on http://%s:%d" % (self.host, self.port))
        return self

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()

    # -- helpers used by the handler ------------------------------------------

    def dumps(self):
        out = []
        if not os.path.isdir(self.dumps_dir):
            return out
        for name in sorted(os.listdir(self.dumps_dir), reverse=True):
            path = os.path.join(self.dumps_dir, name)
            if not os.path.isfile(path):
                continue
            st = os.stat(path)
            out.append({
                "name": name,
                "type": dump_type(name),
                "size": st.st_size,
                "mtime": st.st_mtime,
                "url": "/api/dump/" + name,
            })
        return out[:200]

    def enqueue_command(self, command):
        command = (command or "").strip()
        if not command:
            return False, "empty command"
        self.command_queue.put(command)
        self.log.info("console", "command queued via web console: %r" % command)
        return True, "queued"

    def check_token(self, handler):
        if not self.token:
            return True
        parsed = handler.parsed
        supplied = parse_qs(parsed.query).get("token", [""])[0]
        auth = handler.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            supplied = auth[7:]
        return hmac.compare_digest(supplied, self.token)


class _Handler(BaseHTTPRequestHandler):
    console = None  # injected per-server
    protocol_version = "HTTP/1.1"

    # -- plumbing --------------------------------------------------------------

    def log_message(self, fmt, *args):
        pass  # noise control: the app log is the source of truth

    @property
    def parsed(self):
        return urlparse(self.path)

    def _json(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _text(self, text, status=200, ctype="text/plain; charset=utf-8"):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, ctype=None):
        ctype = ctype or CONTENT_TYPES.get(os.path.splitext(path)[1].lower()) \
            or mimetypes.guess_type(path)[0] or "application/octet-stream"
        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except OSError:
            self._json({"ok": False, "error": "not found"}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _require_auth(self):
        if self.console.check_token(self):
            return True
        self._json({"ok": False, "error": "unauthorized"}, 401)
        return False

    # -- GET --------------------------------------------------------------------

    def do_GET(self):
        try:
            self._route_get()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # never let the console die on one request
            try:
                self.console.log.exception("web", e)
                self._json({"ok": False, "error": str(e)}, 500)
            except Exception:
                pass

    def _route_get(self):
        path = self.parsed.path
        if path == "/":
            self._file(os.path.join(WEB_ROOT, "index.html"))
            return
        if path.startswith("/static/"):
            rel = unquote(path[len("/static/"):])
            full = os.path.normpath(os.path.join(WEB_ROOT, rel))
            if not full.startswith(WEB_ROOT):
                self._json({"ok": False, "error": "traversal"}, 400)
                return
            self._file(full)
            return
        if not self._require_auth():
            return
        if path == "/api/state":
            self._json({"ok": True, "state": self.console.state.snapshot(
                dumps_count=len(self.console.dumps()))})
        elif path == "/api/logs":
            qs = parse_qs(self.parsed.query)
            level = qs.get("level", [None])[0]
            q = qs.get("q", [None])[0]
            limit = int(qs.get("limit", ["200"])[0])
            self._json({"ok": True, "events": self.console.log.events(level, q, limit)})
        elif path == "/api/logs/export":
            try:
                with open(self.console.log.logfile, "r", encoding="utf-8") as fh:
                    self._text(fh.read())
            except OSError as e:
                self._json({"ok": False, "error": str(e)}, 404)
        elif path == "/api/errors":
            self._json({"ok": True, "errors": self.console.log.errors(),
                        "counts": self.console.log.counts()})
        elif path == "/api/dumps":
            self._json({"ok": True, "dumps": self.console.dumps()})
        elif path.startswith("/api/dump/"):
            name = os.path.basename(unquote(path[len("/api/dump/"):]))
            full = os.path.normpath(os.path.join(self.console.dumps_dir, name))
            if not full.startswith(os.path.abspath(self.console.dumps_dir)) \
                    and not full.startswith(self.console.dumps_dir):
                self._json({"ok": False, "error": "traversal"}, 400)
                return
            if not os.path.isfile(full):
                self._json({"ok": False, "error": "not found"}, 404)
                return
            self._file(full)
        elif path == "/api/stream":
            self._stream()
        else:
            self._json({"ok": False, "error": "not found"}, 404)

    # -- SSE ---------------------------------------------------------------------

    def _stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        q = self.console.log.subscribe()
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            # initial snapshot so a late subscriber is never blank
            hello = {"hello": True, "state": self.console.state.snapshot(
                dumps_count=len(self.console.dumps()))}
            self._sse(hello)
            while True:
                try:
                    event = q.get(timeout=15)
                    self._sse({"event": event})
                except queue.Empty:
                    self._sse({"ping": time.time()})
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.console.log.unsubscribe(q)

    def _sse(self, obj):
        data = json.dumps(obj).encode("utf-8")
        self.wfile.write(b"data: " + data + b"\n\n")
        self.wfile.flush()

    # -- POST ----------------------------------------------------------------------

    def do_POST(self):
        try:
            self._route_post()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                self.console.log.exception("web", e)
                self._json({"ok": False, "error": str(e)}, 500)
            except Exception:
                pass

    def _route_post(self):
        if not self._require_auth():
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            payload = {}
        path = self.parsed.path
        if path == "/api/command":
            ok, msg = self.console.enqueue_command(payload.get("command"))
            self._json({"ok": ok, "message": msg}, 200 if ok else 400)
        elif path == "/api/logs/clear":
            self.console.log.clear()
            self.console.log.info("web", "log buffer cleared from console")
            self._json({"ok": True})
        else:
            self._json({"ok": False, "error": "not found"}, 404)


def start_dashboard(state, event_log, command_queue, dumps_dir="Dumps",
                    host="127.0.0.1", port=8787, token=None):
    return ConsoleServer(state, event_log, command_queue, dumps_dir,
                         host, port, token).start()
