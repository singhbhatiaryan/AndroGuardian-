#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tunnel providers that give the Android client a public raw-TCP endpoint.

ngrok is gone. The free replacements that actually speak raw TCP to a bare
socket (which is all the APK can do) are:

  bore    -- https://github.com/ekzhang/bore, `bore local <port> --to bore.pub`
  pinggy  -- over stock ssh, `ssh -p 443 -R0:localhost:<port> tcp@free.pinggy.io`

zrok and Cloudflare free tier cannot replace ngrok for THIS project:

  * zrok public shares are HTTP/HTTPS only. Raw TCP (`tcpTunnel`) is a
    private-share mode: the dialing side must run `zrok access private`,
    which a bare Android socket cannot do.
    https://netfoundry.io/docs/zrok/concepts/public-shares/
  * Cloudflare quick tunnels are HTTP/HTTPS only. Named tunnels can carry
    raw TCP, but the dialing side must run `cloudflared access tcp` and pass
    a Cloudflare Access login -- again impossible for the bare APK.

Both become viable the day the transport moves to HTTPS/WebSocket (which
would also encrypt the link). That migration is documented in the README.

This module is provider-pluggable: each provider starts a local process that
forwards a public endpoint to 127.0.0.1:<local_port> and parses the assigned
endpoint out of the process output.
"""

import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time


class TunnelError(Exception):
    pass


def _find_binary(name):
    """PATH first, then the working directory and the project folder.

    The fallback matters on Windows: release zips ship a bare `bore.exe` that
    users reasonably drop next to the project without touching PATH.
    """
    found = shutil.which(name)
    if found:
        return found
    here = os.path.dirname(os.path.abspath(__file__))
    for folder in (os.getcwd(), here):
        for candidate in (name, name + ".exe"):
            path = os.path.join(folder, candidate)
            if os.path.isfile(path):
                return path
    return None


class Tunnel:
    """A running tunnel process forwarding public endpoint -> local port."""

    def __init__(self, provider, process, host, port, command):
        self.provider = provider
        self.process = process
        self.host = host
        self.port = int(port)
        self.command = command

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()

    def alive(self):
        return self.process.poll() is None


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _clean_line(line):
    """Strip ANSI color codes so fancy banners cannot break endpoint parsing."""
    return ANSI_RE.sub("", line)


def _start_and_parse(command, parse, provider, timeout=30, env=None, on_prompt=None):
    try:
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                encoding="utf-8", errors="replace", bufsize=1, env=env)
    except FileNotFoundError:
        raise TunnelError("%s binary not found (tried: %s)" % (provider, " ".join(command)))
    out_q = queue.Queue()

    def _reader():
        try:
            while True:
                chunk = proc.stdout.read(1)
                if not chunk:
                    break
                out_q.put(chunk)
        except Exception as exc:  # keep the stream alive no matter what
            out_q.put("\n[reader-error] %s\n" % exc)
        finally:
            out_q.put(None)

    threading.Thread(target=_reader, daemon=True).start()

    endpoint = None
    deadline = time.monotonic() + timeout
    buffer = ""
    lines = []
    prompt_seen = False
    while time.monotonic() < deadline:
        try:
            chunk = out_q.get(timeout=0.2)
        except queue.Empty:
            if proc.poll() is not None:
                break
            continue
        if chunk is None:
            break
        buffer += chunk
        if not prompt_seen and "password:" in buffer.lower():
            # the provider is asking for a password the operator must type
            prompt_seen = True
            if on_prompt:
                on_prompt()
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            lines.append(line)
            endpoint = parse(_clean_line(line))
            if endpoint:
                break
        if endpoint:
            break
    if not endpoint and buffer:
        endpoint = parse(_clean_line(buffer))
    if not endpoint:
        proc.terminate()
        tail = "".join((lines + [buffer])[-20:])
        hint = ""
        lowered = tail.lower()
        if "timed out" in lowered or "could not connect" in lowered or "refused" in lowered:
            hint = ("\nHint: the tunnel's control port could not be reached -- a firewall "
                    "or ISP is likely blocking it. Try `--tunnel pinggy` (ssh on port 443, "
                    "rarely blocked), or another network (e.g. mobile hotspot or home "
                    "Wi-Fi). The blocked port is bore's control connection (7835) -- a "
                    "different pinned --tunnel-port will NOT work around it.")
        elif "allocated port" in lowered:
            hint = ("\nHint: the tunnel itself started (a remote port was allocated) but the "
                    "public URL line was not recognized. Read the `tcp://host:port` URL from "
                    "this ssh window (or dashboard.pinggy.io -> Active Tunnels), then build "
                    "with it directly: `python androRAT.py --build -i <host> -p <port> -o name.apk` "
                    "and listen with `python androRAT.py --shell -i 0.0.0.0 -p 8000`.")
        elif "permission denied" in lowered or "password:" in lowered:
            hint = ("\nHint: the ssh login did not go through. If a password prompt appeared, "
                    "type any password (e.g. `pinggy`) and press Enter -- with a Pinggy token "
                    "there is no prompt at all (`--tunnel-token`). See SETUP.md section 5.2.")
        raise TunnelError("%s did not report an endpoint within %ds. Output:\n%s%s"
                          % (provider, timeout, tail, hint))
    host, port = endpoint
    return Tunnel(provider, proc, host, port, command)


# -- bore -------------------------------------------------------------------

BORE_ENDPOINT_RE = re.compile(r"listening at ([A-Za-z0-9.-]+):(\d+)")


def parse_bore_line(line):
    m = BORE_ENDPOINT_RE.search(line)
    return (m.group(1), m.group(2)) if m else None


def start_bore(local_port, server="bore.pub", remote_port=None):
    binary = _find_binary("bore")
    if not binary:
        raise TunnelError(
            "bore not found on PATH (or next to the project as bore.exe). Install it "
            "with `cargo install bore-cli` or grab a release binary from "
            "https://github.com/ekzhang/bore/releases")
    command = [binary, "local", str(local_port), "--to", server]
    if remote_port:
        command += ["--port", str(remote_port)]
    return _start_and_parse(command, parse_bore_line, "bore")


# -- pinggy -----------------------------------------------------------------

PINGGY_ENDPOINT_RE = re.compile(r"tcp://([A-Za-z0-9.-]+):(\d+)")


def parse_pinggy_line(line):
    m = PINGGY_ENDPOINT_RE.search(line)
    return (m.group(1), m.group(2)) if m else None


def _pinggy_command(local_port, token=None):
    """ssh target: anonymous `tcp@free.pinggy.io`, or `<token>+tcp@` when a
    Pinggy access token is supplied (dashboard -> Manage Tokens)."""
    user = ("%s+tcp" % token) if token else "tcp"
    return ["ssh", "-p", "443",
            "-o", "StrictHostKeyChecking=no",
            "-o", "ServerAliveInterval=30",
            "-o", "PreferredAuthentications=password,keyboard-interactive",
            "-R", "0:localhost:%d" % int(local_port),
            "%s@free.pinggy.io" % user]


def _pinggy_password_hint():
    print("\n[pinggy] ssh is asking for a password: type anything (e.g. `pinggy`) "
          "and press Enter -- the free tunnel does not verify it. "
          "(Or skip the prompt entirely with `--tunnel-token <TOKEN>`.)")


def _posix_askpass():
    path = os.path.join(tempfile.gettempdir(), "androrat-askpass.sh")
    with open(path, "w") as fh:
        fh.write("#!/bin/sh\necho pinggy\n")
    os.chmod(path, 0o700)
    return path


def _windows_askpass():
    """Compile a tiny askpass.exe with the stock .NET compiler (csc).

    The free Pinggy tunnel does not verify the password -- anything passes --
    so a generated echo program answers the prompt non-interactively. Every
    step is self-tested; any failure returns None and ssh prompts normally.
    """
    out = os.path.join(tempfile.gettempdir(), "androrat-askpass.exe")

    def _works(path):
        try:
            r = subprocess.run([path, "test"], capture_output=True, text=True, timeout=5)
            return bool(r.stdout.strip())
        except Exception:
            return False

    if os.path.isfile(out) and _works(out):
        return out
    windir = os.environ.get("WINDIR") or r"C:\Windows"
    csc = None
    for sub in ("Microsoft.NET\\Framework64\\v4.0.30319",
                "Microsoft.NET\\Framework\\v4.0.30319"):
        cand = os.path.join(windir, sub, "csc.exe")
        if os.path.isfile(cand):
            csc = cand
            break
    if not csc:
        return None
    srcp = os.path.join(tempfile.gettempdir(), "androrat-askpass.cs")
    with open(srcp, "w") as fh:
        fh.write('using System; class P { static int Main(string[] a) '
                 '{ Console.WriteLine("pinggy"); return 0; } }')
    try:
        r = subprocess.run([csc, "/nologo", "/out:" + out, srcp],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return None
    except Exception:
        return None
    return out if _works(out) else None


def start_pinggy(local_port, token=None):
    if not _find_binary("ssh"):
        raise TunnelError("ssh not found on PATH (needed for the Pinggy tunnel)")
    command = _pinggy_command(local_port, token)
    askpass = _windows_askpass() if os.name == "nt" else _posix_askpass()
    env = None
    if askpass:
        env = dict(os.environ)
        env["SSH_ASKPASS"] = askpass
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env.setdefault("DISPLAY", "none:0")
    else:
        _pinggy_password_hint()
    return _start_and_parse(command, parse_pinggy_line, "pinggy",
                            timeout=90, env=env, on_prompt=_pinggy_password_hint)


PROVIDERS = {
    "bore": start_bore,
    "pinggy": start_pinggy,
}

DEFAULT_PROVIDER = "bore"


def start_tunnel(provider, local_port, remote_port=None, token=None):
    if provider not in PROVIDERS:
        raise TunnelError("unknown tunnel provider %r (choose from: %s)"
                          % (provider, ", ".join(sorted(PROVIDERS))))
    if provider == "bore":
        return start_bore(local_port, remote_port=remote_port)
    return PROVIDERS[provider](local_port, token=token)
