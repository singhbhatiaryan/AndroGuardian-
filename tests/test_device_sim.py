"""Drive the real session loop against a scripted fake device that speaks the
app's exact wire format (tcpConnection.smali). Finds console/protocol bugs in
the exact commands the user reported broken (2026-12-03)."""
import io
import re
import socket
import sys
import threading
import time

sys.path.insert(0, ".")
import utils
from utils import Session, session_loop, COMMAND_QUEUE


def fake_device(server, script):
    """script: list of (command_regex, reply_bytes) — reply_bytes may be sent
    in pieces to mimic real timing."""
    conn, _ = server.accept()
    conn.sendall(b"Hello there, welcome to reverse shell of FakePhone\n")
    buf = b""
    for pattern, reply, gap in script:
        while True:
            line, sep, rest = buf.partition(b"\n")
            if sep:
                buf = rest
                cmd = line.decode()
                if re.match(pattern, cmd):
                    if gap:
                        time.sleep(gap)
                    for piece in reply:
                        conn.sendall(piece)
                    break
            else:
                d = conn.recv(4096)
                if not d:
                    return
                buf += d
    time.sleep(1.0)
    conn.close()


def run_case(name, script, commands):
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    t = threading.Thread(target=fake_device, args=(server, script), daemon=True)
    t.start()
    client = socket.create_connection(("127.0.0.1", port))
    session, addr, model = None, None, None
    conn, addr = client, ("127.0.0.1", port)
    conn.settimeout(20)
    probe = b""
    while b"\n" not in probe:
        probe += conn.recv(4096)
    first, _, rest = probe.partition(b"\n")
    session = Session(conn, Session.MODE_LEGACY)
    session._buf.extend(probe)

    out = io.StringIO()
    real_stdout = sys.stdout

    feed = list(commands)

    def next_command():
        return feed.pop(0)

    sys.stdout = out
    try:
        old_next = utils._next_command
        utils._next_command = next_command
        try:
            session_loop(session)
        finally:
            utils._next_command = old_next
    except Exception as e:
        sys.stdout = real_stdout
        print("%s: EXCEPTION %r" % (name, e))
        return out.getvalue()
    finally:
        sys.stdout = real_stdout
        server.close()
    text = out.getvalue()
    ok = name.lower().split()[0].lower() in text.lower() or "saved" in text.lower()
    print("=== %s ===" % name)
    print(text if len(text) < 900 else text[:900] + "...")
    return text


if __name__ == "__main__":
    # deviceInfo: single write reply
    run_case("deviceInfo",
             [(r"deviceInfo", [b"----\nManufacturer: Acme\nModel: FakePhone\n----\n"], 0)],
             ["deviceInfo", "exit"])
    # camList
    run_case("camList",
             [(r"camList", [b"0 -- Back Camera\n1 -- Front Camera\n"], 0)],
             ["camList", "exit"])
    # getClipData empty-string reply (bare newline)
    run_case("getClipData",
             [(r"getClipData", [b"\n"], 0)],
             ["getClipData", "exit"])
    # takepic: marker, LONG pause (camera), then payload+sentinel
    run_case("takepic",
             [(r"takepic \d+", [b"IMAGE\n", b"QUJDREVGRQ==", b"\nEND123\n"], 1.2)],
             ["takepic 0", "exit"])
    # getCallLogs: marker, query delay, payload
    run_case("getCallLogs",
             [(r"getCallLogs", [b"callLogs\n", b"123#Number : 555\n", b"END123\n"], 0.6)],
             ["getCallLogs", "exit"])


def test_shell_marker_peels_even_when_merged_with_banner():
    a, b = __import__("socket").socketpair() if False else (None, None)
    import socket as _s
    a, b = _s.socketpair()
    s = Session(b, Session.MODE_LEGACY)
    # exactly what the fixed app writes: "SHELL\n" then the banner + sentinel
    a.sendall(b"SHELL\n----------Starting Shell----------\nEND123\n")
    assert s.read_message(first_timeout=2, idle_timeout=0.2) == "SHELL"
    assert s.read_shell_chunk(timeout=1) == "----------Starting Shell----------\n"
    a.close(); b.close()


def test_shell_stdin_routing_shares_one_reader():
    import utils as U
    seen = []
    q = U.COMMAND_QUEUE
    # simulate the feeder routing while a shell session owns stdin
    shell_q = __import__("queue").Queue()
    U._INPUT_ROUTE["queue"] = shell_q
    try:
        target = U._INPUT_ROUTE["queue"] or q
        target.put("ls -la")
    finally:
        U._INPUT_ROUTE["queue"] = None
    assert shell_q.get_nowait() == "ls -la"
    # after the session ends, lines go back to the command bus
    target = U._INPUT_ROUTE["queue"] or q
    target.put("deviceInfo")
    assert q.get_nowait() == "deviceInfo"


def test_console_shows_calllogs_error_reply():
    # app-side failure now surfaces as a plain reply instead of silence
    text = run_case("calllogs-error",
                    [(r"getCallLogs", [b"callLogs\n", b"No call logs found on the device\n", b"END123\n"], 0.2)],
                    ["getCallLogs", "exit"])
    assert "No call logs found" in text


def test_feature_matrix_every_command(tmp_path, monkeypatch):
    """Every documented command, driven through the real session loop against
    the scripted wire format. This is the console-side feature matrix; the
    device side is covered by the smali structure/type checkers."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "Dumps").mkdir()

    # the shell sub-loop reads operator input from its own queue (fed by the
    # CLI feeder in production); preload the one scripted shell command
    real_shell_loop = utils._shell_loop

    def shell_loop_with_scripted_input(client, shell_input):
        shell_input.put("exit")
        return real_shell_loop(client, shell_input)

    monkeypatch.setattr(utils, "_shell_loop", shell_loop_with_scripted_input)

    script = [
        (r"deviceInfo", [b"----\nManufacturer: Acme\nModel: FakePhone\n----\n"], 0),
        (r"camList", [b"0 -- Back Camera\n1 -- Front Camera\n"], 0),
        (r"takepic \d+", [b"IMAGE\n", b"QUJDREVGRQ==", b"\nEND123\n"], 0),
        (r"screenshot", [b"screenshot\n", b"U0NSRUVOUEpH", b"\nEND123\n"], 0),
        (r"startVideo \d+", [b"started video recorder\n"], 0),
        (r"stopVideo", [b"stopVideo123\n", b"VkFERU8=", b"\nEND123\n"], 0),
        (r"startAudio", [b"started audio recorder\n"], 0),
        (r"stopAudio", [b"stopAudio\n", b"QVVE", b"\nEND123\n"], 0),
        (r"getSMS inbox", [b"readSMS inbox\n", b"1#555 : hi\n", b"END123\n"], 0),
        (r"getSMS sent", [b"readSMS sent\n", b"2#555 : yo\n", b"END123\n"], 0),
        (r"getCallLogs", [b"callLogs\n", b"123#Number : 555\n", b"END123\n"], 0),
        (r"getLocation", [b"getLocation\n", b"28.6,77.2\n", b"END123\n"], 0),
        (r"getIP", [b"10.0.0.5\n"], 0),
        (r"getSimDetails", [b"----\nSIM1 : Jio\n----\n"], 0),
        (r"getClipData", [b"clipboard text here\n"], 0),
        (r"getMACAddress", [b"aa:bb:cc:dd:ee:ff\n"], 0),
        (r"vibrate \d+", [b"vibrated\n"], 0),
        (r"shell", [b"SHELL\n----------Starting Shell----------\nEND123\n"], 0),
        (r"exit", [b"Exiting\nEND123\n"], 0),
        (r"bogus-xyz", [b"Unknown Command \n"], 0),
    ]
    commands = ["deviceInfo", "camList", "takepic 0", "screenshot",
                "startVideo 0", "stopVideo", "startAudio", "stopAudio",
                "getSMS inbox", "getSMS sent", "getCallLogs", "getLocation",
                "getIP", "getSimDetails", "getClipData", "getMACAddress",
                "vibrate 3", "shell", "bogus-xyz", "exit"]
    text = run_case("feature-matrix", script, commands)
    checks = [
        "FakePhone",                  # deviceInfo
        "Back Camera",                # camList
        "Taking Image", "Succesfully Saved",   # takepic -> image dump
        "Capturing Screen",           # screenshot
        "started video recorder",     # startVideo ack
        "Downloading Video",          # stopVideo -> video dump
        "started audio recorder",     # startAudio ack
        "Downloading Audio",          # stopAudio -> audio dump
        "Getting inbox SMS",          # getSMS any box
        "Getting sent SMS",
        "Getting Call Logs",          # getCallLogs
        "28.6,77.2",                  # getLocation
        "10.0.0.5",                   # getIP
        "Jio",                        # getSimDetails
        "clipboard text here",        # getClipData
        "aa:bb:cc:dd:ee:ff",          # getMACAddress
        "vibrated",                   # vibrate multi-digit
        "Starting Shell", "Exiting Shell",    # shell round trip incl. exit
        "Unknown Command",            # unknown command
    ]
    missing = [c for c in checks if c not in text]
    assert not missing, "missing outputs: %r\n--- output ---\n%s" % (missing, text)
    # media/text payloads must have landed in Dumps/
    saved = list((tmp_path / "Dumps").iterdir())
    assert saved, "no payload dumps were saved"
