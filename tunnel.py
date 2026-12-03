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
import re
import shutil
import subprocess
import sys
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


def _start_and_parse(command, parse, provider, timeout=30):
    try:
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                universal_newlines=True, bufsize=1)
    except FileNotFoundError:
        raise TunnelError("%s binary not found (tried: %s)" % (provider, " ".join(command)))
    endpoint = None
    deadline = time.monotonic() + timeout
    collected = []
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if line == "":
            if proc.poll() is not None:
                break
            continue
        collected.append(line)
        endpoint = parse(line)
        if endpoint:
            break
    if not endpoint:
        proc.terminate()
        tail = "".join(collected[-20:])
        hint = ""
        lowered = tail.lower()
        if "timed out" in lowered or "could not connect" in lowered or "refused" in lowered:
            hint = ("\nHint: the tunnel's control port could not be reached -- a firewall "
                    "or ISP is likely blocking it. Try `--tunnel pinggy` (ssh on port 443, "
                    "rarely blocked), another network (e.g. mobile hotspot), or a different "
                    "pinned --tunnel-port.")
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


def start_pinggy(local_port):
    binary = _find_binary("ssh")
    if not binary:
        raise TunnelError("ssh not found on PATH (needed for the Pinggy tunnel)")
    command = [binary, "-p", "443",
               "-o", "StrictHostKeyChecking=no",
               "-o", "ServerAliveInterval=30",
               "-R", "0:localhost:%d" % int(local_port),
               "tcp@free.pinggy.io"]
    return _start_and_parse(command, parse_pinggy_line, "pinggy", timeout=45)


PROVIDERS = {
    "bore": start_bore,
    "pinggy": start_pinggy,
}

DEFAULT_PROVIDER = "bore"


def start_tunnel(provider, local_port, remote_port=None):
    if provider not in PROVIDERS:
        raise TunnelError("unknown tunnel provider %r (choose from: %s)"
                          % (provider, ", ".join(sorted(PROVIDERS))))
    if provider == "bore":
        return start_bore(local_port, remote_port=remote_port)
    return PROVIDERS[provider](local_port)
