"""Route-all-traffic mode: send every app's traffic through the tunnel.

The root helper (routehelper.py, started with pkexec) installs nftables rules
that redirect all outgoing TCP to REDIRECT_PORT and all DNS to DNS_PORT. This
module runs the two local listeners behind those ports:

* a transparent TCP proxy: it reads each connection's original destination
  (SO_ORIGINAL_DST) and opens it through ssh's SOCKS5 port;
* a DNS proxy: it answers UDP queries by asking ``dns_server`` over TCP through
  the same SOCKS port, so lookups never leave the machine in the clear.

UDP other than DNS cannot travel through ``ssh -D``; the firewall rejects it
rather than letting it bypass the tunnel. AAAA queries get an empty answer, so
apps go straight to IPv4 instead of trying blocked IPv6 first.
"""

import asyncio
import ipaddress
import os
import socket
import struct
import subprocess
import time
from pathlib import Path

from .routehelper import LEGACY, PID_FILE

REDIRECT_PORT = 10801
DNS_PORT = 10853
HELPER = Path(__file__).with_name("routehelper.py")
_SO_ORIGINAL_DST = 80  # same value for IPv4 (SOL_IP) and IPv6 (SOL_IPV6)

SOCKS_ERRORS = {1: "general failure", 2: "not allowed", 3: "network unreachable",
                4: "host unreachable", 5: "connection refused", 6: "TTL expired"}


def _python():
    return "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else "python3"


def helper_command(*args):
    cmd = [_python(), "-I", str(HELPER), *args]
    return cmd if os.geteuid() == 0 else ["pkexec", *cmd]


def leftover_rules():
    """True if a previous session's redirect rules are still installed (helper gone)."""
    for pid_file in (PID_FILE, LEGACY[1]):
        try:
            pid = int(Path(pid_file).read_text().strip())
        except (OSError, ValueError):
            continue
        if not Path(f"/proc/{pid}").exists():
            return True
    return False


def restore_network():
    """Remove leftover rules. Blocks while the password prompt is open."""
    r = subprocess.run(helper_command("--cleanup"), capture_output=True, text=True)
    return r.returncode == 0


def original_dst(sock):
    if sock.family == socket.AF_INET:
        raw = sock.getsockopt(socket.SOL_IP, _SO_ORIGINAL_DST, 16)
        return socket.inet_ntop(socket.AF_INET, raw[4:8]), struct.unpack("!H", raw[2:4])[0]
    raw = sock.getsockopt(socket.IPPROTO_IPV6, _SO_ORIGINAL_DST, 28)
    return socket.inet_ntop(socket.AF_INET6, raw[8:24]), struct.unpack("!H", raw[2:4])[0]


async def socks_connect(socks_port, host, port, timeout=30):
    """Open host:port through a local no-auth SOCKS5 server (ssh -D)."""
    reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", socks_port), 5)
    try:
        writer.write(b"\x05\x01\x00")
        if await asyncio.wait_for(reader.readexactly(2), timeout) != b"\x05\x00":
            raise ConnectionError("SOCKS handshake rejected")
        ip = ipaddress.ip_address(host)
        writer.write(b"\x05\x01\x00" + (b"\x01" if ip.version == 4 else b"\x04") + ip.packed
                     + struct.pack("!H", port))
        head = await asyncio.wait_for(reader.readexactly(4), timeout)
        if head[1] != 0:
            raise ConnectionError(SOCKS_ERRORS.get(head[1], f"SOCKS error {head[1]}"))
        size = {1: 4, 4: 16}.get(head[3])
        if size is None:
            size = (await reader.readexactly(1))[0]
        await reader.readexactly(size + 2)
        return reader, writer
    except BaseException:
        writer.close()
        raise


# ---------------------------------------------------------------- DNS helpers

def dns_question_end(msg):
    """Offset just past the single question, or None if the message is malformed."""
    if len(msg) < 12 or msg[4:6] != b"\x00\x01":
        return None
    i = 12
    while i < len(msg):
        n = msg[i]
        if n == 0:
            end = i + 5
            return end if end <= len(msg) else None
        if n & 0xC0:
            return None
        i += 1 + n
    return None


def dns_reply(query, qend, rcode=0):
    """A reply with no answers: NOERROR/NODATA (rcode 0) or SERVFAIL (rcode 2)."""
    flags = struct.unpack("!H", query[2:4])[0]
    flags = (flags | 0x8000 | 0x0080) & ~0x020F | rcode  # QR, RA; clear TC and RCODE
    return query[:2] + struct.pack("!HHHHH", flags, 1, 0, 0, 0) + query[12:qend]


class _DnsProtocol(asyncio.DatagramProtocol):
    def __init__(self, router):
        self.router = router
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.router.spawn(self.router.answer_dns(self.transport, data, addr))


class RouteAll:
    def __init__(self, engine):
        self.e = engine
        self.servers = []
        self.helper = None
        self.ready = False
        self.active_connections = 0
        self._listeners = []
        self._tasks = set()
        self._last_fail_log = 0.0

    # ---------------- listeners ----------------

    async def start_listeners(self):
        loop = asyncio.get_running_loop()
        try:
            self._listeners.append(await asyncio.start_server(
                self._on_redirect, "127.0.0.1", REDIRECT_PORT, reuse_address=True))
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _DnsProtocol(self), local_addr=("127.0.0.1", DNS_PORT))
            self._listeners.append(transport)
        except OSError as e:
            self.e.log(f"Cannot open the local redirect ports {REDIRECT_PORT}/{DNS_PORT}: {e.strerror}", "error")
            await self.close()
            return False
        # IPv6 DNS (e.g. a router's fe80:: resolver) is redirected to [::1].
        try:
            self._listeners.append(await asyncio.start_server(
                self._on_redirect, "::1", REDIRECT_PORT, reuse_address=True))
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _DnsProtocol(self), local_addr=("::1", DNS_PORT))
            self._listeners.append(transport)
        except OSError:
            pass  # IPv6 disabled on loopback: nothing to catch there
        return True

    async def close(self):
        for listener in self._listeners:
            listener.close()
        self._listeners.clear()
        for t in list(self._tasks):
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    def spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # ---------------- firewall helper ----------------

    async def enable(self, server_ip):
        """Install the firewall rules via the root helper. Returns True on success."""
        self.servers = [server_ip]
        self.e._emit("route", state="waiting", detail="Waiting for administrator permission…")
        self.e.log("Asking for administrator permission to route all traffic…")
        cmd = helper_command("--server", server_ip, "--tcp-port", str(REDIRECT_PORT),
                             "--dns-port", str(DNS_PORT))
        try:
            self.helper = await asyncio.create_subprocess_exec(
                *cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except FileNotFoundError as e:
            return self._failed(f"Cannot start the routing helper ({e.filename} not found)")
        line = (await self.helper.stdout.readline()).decode(errors="replace").strip()
        if line != "READY":
            err = (await self.helper.stderr.read()).decode(errors="replace").strip()
            code = await self.helper.wait()
            if code in (126, 127) and not line:
                return self._failed("Administrator permission was not granted")
            return self._failed(line.removeprefix("ERROR ") or err or f"Routing helper failed (code {code})")
        self.ready = True
        self.e.log(f"All traffic now goes through the tunnel (DNS via {self.e.p.dns_server.strip()}; "
                   "UDP and IPv6 are blocked).", "ok")
        self.e._emit("route", state="active", detail="All traffic goes through the tunnel")
        self.spawn(self._watch_helper())
        return True

    def _failed(self, msg):
        self.helper = None
        self.e.log(f"Route all traffic: {msg}. Continuing as a SOCKS proxy only.", "error")
        self.e._emit("route", state="failed", detail=msg)
        return False

    async def _watch_helper(self):
        helper = self.helper
        await helper.wait()
        if self.helper is helper and self.ready:  # died on its own, not via disable()
            self.ready = False
            self.helper = None
            self.e.log("The routing helper exited; traffic is no longer forced through the tunnel.", "warn")
            self.e._emit("route", state="off", detail="")

    async def disable(self):
        helper, self.helper = self.helper, None
        was_ready, self.ready = self.ready, False
        if not helper or helper.returncode is not None:
            return
        try:
            helper.stdin.write(b"quit\n")
            await helper.stdin.drain()
            helper.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass
        if was_ready:  # still at the password prompt otherwise: it will clean up on its own
            try:
                await asyncio.wait_for(helper.wait(), 10)
            except asyncio.TimeoutError:
                pass
            self.e.log("Normal network routing restored.")
        self.e._emit("route", state="off", detail="")

    # ---------------- traffic ----------------

    async def _on_redirect(self, reader, writer):
        upstream = None
        self.active_connections += 1
        try:
            host, port = original_dst(writer.get_extra_info("socket"))
            ip = ipaddress.ip_address(host)
            if ip.is_loopback and port == REDIRECT_PORT:
                return  # connected to us directly, not redirected
            if port == 53 and (ip.is_private or ip.is_loopback):
                host = self.e.p.dns_server.strip()  # LAN resolvers are unreachable from the server
            try:
                up_reader, upstream = await socks_connect(self.e.p.socks_port, host, port)
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError) as e:
                self._log_failure(f"{host}:{port}: {e or type(e).__name__}")
                return
            await self.e._pipe_both(reader, writer, up_reader, upstream, count=False)
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            self.active_connections -= 1
            for w in (writer, upstream):
                if w:
                    w.close()

    def _log_failure(self, msg):
        now = time.monotonic()
        if now - self._last_fail_log > 10:  # don't flood the log while the tunnel is down
            self._last_fail_log = now
            self.e.log(f"Blocked connection (tunnel not ready): {msg}", "warn")

    async def answer_dns(self, transport, query, addr):
        qend = dns_question_end(query)
        if qend is None or query[2] & 0x80:  # malformed, or not a query
            return
        qtype = struct.unpack("!H", query[qend - 4:qend - 2])[0]
        if qtype == 28:  # AAAA: IPv6 is blocked, so say "no IPv6 address"
            transport.sendto(dns_reply(query, qend), addr)
            return
        try:
            reply = await asyncio.wait_for(self._dns_over_tcp(query), 8)
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, ValueError):
            reply = dns_reply(query, qend, rcode=2)
        transport.sendto(reply, addr)

    async def _dns_over_tcp(self, query):
        reader, writer = await socks_connect(self.e.p.socks_port, self.e.p.dns_server.strip(), 53, timeout=8)
        try:
            writer.write(struct.pack("!H", len(query)) + query)
            size = struct.unpack("!H", await reader.readexactly(2))[0]
            return await reader.readexactly(size)
        finally:
            writer.close()
