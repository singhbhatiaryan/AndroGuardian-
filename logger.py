#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Structured event log + runtime state for the AndroRAT server.

Every interesting thing the server does -- connections, commands, device
replies, handler failures, build steps -- lands here. The log is:

  * a thread-safe in-memory ring buffer (for the web console),
  * a session log file under logs/ (for after-the-fact triage),
  * a fan-out bus (for live SSE streams in the dashboard).
"""

import datetime
import os
import queue
import threading
import time
import traceback
from collections import deque

LEVELS = ("debug", "info", "warn", "error")


class EventLog:
    def __init__(self, maxlen=2000, logdir="logs"):
        self._events = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._subs = []
        self._seq = 0
        self._counts = {level: 0 for level in LEVELS}
        os.makedirs(logdir, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.logfile = os.path.join(logdir, "session-%s.log" % stamp)
        self._file = open(self.logfile, "a", encoding="utf-8")

    # -- write ---------------------------------------------------------------

    def log(self, level, source, message, detail=None):
        if level not in LEVELS:
            level = "info"
        event = {
            "id": 0,
            "ts": time.time(),
            "level": level,
            "source": source,
            "message": str(message),
        }
        if detail:
            event["detail"] = str(detail)[:4000]
        with self._lock:
            self._seq += 1
            event["id"] = self._seq
            self._events.append(event)
            self._counts[level] += 1
            line = "%s [%s] %s: %s" % (
                datetime.datetime.fromtimestamp(event["ts"]).isoformat(timespec="seconds"),
                level.upper(), source, event["message"])
            if detail:
                line += " | " + str(detail)[:2000]
            self._file.write(line + "\n")
            self._file.flush()
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(event)
            except queue.Full:
                pass
        return event

    def debug(self, source, message, detail=None):
        return self.log("debug", source, message, detail)

    def info(self, source, message, detail=None):
        return self.log("info", source, message, detail)

    def warn(self, source, message, detail=None):
        return self.log("warn", source, message, detail)

    def error(self, source, message, detail=None):
        return self.log("error", source, message, detail)

    def exception(self, source, exc):
        return self.log("error", source, "%s: %s" % (type(exc).__name__, exc),
                        detail=traceback.format_exc())

    # -- read ----------------------------------------------------------------

    def events(self, level=None, q=None, limit=200):
        with self._lock:
            items = list(self._events)
        if level:
            items = [e for e in items if e["level"] == level]
        if q:
            needle = q.lower()
            items = [e for e in items
                     if needle in e["message"].lower() or needle in e["source"].lower()]
        return items[-limit:]

    def errors(self):
        """Grouped error tracker: text -> {count, first, last, level, source}."""
        grouped = {}
        with self._lock:
            items = [e for e in self._events if e["level"] in ("warn", "error")]
        for e in items:
            key = e["message"][:300]
            g = grouped.setdefault(key, {
                "message": key, "level": e["level"], "source": e["source"],
                "count": 0, "first": e["ts"], "last": e["ts"],
            })
            g["count"] += 1
            g["last"] = e["ts"]
            if e["level"] == "error":
                g["level"] = "error"
        return sorted(grouped.values(), key=lambda g: g["last"], reverse=True)

    def counts(self):
        with self._lock:
            return dict(self._counts)

    def clear(self):
        with self._lock:
            self._events.clear()
            for level in self._counts:
                self._counts[level] = 0

    # -- live bus -------------------------------------------------------------

    def subscribe(self):
        q = queue.Queue(maxsize=500)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def close(self):
        with self._lock:
            try:
                self._file.close()
            except OSError:
                pass


class RuntimeState:
    """Mutable server/session state exposed on /api/state."""

    def __init__(self, event_log):
        self._log = event_log
        self._lock = threading.Lock()
        self.data = {
            "listener": None,
            "connected": False,
            "protocol": None,
            "model": None,
            "peer": None,
            "started_at": time.time(),
            "connected_at": None,
            "last_activity": None,
            "tunnel": None,
            "counts": {"commands": 0, "messages": 0, "errors": 0, "dumps": 0},
        }

    def update(self, **kwargs):
        with self._lock:
            self.data.update(kwargs)
            return dict(self.data)

    def bump(self, key, n=1):
        with self._lock:
            self.data["counts"][key] = self.data["counts"].get(key, 0) + n
            return dict(self.data)

    def snapshot(self, dumps_count=0):
        with self._lock:
            snap = dict(self.data)
            snap["counts"] = dict(self.data["counts"])
        snap["counts"]["dumps"] = dumps_count
        snap["counts"]["errors"] = self._log.counts().get("error", 0)
        snap["now"] = time.time()
        return snap
