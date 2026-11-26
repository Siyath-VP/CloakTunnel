"""Headless mode: run a profile from the terminal and print the log."""

import getpass
import os
import signal
import sys
import threading
import time
from pathlib import Path

from .profile import Profile, ProfileStore
from .tunnel import ACTIVE_STATES, TunnelEngine

COLORS = {"error": "\033[31m", "warn": "\033[33m", "ok": "\033[32m"}


def run(target):
    store = ProfileStore()
    path = Path(target)
    if path.suffix == ".tost" and path.exists():
        profile = Profile.load(path)
    elif target in store.names():
        profile = store.load(target)
    else:
        sys.exit(f"No profile named {target!r} and no such .tost file. Profiles: {', '.join(store.names()) or '(none)'}")

    if os.environ.get("CLOAKTUNNEL_PASSWORD"):
        profile.password = os.environ["CLOAKTUNNEL_PASSWORD"]
    if profile.ssh_enabled and not profile.password and sys.stdin and sys.stdin.isatty():
        profile.password = getpass.getpass(f"SSH password for {profile.username}@{profile.ssh_host}: ")
    problems = profile.validate()
    if problems:
        sys.exit("Profile is incomplete: " + "; ".join(m for _, m in problems))

    tty = bool(sys.stdout) and sys.stdout.isatty()  # None in the windowed .exe
    done = threading.Event()

    def on_event(kind, data):
        if kind == "log":
            color = COLORS.get(data["level"], "") if tty else ""
            print(f"{time.strftime('%H:%M:%S')} {color}{data['msg']}{'\033[0m' if color else ''}", flush=True)
        elif kind == "state":
            print(f"{time.strftime('%H:%M:%S')} == {data['state'].upper()}"
                  f"{' — ' + data['detail'] if data['detail'] else ''}", flush=True)
            if data["state"] not in ACTIVE_STATES:
                done.set()
        elif kind == "route":
            print(f"{time.strftime('%H:%M:%S')} == ROUTE ALL: {data['state'].upper()}"
                  f"{' — ' + data['detail'] if data['detail'] else ''}", flush=True)

    engine = TunnelEngine(profile, on_event)
    signal.signal(signal.SIGINT, lambda *_: engine.stop(wait=False))
    signal.signal(signal.SIGTERM, lambda *_: engine.stop(wait=False))
    engine.start()
    while not done.wait(0.5):
        pass
    engine.stop()
    return 0 if engine.state == "stopped" else 1
