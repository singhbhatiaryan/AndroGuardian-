import base64
import json
import os
import queue
import socket
import sys
import threading
import time
import urllib.request
import urllib.error

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from logger import EventLog, RuntimeState
from dashboard import start_dashboard, dump_type
import utils


# ---------------------------------------------------------------------------
# EventLog
# ---------------------------------------------------------------------------

def test_event_log_levels_counts_and_file(tmp_path):
    log = EventLog(logdir=str(tmp_path))
    log.info("server", "hello")
    log.warn("device", "careful")
    log.error("build", "boom", detail="traceback here")
    counts = log.counts()
    assert counts == {"debug": 0, "info": 1, "warn": 1, "error": 1}
    assert os.path.exists(log.logfile)
    content = open(log.logfile).read()
    assert "hello" in content and "boom" in content
    assert "traceback here" in content
    log.close()


def test_event_log_filtering_and_grouping(tmp_path):
    log = EventLog(logdir=str(tmp_path))
    log.info("server", "alpha one")
    log.info("device", "beta two")
    log.error("device", "kaboom")
    log.error("device", "kaboom")
    log.warn("web", "careful now")
    assert [e["message"] for e in log.events(q="alpha")] == ["alpha one"]
    assert [e["message"] for e in log.events(level="error")] == ["kaboom", "kaboom"]
    grouped = log.errors()
    texts = [g["message"] for g in grouped]
    assert "kaboom" in texts and "careful now" in texts
    kaboom = next(g for g in grouped if g["message"] == "kaboom")
    assert kaboom["count"] == 2
    assert kaboom["level"] == "error"
    log.clear()
    assert log.events() == []
    log.close()


def test_event_log_subscribe_receives(tmp_path):
    log = EventLog(logdir=str(tmp_path))
    q = log.subscribe()
    log.info("server", "ping")
    event = q.get(timeout=2)
    assert event["message"] == "ping"
    log.unsubscribe(q)
    log.info("server", "after unsubscribe")
    with pytest.raises(queue.Empty):
        q.get_nowait()
    log.close()


def test_event_log_exception_records_traceback(tmp_path):
    log = EventLog(logdir=str(tmp_path))
    try:
        1 / 0
    except ZeroDivisionError as e:
        log.exception("server", e)
    events = log.events(level="error")
    assert len(events) == 1
    assert "ZeroDivisionError" in events[0]["message"]
    assert "Traceback" in events[0].get("detail", "")
    log.close()


# ---------------------------------------------------------------------------
# RuntimeState
# ---------------------------------------------------------------------------

def test_runtime_state(tmp_path):
    log = EventLog(logdir=str(tmp_path))
    state = RuntimeState(log)
    state.update(connected=True, model="Pixel 7")
    state.bump("commands", 2)
    state.bump("messages")
    snap = state.snapshot(dumps_count=3)
    assert snap["connected"] is True
    assert snap["model"] == "Pixel 7"
    assert snap["counts"]["commands"] == 2
    assert snap["counts"]["messages"] == 1
    assert snap["counts"]["dumps"] == 3
    log.close()


# ---------------------------------------------------------------------------
# Web console API
# ---------------------------------------------------------------------------

@pytest.fixture()
def console(tmp_path):
    log = EventLog(logdir=str(tmp_path))
    state = RuntimeState(log)
    state.update(listener="0.0.0.0:8888", connected=False)
    q = queue.Queue()
    dumps = tmp_path / "Dumps"
    dumps.mkdir()
    (dumps / "Image_test.jpg").write_bytes(b"\xff\xd8fakejpg")
    (dumps / "notes.txt").write_text("hello dump")
    server = start_dashboard(state, log, q, dumps_dir=str(dumps),
                             host="127.0.0.1", port=0)
    yield {"server": server, "queue": q, "log": log, "state": state, "dumps": dumps}
    server.stop()
    log.close()


def _get(url):
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.status, resp.read()


def _post(url, payload, headers=None):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json",
                                          **(headers or {})})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, resp.read()


def test_console_serves_ui_and_state(console):
    base = "http://127.0.0.1:%d" % console["server"].port
    status, body = _get(base + "/")
    assert status == 200
    assert b"AndroRAT" in body and b"panel-terminal" in body
    status, body = _get(base + "/static/app.css")
    assert status == 200 and b"--indigo" in body
    status, body = _get(base + "/static/app.js")
    assert status == 200 and b"connectSSE" in body
    status, body = _get(base + "/api/state")
    data = json.loads(body)
    assert data["ok"] and data["state"]["listener"] == "0.0.0.0:8888"
    assert data["state"]["counts"]["dumps"] == 2


def test_console_command_post_reaches_bus(console):
    base = "http://127.0.0.1:%d" % console["server"].port
    status, body = _post(base + "/api/command", {"command": "deviceInfo"})
    assert status == 200 and json.loads(body)["ok"]
    assert console["queue"].get(timeout=2) == "deviceInfo"
    # empty commands are rejected
    req = urllib.request.Request(base + "/api/command",
                                 data=json.dumps({"command": "  "}).encode(),
                                 headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=5)
    assert err.value.code == 400


def test_console_logs_and_errors_api(console):
    base = "http://127.0.0.1:%d" % console["server"].port
    console["log"].info("device", "some device output")
    console["log"].error("session", "handler exploded")
    status, body = _get(base + "/api/logs?level=error")
    events = json.loads(body)["events"]
    assert [e["message"] for e in events] == ["handler exploded"]
    status, body = _get(base + "/api/errors")
    errors = json.loads(body)["errors"]
    assert errors and errors[0]["message"] == "handler exploded"
    _post(base + "/api/logs/clear", {})
    status, body = _get(base + "/api/logs")
    # clearing itself logs an audit line -- what matters is the old events are gone
    msgs = [e["message"] for e in json.loads(body)["events"]]
    assert "handler exploded" not in msgs
    assert "some device output" not in msgs


def test_console_dumps_api_and_traversal_guard(console):
    base = "http://127.0.0.1:%d" % console["server"].port
    status, body = _get(base + "/api/dumps")
    dumps = json.loads(body)["dumps"]
    names = {d["name"] for d in dumps}
    assert names == {"Image_test.jpg", "notes.txt"}
    assert dump_type("a.png") == "image" and dump_type("a.m4a") == "audio"
    status, body = _get(base + "/api/dump/Image_test.jpg")
    assert body.startswith(b"\xff\xd8")
    # traversal / unknown names must not serve anything
    for evil in ("/api/dump/..%2F..%2Flogger.py", "/api/dump/nope.jpg"):
        with pytest.raises(urllib.error.HTTPError) as err:
            _get(base + evil)
        assert err.value.code in (400, 404)


def test_console_token_auth(tmp_path):
    log = EventLog(logdir=str(tmp_path))
    state = RuntimeState(log)
    server = start_dashboard(state, log, queue.Queue(), dumps_dir=str(tmp_path),
                             host="127.0.0.1", port=0, token="sekrit")
    base = "http://127.0.0.1:%d" % server.port
    try:
        with pytest.raises(urllib.error.HTTPError) as err:
            _get(base + "/api/state")
        assert err.value.code == 401
        status, body = _get(base + "/api/state?token=sekrit")
        assert status == 200
        req = urllib.request.Request(base + "/api/command",
                                     data=json.dumps({"command": "x"}).encode(),
                                     headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer sekrit"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
    finally:
        server.stop()
        log.close()


def test_console_sse_stream_starts(console):
    base = "http://127.0.0.1:%d" % console["server"].port
    s = socket.create_connection(("127.0.0.1", console["server"].port), timeout=5)
    s.sendall(("GET /api/stream HTTP/1.1\r\nHost: x\r\n\r\n").encode())
    s.settimeout(5)
    data = b""
    while b"hello" not in data:
        chunk = s.recv(4096)
        assert chunk, "stream closed early"
        data += chunk
    assert b"text/event-stream" in data.split(b"\r\n\r\n")[0]
    assert b'"hello": true' in data
    s.close()


# ---------------------------------------------------------------------------
# screenshot + command bus behavior
# ---------------------------------------------------------------------------

class StubClient:
    mode = "v2"

    def __init__(self, payload):
        self.payload = payload
        self.sent = []

    def read_payload(self, timeout=600):
        return self.payload

    def send_text(self, text):
        self.sent.append(text)

    def send_command(self, text):
        self.sent.append(text)


def test_getScreenshot_saves_and_handles_empty(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "Dumps").mkdir()
    utils.get_log = lambda: EventLog(logdir=str(tmp_path / "logs"))

    payload = "iVBORw0KGgoAAAANSUhEUg=="
    client = StubClient(payload)
    utils.getScreenshot(client)
    shots = [f for f in os.listdir("Dumps") if f.startswith("Screenshot_")]
    assert len(shots) == 1
    with open(os.path.join("Dumps", shots[0]), "rb") as fh:
        assert fh.read() == base64.b64decode(payload)

    # empty payload (declined consent) saves nothing but does not raise
    utils.getScreenshot(StubClient(""))
    shots_after = [f for f in os.listdir("Dumps") if f.startswith("Screenshot_")]
    assert len(shots_after) == 1


def test_command_queue_feeds_next_command(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    utils.get_log = lambda: EventLog(logdir=str(tmp_path / "logs"))
    utils.COMMAND_QUEUE.put("deviceInfo")
    assert utils._next_command().strip() == "deviceInfo"


def test_console_survives_aborted_connections(console):
    base = "http://127.0.0.1:%d" % console["server"].port
    # clients that connect and vanish mid-request (browser preconnects)
    for _ in range(3):
        s = socket.create_connection(("127.0.0.1", console["server"].port), timeout=5)
        s.sendall(b"GET / HTTP/1.1\r\n")
        s.close()
    status, body = _get(base + "/api/state")
    assert status == 200
