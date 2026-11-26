"""Tunnel engine: TLS/SNI forwarder + SSH dynamic (SOCKS) proxy.

Data path (same design as the original app, with OpenSSH or asyncssh in place of plink):

    browser --SOCKS5--> ssh -D 127.0.0.1:<socks>   (OpenSSH client, or asyncssh in-process)
                         |  plain SSH
                         v
                127.0.0.1:<listen>  TLS forwarder (this module)
                         |  TLS with custom SNI, certificate not verified
                         v
                 <ssh_host>:<ssh_port>  (stunnel / SSL-wrapped SSH server)

The forwarder also accepts HTTP CONNECT requests, so other SSH clients can use
127.0.0.1:<listen> as an HTTP proxy and reach any SSL tunnel server with the
same SNI, as the original app allowed.

The engine runs its own asyncio loop in a background thread. All state is
reported through ``on_event(kind, data)``; callers marshal it to their UI.
"""

import asyncio
import itertools
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .profile import HOST_KEY_PREFIX, IS_WINDOWS, KNOWN_HOSTS
from .routeall import RouteAll

# "openssh" runs the system ssh client; "asyncssh" speaks SSH in-process (used
# on Windows, where the inbox OpenSSH can't take a password non-interactively).
SSH_BACKEND = os.environ.get("CLOAKTUNNEL_SSH_BACKEND") or ("asyncssh" if IS_WINDOWS else "openssh")

# Engine states
STOPPED = "stopped"
STARTING = "starting"
CONNECTING = "connecting"
CONNECTED = "connected"
RECONNECTING = "reconnecting"
LISTENING = "listening"  # forwarder only (SSH disabled)
FAILED = "failed"

ACTIVE_STATES = {STARTING, CONNECTING, CONNECTED, RECONNECTING, LISTENING}

_SSH_NOISE = re.compile(
    r"^(debug\d:|Transferred: |Connection to port \d+ forwarding|channel \d+: |"
    r"Local connections to |Authenticated to .* using|Bytes per second)"
)


def tls_context(version):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    # The SNI is deliberately not the server's real name, so the certificate
    # can't match it. The SSH layer inside is authenticated by its host key.
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    pinned = {
        "tls1.3": ssl.TLSVersion.TLSv1_3,
        "tls1.2": ssl.TLSVersion.TLSv1_2,
        "tls1.1": ssl.TLSVersion.TLSv1_1,
        "tls1.0": ssl.TLSVersion.TLSv1,
    }.get(version)
    if pinned:
        if pinned < ssl.TLSVersion.TLSv1_2:
            ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
        ctx.minimum_version = pinned
        ctx.maximum_version = pinned
    return ctx


def port_free(port, host="127.0.0.1"):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        # Like ssh's own listener: ignore TIME_WAIT leftovers, fail only on a live listener.
        # (On Windows SO_REUSEADDR would let us bind over a live listener, so skip it.)
        if not IS_WINDOWS:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            s.listen(1)
            return True
        except OSError:
            return False


_ssh_option_cache = {}


def ssh_supports(option):
    """True if the installed OpenSSH accepts ``-o option`` (e.g. 'WarnWeakCrypto=no')."""
    if option not in _ssh_option_cache:
        r = subprocess.run(["ssh", "-G", "-F", "/dev/null", "-o", option, "x"],
                           capture_output=True)
        _ssh_option_cache[option] = r.returncode == 0
    return _ssh_option_cache[option]


def host_key_alias(profile):
    return f"{HOST_KEY_PREFIX}{profile.ssh_host.strip().lower()}-{profile.ssh_port}"


def _known_host_lines():
    try:
        return KNOWN_HOSTS.read_text().splitlines()
    except OSError:
        return []


def stored_host_key(alias):
    """'keytype base64' stored for this server alias, or None."""
    for line in _known_host_lines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] == alias:
            return f"{parts[1]} {parts[2]}"
    return None


def store_host_key(alias, key_text):
    KNOWN_HOSTS.parent.mkdir(parents=True, exist_ok=True)
    with KNOWN_HOSTS.open("a") as f:
        f.write(f"{alias} {key_text}\n")


def forget_host_key(profile):
    """Remove the stored SSH host key for this profile's server (OpenSSH and asyncssh alike)."""
    alias = host_key_alias(profile)
    lines = _known_host_lines()
    kept = [l for l in lines if l.split()[:1] != [alias]]
    if len(kept) == len(lines):
        return False
    KNOWN_HOSTS.write_text("".join(f"{l}\n" for l in kept))
    return True


class TunnelEngine:
    def __init__(self, profile, on_event):
        self.p = profile.copy()
        self.on_event = on_event
        self.state = STOPPED
        self.bytes_up = 0
        self.bytes_down = 0
        self.connected_since = None
        self._loop = None
        self._thread = None
        self._stopping = None
        self._ssh = None
        self._ssh_conn = None
        self._server = None
        self._conn_tasks = set()
        self._conn_ids = itertools.count(1)
        self._ctx = tls_context(self.p.tls_version)
        self._sni = self.p.clean_sni()
        self._dns_cache = {}
        self._askpass_dir = None
        self._route = None
        self._route_task = None
        # Per SSH attempt: did TLS to the server come up, and did the server send anything?
        self._attempt_id = 0
        self._tls_up = False
        self._server_spoke = False

    # ---------------- public API (any thread) ----------------

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._thread_main, name="tunnel", daemon=True)
        self._thread.start()

    def stop(self, wait=True):
        loop = self._loop
        if loop and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._request_stop)
            except RuntimeError:
                pass
        if wait and self._thread and threading.current_thread() is not self._thread:
            self._thread.join(timeout=8)

    def reconnect_now(self):
        """Restart the SSH client immediately (e.g. user pressed Reconnect)."""
        if self._loop and (self._ssh_conn or (self._ssh and self._ssh.returncode is None)):
            self._loop.call_soon_threadsafe(self._terminate_ssh)

    @property
    def running(self):
        return self.state in ACTIVE_STATES

    # ---------------- internals ----------------

    def _emit(self, kind, **data):
        try:
            self.on_event(kind, data)
        except Exception:  # never let a UI callback kill the engine
            pass

    def log(self, msg, level="info"):
        self._emit("log", level=level, msg=msg)

    def _set_state(self, state, detail=""):
        self.state = state
        if state == CONNECTED:
            self.connected_since = time.monotonic()
        elif state != LISTENING:
            self.connected_since = None
        self._emit("state", state=state, detail=detail)

    def _request_stop(self):
        if self._stopping and not self._stopping.is_set():
            self.log("Stopping…")
            self._stopping.set()
            self._terminate_ssh()

    def _thread_main(self):
        self._loop = asyncio.new_event_loop()
        try:
            self._loop.run_until_complete(self._main())
        except Exception as e:  # pragma: no cover - last-resort guard
            self.log(f"Engine crashed: {e!r}", "error")
            self._set_state(FAILED, str(e))
        finally:
            self._loop.close()

    async def _main(self):
        self._stopping = asyncio.Event()
        self.bytes_up = self.bytes_down = 0
        self._set_state(STARTING)
        ticker = asyncio.create_task(self._stats_ticker())
        final_state, final_detail = STOPPED, ""
        try:
            if not await self._start_forwarder():
                final_state, final_detail = FAILED, f"Port {self.p.listen_port} is already in use"
                return
            if not self.p.ssh_enabled:
                self._set_state(LISTENING, f"TLS forwarder on 127.0.0.1:{self.p.listen_port}")
                await self._stopping.wait()
                return
            if self.p.route_all:
                if IS_WINDOWS:
                    from .winroute import WinRouteAll
                    self._route = WinRouteAll(self)
                else:
                    self._route = RouteAll(self)
                if not await self._route.start_listeners():
                    final_state, final_detail = FAILED, "Ports needed to route all traffic are in use"
                    return
            final_state, final_detail = await self._ssh_supervisor()
        finally:
            ticker.cancel()
            await self._shutdown()
            self._set_state(final_state, final_detail)

    async def _shutdown(self):
        # Restore normal routing first, so apps aren't cut off while we tear down.
        if self._route_task and not self._route_task.done():
            self._route_task.cancel()
        if self._route:
            await self._route.disable()
        self._terminate_ssh()
        if self._ssh and self._ssh.returncode is None:
            try:
                await asyncio.wait_for(self._ssh.wait(), 3)
            except asyncio.TimeoutError:
                self._ssh.kill()
        if self._server:
            self._server.close()
        for t in list(self._conn_tasks):
            t.cancel()
        if self._conn_tasks:
            await asyncio.gather(*self._conn_tasks, return_exceptions=True)
        if self._route:
            await self._route.close()
        if self._askpass_dir:
            shutil.rmtree(self._askpass_dir, ignore_errors=True)
        self.log("Tunnel stopped.")

    async def _stats_ticker(self):
        while True:
            await asyncio.sleep(1)
            self._emit("stats", up=self.bytes_up, down=self.bytes_down,
                       connections=len(self._conn_tasks))

    # ---------------- TLS forwarder ----------------

    async def _start_forwarder(self):
        try:
            self._server = await asyncio.start_server(
                self._on_client, "127.0.0.1", self.p.listen_port, reuse_address=not IS_WINDOWS)
        except OSError as e:
            self.log(f"Cannot listen on 127.0.0.1:{self.p.listen_port}: {e.strerror}", "error")
            return False
        self.log(f"TLS forwarder listening on 127.0.0.1:{self.p.listen_port} "
                 f"→ {self.p.ssh_host}:{self.p.ssh_port} (SNI {self._sni})")
        return True

    async def _on_client(self, reader, writer):
        task = asyncio.current_task()
        self._conn_tasks.add(task)
        try:
            await self._handle_client(reader, writer)
        finally:
            self._conn_tasks.discard(task)

    async def _handle_client(self, reader, writer):
        cid = next(self._conn_ids)
        up_writer = None
        try:
            # Peek at the first bytes: an HTTP CONNECT picks the target,
            # anything else (an SSH banner, or silence) goes to the SSH server.
            try:
                first = await asyncio.wait_for(reader.read(65536), 1.5)
            except asyncio.TimeoutError:
                first = b""
            host, port, reply = self.p.ssh_host.strip(), int(self.p.ssh_port), None
            if first.startswith(b"CONNECT "):
                while b"\r\n\r\n" not in first and len(first) < 16384:
                    more = await asyncio.wait_for(reader.read(65536), 10)
                    if not more:
                        return
                    first += more
                head, _, first = first.partition(b"\r\n\r\n")
                target = head.split(b" ", 2)[1].decode("ascii", "replace")
                h, _, prt = target.rpartition(":")
                host, port = h.strip("[]"), int(prt)
                reply = b"HTTP/1.1 200 Connection established\r\n\r\n"
                self.log(f"[#{cid}] HTTP CONNECT {host}:{port}")
            elif not first and reader.at_eof():
                return

            t0 = time.monotonic()
            try:
                addr = await self._resolve(host, port)
                up_reader, up_writer = await asyncio.wait_for(
                    asyncio.open_connection(addr, port, ssl=self._ctx, server_hostname=self._sni,
                                            ssl_handshake_timeout=30),
                    40)
            except (OSError, asyncio.TimeoutError, ssl.SSLError) as e:
                if not self._route:  # with all traffic routed, DNS needs this tunnel: keep the address
                    self._dns_cache.pop((host, port), None)
                reason = "timed out" if isinstance(e, asyncio.TimeoutError) else (
                    getattr(e, "reason", None) or getattr(e, "strerror", None) or str(e))
                self.log(f"[#{cid}] TLS connection to {host}:{port} failed: {reason}", "error")
                if reply:
                    writer.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                return
            sslobj = up_writer.get_extra_info("ssl_object")
            peer = up_writer.get_extra_info("peername") or ("?",)
            self.log(f"[#{cid}] TLS up: {host} ({peer[0]}) {sslobj.version()} "
                     f"{sslobj.cipher()[0]}, SNI {self._sni}, {int((time.monotonic() - t0) * 1000)} ms")
            if reply:
                writer.write(reply)
            if first:
                up_writer.write(first)
                self.bytes_up += len(first)
            first_down = None
            if not reply:  # the SSH client's own connection (not an HTTP CONNECT)
                attempt_id = self._attempt_id
                self._tls_up = True

                def first_down():
                    if attempt_id == self._attempt_id:
                        self._server_spoke = True
            await self._pipe_both(reader, writer, up_reader, up_writer, first_down=first_down)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.log(f"[#{cid}] {type(e).__name__}: {e}", "error")
        finally:
            for w in (writer, up_writer):
                if w:
                    w.close()

    async def _resolve(self, host, port):
        """IPv4 first: on many home networks the AAAA lookup stalls for ~15 s."""
        cached = self._dns_cache.get((host, port))
        if cached:
            return cached
        loop = asyncio.get_running_loop()
        t0 = time.monotonic()
        try:
            infos = await asyncio.wait_for(
                loop.getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_STREAM), 20)
        except (OSError, asyncio.TimeoutError):
            infos = await asyncio.wait_for(
                loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), 30)
        addr = infos[0][4][0]
        ms = int((time.monotonic() - t0) * 1000)
        if addr != host:
            self.log(f"Resolved {host} → {addr} ({ms} ms)")
        self._dns_cache[(host, port)] = addr
        return addr

    async def _pipe_both(self, c_reader, c_writer, s_reader, s_writer, count=True, first_down=None):
        async def pipe(src, dst, upload):
            first = not upload and first_down
            while True:
                data = await src.read(65536)
                if not data:
                    return
                if first:
                    first = False
                    first_down()
                dst.write(data)
                if count and upload:
                    self.bytes_up += len(data)
                elif count:
                    self.bytes_down += len(data)
                await dst.drain()

        tasks = [asyncio.create_task(pipe(c_reader, s_writer, True)),
                 asyncio.create_task(pipe(s_reader, c_writer, False))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    # ---------------- SSH client ----------------

    def _askpass(self):
        if not self._askpass_dir:
            base = os.environ.get("XDG_RUNTIME_DIR") or None
            self._askpass_dir = tempfile.mkdtemp(prefix="cloaktunnel-", dir=base)
            script = Path(self._askpass_dir) / "askpass"
            script.write_text('#!/bin/sh\nprintf "%s\\n" "$CLOAKTUNNEL_SSH_PASSWORD"\n')
            script.chmod(0o700)
        return str(Path(self._askpass_dir) / "askpass")

    def _ssh_command(self):
        bind = "0.0.0.0" if self.p.allow_lan else "127.0.0.1"
        KNOWN_HOSTS.parent.mkdir(parents=True, exist_ok=True)
        opts = {
            "ExitOnForwardFailure": "yes",
            "ServerAliveInterval": "15",
            "ServerAliveCountMax": "3",
            "ConnectTimeout": "60",
            "HostKeyAlias": host_key_alias(self.p),
            "StrictHostKeyChecking": "accept-new",
            "UserKnownHostsFile": str(KNOWN_HOSTS),
            "GlobalKnownHostsFile": "/dev/null",
            "CheckHostIP": "no",
            "UpdateHostKeys": "no",
            "PubkeyAuthentication": "no",
            "IdentitiesOnly": "yes",
            "IdentityFile": "none",
            "PreferredAuthentications": "password,keyboard-interactive",
            "NumberOfPasswordPrompts": "1",
            "ControlMaster": "no",
            "ControlPath": "none",
            "LogLevel": "VERBOSE",
        }
        cmd = ["ssh", "-N", "-F", "/dev/null", "-p", str(self.p.listen_port),
               "-D", f"{bind}:{self.p.socks_port}", "-l", self.p.username.strip()]
        for k, v in opts.items():
            cmd += ["-o", f"{k}={v}"]
        if ssh_supports("WarnWeakCrypto=no"):
            cmd += ["-o", "WarnWeakCrypto=no"]
        return cmd + ["127.0.0.1"]

    def _terminate_ssh(self):
        if self._ssh and self._ssh.returncode is None:
            try:
                self._ssh.send_signal(signal.SIGTERM)
            except ProcessLookupError:
                pass
        if self._ssh_conn:
            self._ssh_conn.close()

    async def _ssh_supervisor(self):
        """Run ssh, restarting it while auto-reconnect is on. Returns final (state, detail)."""
        if SSH_BACKEND == "openssh" and not shutil.which("ssh"):
            self.log("OpenSSH client not found. Install it with: sudo apt install openssh-client", "error")
            return FAILED, "OpenSSH client (ssh) is not installed"
        bind = "0.0.0.0" if self.p.allow_lan else "127.0.0.1"
        if not port_free(self.p.socks_port, bind):
            self.log(f"SOCKS port {self.p.socks_port} is already in use.", "error")
            return FAILED, f"SOCKS port {self.p.socks_port} is already in use"

        attempt = 0
        backoff = 0  # grows only for real failures, not for a busy server's drops
        while not self._stopping.is_set():
            attempt += 1
            self._attempt_id += 1
            self._tls_up = self._server_spoke = False
            started = time.monotonic()
            run_once = self._run_asyncssh_once if SSH_BACKEND == "asyncssh" else self._run_ssh_once
            outcome, detail = await run_once(attempt)
            if self._stopping.is_set():
                return STOPPED, ""
            if outcome == "fatal":
                return FAILED, detail
            busy = self._tls_up and not self._server_spoke
            if busy:
                detail = "Server closed the connection before SSH started (server busy?)"
                self.log(detail, "warn")
            if not self.p.auto_reconnect:
                return FAILED, detail or "Connection closed"
            if busy:
                # Busy SSL-SSH servers often drop new connections after a timeout
                # (~10 s) and accept the next one: retry soon, without backing off.
                # Wait a little longer if it dropped us at once, to avoid hammering it.
                delay = 1 if time.monotonic() - started >= 5 else 5
            else:
                backoff += 1
                if time.monotonic() - started > 60:
                    backoff = 1  # it was up for a while: reconnect quickly
                delay = min(2 ** backoff, 30)
            self.log(f"Reconnecting in {delay} s…", "warn")
            self._set_state(RECONNECTING, f"{detail or 'Connection lost'} — retrying in {delay} s")
            try:
                await asyncio.wait_for(self._stopping.wait(), delay)
            except asyncio.TimeoutError:
                pass
        return STOPPED, ""

    def _on_authenticated(self):
        bind = "0.0.0.0" if self.p.allow_lan else "127.0.0.1"
        self.log(f"SSH authenticated — SOCKS5 proxy ready on {bind}:{self.p.socks_port}", "ok")
        self._set_state(CONNECTED, f"SOCKS5 proxy on 127.0.0.1:{self.p.socks_port}")
        if self._route and not self._route_task:
            server_ip = self._dns_cache.get((self.p.ssh_host.strip(), int(self.p.ssh_port)))
            self._route_task = asyncio.create_task(self._route.enable(server_ip))

    async def _run_asyncssh_once(self, attempt):
        """One SSH session with asyncssh: password auth, pinned host key, SOCKS listener."""
        import asyncssh  # imported lazily: only the Windows build bundles it

        self._set_state(CONNECTING, f"Connecting to {self.p.ssh_host}…" +
                        (f" (attempt {attempt})" if attempt > 1 else ""))
        self.log(f"Starting SSH as {self.p.username.strip()} (SOCKS on port {self.p.socks_port})")
        alias = host_key_alias(self.p)
        known = stored_host_key(alias)
        try:
            trusted = ([asyncssh.import_public_key(known)], [], []) if known else None
            conn = await asyncio.wait_for(asyncssh.connect(
                "127.0.0.1", self.p.listen_port, username=self.p.username.strip(),
                password=self.p.password, known_hosts=trusted, config=[], client_keys=None,
                agent_path=None, preferred_auth=("password", "keyboard-interactive"),
                keepalive_interval=15, keepalive_count_max=3), 60)
        except asyncssh.PermissionDenied:
            self.log(f"{self.p.username.strip()}: Permission denied.", "error")
            return "fatal", "Authentication failed — check username and password"
        except asyncssh.HostKeyNotVerifiable:
            self.log("The server's host key has changed since the last connection.", "error")
            return "fatal", "Server host key changed — use “Forget server key” if this is expected"
        except (OSError, asyncssh.Error, asyncio.TimeoutError, ValueError) as e:
            reason = "timed out" if isinstance(e, asyncio.TimeoutError) else (
                getattr(e, "reason", None) or getattr(e, "strerror", None) or str(e) or type(e).__name__)
            if not (self._tls_up and not self._server_spoke):  # else the supervisor explains it
                self.log(f"SSH connection failed: {reason}", "error")
            return "retry", _summarize(str(reason)) or "Could not connect"

        self._ssh_conn = conn
        try:
            server = conn.get_extra_info("server_version", "")
            self.log(f"Remote protocol version: {server}")
            if not known:
                key = conn.get_server_host_key()
                if key:
                    keytype, b64 = key.export_public_key("openssh").decode().split()[:2]
                    store_host_key(alias, f"{keytype} {b64}")
                    self.log(f"Permanently added '{alias}' ({key.get_algorithm()}) to the list of known hosts.")
            bind = "0.0.0.0" if self.p.allow_lan else "127.0.0.1"
            try:
                listener = await conn.forward_socks(bind, self.p.socks_port)
            except OSError as e:
                self.log(f"Cannot open SOCKS port {bind}:{self.p.socks_port}: {e.strerror}", "error")
                return "fatal", f"SOCKS port {self.p.socks_port} is already in use"
            self._on_authenticated()
            closed = asyncio.ensure_future(conn.wait_closed())
            stopping = asyncio.ensure_future(self._stopping.wait())
            await asyncio.wait({closed, stopping}, return_when=asyncio.FIRST_COMPLETED)
            stopping.cancel()
            listener.close()
            if self._stopping.is_set():
                return "stopped", ""
            self.log("SSH connection closed.", "warn")
            return "retry", "Connection lost"
        finally:
            self._ssh_conn = None
            conn.close()
            try:
                await asyncio.wait_for(conn.wait_closed(), 3)
            except (asyncio.TimeoutError, OSError, asyncssh.Error):
                pass

    async def _run_ssh_once(self, attempt):
        self._set_state(CONNECTING, f"Connecting to {self.p.ssh_host}…" +
                        (f" (attempt {attempt})" if attempt > 1 else ""))
        self.log(f"Starting SSH as {self.p.username.strip()} (SOCKS on port {self.p.socks_port})")
        env = {k: v for k, v in os.environ.items() if k not in ("SSH_AUTH_SOCK", "SSH_AGENT_PID")}
        env.update(SSH_ASKPASS=self._askpass(), SSH_ASKPASS_REQUIRE="force",
                   CLOAKTUNNEL_SSH_PASSWORD=self.p.password, LC_ALL="C")
        self._ssh = await asyncio.create_subprocess_exec(
            *self._ssh_command(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, env=env, start_new_session=True)

        fatal = None
        last_error = ""
        authenticated = False
        while True:
            line = await self._ssh.stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", "replace").rstrip()
            if not text:
                continue
            low = text.lower()
            if "authenticated to" in low and not authenticated:
                authenticated = True
                self._on_authenticated()
                continue
            if "permission denied" in low:
                fatal = "Authentication failed — check username and password"
            elif "identification has changed" in low or "host key verification failed" in low:
                fatal = "Server host key changed — use “Forget server key” if this is expected"
            elif "could not resolve" in low:
                last_error = text
            elif "address already in use" in low and "bind" in low:
                fatal = f"SOCKS port {self.p.socks_port} is already in use"
            if _SSH_NOISE.match(text):
                continue
            if text.startswith(("Server accepts key", "Authenticating to", "Remote protocol version")):
                self.log(text)
                continue
            level = "error" if any(w in low for w in ("error", "denied", "failed", "refused", "closed", "reset")) else "info"
            if level == "error":
                last_error = text
            self.log(text, level)

        code = await self._ssh.wait()
        if self._stopping.is_set():
            return "stopped", ""
        self.log(f"SSH exited (code {code}).", "warn" if not fatal else "error")
        if fatal:
            return "fatal", fatal
        if authenticated:
            return "retry", "Connection lost"
        return "retry", _summarize(last_error) or "Could not connect"


def _summarize(line):
    line = re.sub(r"^(ssh: |kex_exchange_identification: )", "", line)
    if "Connection closed by remote host" in line or "Connection closed by 127.0.0.1" in line:
        return "Server closed the connection during handshake"
    return line[:140]
