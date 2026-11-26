"""Route-all-traffic (VPN) mode on Windows.

Windows has no nftables, so instead of redirecting sockets we add a virtual
network adapter and route everything into it:

    any app ──▶ routes 0.0.0.0/1 + 128.0.0.0/1 ──▶ Wintun adapter "cloaktunnel-vpn"
            ──▶ hev-socks5-tunnel (userspace TCP/IP) ──SOCKS5──▶ SSH -D port ──▶ tunnel
    DNS     ──▶ 198.18.0.2 on the adapter: hev "mapdns" answers with a placeholder
                address, then opens the *hostname* through SOCKS, so the SSH
                server does the real lookup and no UDP is needed.

The tunnel server keeps a host route through the normal gateway, so the tunnel
itself never loops into the adapter. LAN subnets keep their more specific routes.
Other UDP and IPv6 go into the adapter and fail there (ssh -D carries TCP only),
so they are blocked rather than leaked. While the SSH link is down, the routes
stay and connections fail: a kill switch, as on Linux.

Changing routes needs administrator rights. The app starts its own executable
elevated (one UAC prompt) as a helper: ``--route-helper``. The helper connects
back to a localhost control socket and keeps everything in place only while
that socket is open; when the app quits or crashes it tears down. hev runs in a
kill-on-close job, so if the helper itself dies, hev dies too, and Windows
removes the adapter together with its routes and DNS setting. Nothing is
written permanently: routes go to the "active" store, which a reboot clears.
"""

import argparse
import asyncio
import ctypes
import os
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from pathlib import Path

from .profile import STATE_DIR

ADAPTER = "cloaktunnel-vpn"
ADAPTER_GUID = "{8A5C6E3B-1F2D-4B7A-9C0E-7D3F5A1B2C4D}"
TUN_IP = "198.18.0.1"
DNS_IP = "198.18.0.2"
MAP_NET, MAP_MASK = "198.18.128.0", "255.255.128.0"  # placeholder addresses handed out by mapdns
HELPER_LOG = STATE_DIR / "route-helper.log"
CREATE_NO_WINDOW = 0x08000000


def vendor_dir():
    """Folder with hev-socks5-tunnel.exe and wintun.dll."""
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "vendor"
    return Path(__file__).resolve().parent.parent / "windows" / "vendor"


def missing_files():
    d = vendor_dir()
    return [n for n in ("hev-socks5-tunnel.exe", "wintun.dll") if not (d / n).exists()]


# ============================================================ app side

class _ShellExecuteInfo(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG), ("hwnd", wintypes.HWND),
                ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR),
                ("lpParameters", wintypes.LPCWSTR), ("lpDirectory", wintypes.LPCWSTR),
                ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
                ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY), ("dwHotKey", wintypes.DWORD),
                ("hIconOrMonitor", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]


def _launch_elevated(args):
    """Start this app elevated with ``args``. Returns a process handle, or raises OSError."""
    if getattr(sys, "frozen", False):
        exe, params, cwd = sys.executable, [], None
    else:
        pyw = Path(sys.executable).with_name("pythonw.exe")
        exe = str(pyw if pyw.exists() else sys.executable)
        params, cwd = ["-m", "cloaktunnel"], str(Path(__file__).resolve().parent.parent)
    info = _ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = 0x00000040 | 0x00000100 | 0x00000400  # NOCLOSEPROCESS | NOASYNC | FLAG_NO_UI
    info.lpVerb = "runas"
    info.lpFile = exe
    info.lpParameters = subprocess.list2cmdline(params + args)
    info.lpDirectory = cwd
    info.nShow = 0  # SW_HIDE
    ctypes.windll.ole32.CoInitializeEx(None, 0x2 | 0x4)  # apartment-threaded, no OLE1 DDE
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info)):
        raise ctypes.WinError()
    return info.hProcess


def _in_daemon_thread(fn, *args):
    """Run a blocking call (the UAC prompt) without holding up interpreter exit."""
    loop = asyncio.get_running_loop()
    fut = loop.create_future()

    def target():
        try:
            result, error = fn(*args), None
        except BaseException as e:  # noqa: BLE001 - handed to the awaiting coroutine
            result, error = None, e

        def deliver():
            if fut.done():
                return
            if error is not None:
                fut.set_exception(error)
            else:
                fut.set_result(result)
        try:
            loop.call_soon_threadsafe(deliver)
        except RuntimeError:  # loop already closed: the engine stopped meanwhile
            if result:
                ctypes.windll.kernel32.CloseHandle(result)

    threading.Thread(target=target, name="uac", daemon=True).start()
    return fut


class WinRouteAll:
    """Same interface as routeall.RouteAll, used by TunnelEngine on Windows."""

    def __init__(self, engine):
        self.e = engine
        self.ready = False
        self._server = None
        self._writer = None
        self._process = None
        self._tasks = set()
        self._hello = None

    async def start_listeners(self):
        return True  # nothing to listen on: hev talks to the SOCKS port directly

    async def close(self):
        if self._server:
            self._server.close()
            self._server = None
        for t in list(self._tasks):
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._process:
            ctypes.windll.kernel32.CloseHandle(self._process)
            self._process = None

    def _spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _failed(self, msg):
        self.e.log(f"Route all traffic: {msg}. Continuing as a SOCKS proxy only.", "error")
        self.e._emit("route", state="failed", detail=msg)
        return False

    async def enable(self, server_ip):
        missing = missing_files()
        if missing:
            return self._failed(f"VPN components are missing ({', '.join(missing)})")
        self.e._emit("route", state="waiting", detail="Waiting for administrator permission…")
        self.e.log("Asking for administrator permission to route all traffic…")
        token = secrets.token_hex(16)
        loop = asyncio.get_running_loop()
        self._hello = loop.create_future()

        async def on_helper(reader, writer):
            try:
                line = await asyncio.wait_for(reader.readline(), 10)
            except (asyncio.TimeoutError, OSError):
                writer.close()
                return
            if line.decode(errors="replace").strip() != f"HELLO {token}" or self._hello.done():
                writer.close()
                return
            self._writer = writer
            self._hello.set_result(reader)

        self._server = await asyncio.start_server(on_helper, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        args = ["--route-helper", "--control-port", str(port), "--token", token,
                "--server", server_ip, "--socks-port", str(self.e.p.socks_port)]
        try:
            self._process = await _in_daemon_thread(_launch_elevated, args)
        except OSError as e:
            self._server.close()
            if getattr(e, "winerror", None) == 1223:  # ERROR_CANCELLED: user said No
                return self._failed("Administrator permission was not granted")
            return self._failed(f"Cannot start the routing helper ({e.strerror or e})")

        exited = self._spawn(self._wait_process())
        done, _ = await asyncio.wait({self._hello, exited}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
        if self._hello not in done:
            self._server.close()
            return self._failed("The routing helper did not start")
        reader = self._hello.result()
        self._server.close()  # one helper only
        while True:
            line = await self._readline(reader, 60)
            if line is None:
                return self._failed("The routing helper stopped during setup")
            if line == "READY":
                break
            if line.startswith("ERROR "):
                self._writer.close()
                return self._failed(line[6:])
            self._helper_log(line)
        self.ready = True
        self.e.log("All traffic now goes through the tunnel (DNS is resolved by the server; "
                   "UDP and IPv6 are blocked).", "ok")
        self.e._emit("route", state="active", detail="All traffic goes through the tunnel")
        self._spawn(self._watch(reader))
        return True

    async def _wait_process(self):
        handle = self._process
        while handle and ctypes.windll.kernel32.WaitForSingleObject(wintypes.HANDLE(handle), 0) == 0x102:
            await asyncio.sleep(0.2)  # WAIT_TIMEOUT: still running

    @staticmethod
    async def _readline(reader, timeout=None):
        try:
            line = await asyncio.wait_for(reader.readline(), timeout)
        except (asyncio.TimeoutError, OSError):
            return None
        return line.decode(errors="replace").strip() if line else None

    def _helper_log(self, line):
        if line.startswith("LOG "):
            level, _, msg = line[4:].partition(" ")
            self.e.log(msg, level if level in ("info", "warn", "error", "ok") else "info")

    async def _watch(self, reader):
        while (line := await self._readline(reader)) is not None:
            if line.startswith("ERROR "):
                self.e.log(f"Route all traffic: {line[6:]}", "error")
            else:
                self._helper_log(line)
        if self.ready:  # helper went away on its own, not via disable()
            self.ready = False
            self.e.log("The routing helper exited; traffic is no longer forced through the tunnel.", "warn")
            self.e._emit("route", state="off", detail="")

    async def disable(self):
        if self._hello and not self._hello.done():
            self._hello.cancel()  # still at the UAC prompt: the helper finds no app and exits
        writer, self._writer = self._writer, None
        was_ready, self.ready = self.ready, False
        if not writer:
            return
        try:
            writer.write(b"quit\n")
            await writer.drain()
        except OSError:
            pass
        if was_ready and self._process:
            try:
                await asyncio.wait_for(self._wait_process(), 15)
            except asyncio.TimeoutError:
                pass
            self.e.log("Normal network routing restored.")
        writer.close()
        self.e._emit("route", state="off", detail="")


# ============================================================ elevated helper

class _Helper:
    def __init__(self, args):
        self.a = args
        self.sock = None
        self.hev = None
        self.job = None
        self.workdir = None
        self.server_route = None  # (ip, ifindex, gateway)
        self.lock = threading.Lock()

    # ---- control channel ----

    def send(self, line):
        with self.lock:
            try:
                self.sock.sendall((line + "\n").encode())
            except OSError:
                pass
        self.write_log(line)

    def log(self, msg, level="info"):
        self.send(f"LOG {level} {msg}")

    def write_log(self, line):
        try:
            HELPER_LOG.parent.mkdir(parents=True, exist_ok=True)
            with HELPER_LOG.open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
        except OSError:
            pass

    # ---- helpers ----

    def run(self, *cmd, check=True):
        r = subprocess.run(cmd, capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
        if check and r.returncode != 0:
            out = (r.stdout + r.stderr).strip().replace("\r", "").replace("\n", " ")
            raise RuntimeError(f"{' '.join(cmd[:4])}…: {out or f'exit {r.returncode}'}")
        return r

    @staticmethod
    def best_route(ip):
        """(interface index, next hop) Windows uses to reach ``ip`` right now."""
        class Row(ctypes.Structure):
            _fields_ = [(n, wintypes.DWORD) for n in (
                "dest", "mask", "policy", "next_hop", "if_index", "type", "proto", "age",
                "next_hop_as", "m1", "m2", "m3", "m4", "m5")]
        row = Row()
        dest = struct.unpack("<I", socket.inet_aton(ip))[0]
        err = ctypes.windll.iphlpapi.GetBestRoute(dest, 0, ctypes.byref(row))
        if err:
            raise RuntimeError(f"No route to the tunnel server {ip} (error {err})")
        return row.if_index, socket.inet_ntoa(struct.pack("<I", row.next_hop))

    @staticmethod
    def adapter_index():
        """Interface index of our Wintun adapter, or None while it doesn't exist yet."""
        class GUID(ctypes.Structure):
            _fields_ = [("d1", wintypes.DWORD), ("d2", wintypes.WORD), ("d3", wintypes.WORD),
                        ("d4", ctypes.c_ubyte * 8)]
        guid = GUID()
        ctypes.oledll.ole32.CLSIDFromString(ADAPTER_GUID, ctypes.byref(guid))
        luid = ctypes.c_uint64()
        index = wintypes.DWORD()
        iphlp = ctypes.windll.iphlpapi
        if (iphlp.ConvertInterfaceGuidToLuid(ctypes.byref(guid), ctypes.byref(luid))
                and iphlp.ConvertInterfaceAliasToLuid(ADAPTER, ctypes.byref(luid))):  # by GUID, else by name
            return None
        if iphlp.ConvertInterfaceLuidToIndex(ctypes.byref(luid), ctypes.byref(index)):
            return None
        return index.value

    def start_hev(self):
        vendor = vendor_dir()
        self.workdir = Path(tempfile.mkdtemp(prefix="cloaktunnel-vpn-"))
        conf = self.workdir / "hev.yml"
        hev_log = STATE_DIR / "hev-socks5-tunnel.log"
        conf.write_text(f"""tunnel:
  name: {ADAPTER}
  guid: '{ADAPTER_GUID.strip("{}")}'
  mtu: 1500
  ipv4: {TUN_IP}
  ipv6: 'fc00::1'
socks5:
  address: 127.0.0.1
  port: {int(self.a.socks_port)}
  udp: 'udp'
mapdns:
  address: {DNS_IP}
  port: 53
  network: {MAP_NET}
  netmask: {MAP_MASK}
  cache-size: 10000
misc:
  log-file: '{hev_log.as_posix()}'
  log-level: warn
""")
        self.hev = subprocess.Popen([str(vendor / "hev-socks5-tunnel.exe"), str(conf)], cwd=str(vendor),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
        self.job = _kill_on_close_job(self.hev)

    # ---- setup / teardown ----

    def setup(self):
        server = self.a.server
        ifindex, gateway = self.best_route(server)
        if gateway != "0.0.0.0":
            self.run("netsh", "interface", "ipv4", "add", "route", f"{server}/32", f"interface={ifindex}",
                     f"nexthop={gateway}", "metric=1", "store=active", check=False)
            self.server_route = (server, ifindex, gateway)
            self.log(f"Tunnel server {server} stays on the normal route (via {gateway}).")

        self.start_hev()
        index = None
        for _ in range(200):  # up to 20 s for the adapter (the first run also installs the driver)
            if self.hev.poll() is not None:
                raise RuntimeError(f"hev-socks5-tunnel exited (code {self.hev.returncode}); "
                                   f"see {STATE_DIR / 'hev-socks5-tunnel.log'}")
            index = self.adapter_index()
            if index:
                break
            time.sleep(0.1)
        if not index:
            raise RuntimeError("The virtual network adapter did not appear")
        time.sleep(0.5)  # let hev finish configuring it

        ip4 = ["netsh", "interface", "ipv4"]
        addrs = self.run(*ip4, "show", "addresses", str(index), check=False).stdout
        if TUN_IP not in addrs:
            self.run(*ip4, "set", "address", str(index), "static", TUN_IP, "255.255.255.255")
        self.run(*ip4, "set", "subinterface", str(index), "mtu=1500", "store=active", check=False)
        self.run(*ip4, "set", "interface", str(index), "metric=1", check=False)
        self.run(*ip4, "set", "dnsservers", str(index), "static", DNS_IP, "primary", "validate=no")
        for prefix in ("0.0.0.0/1", "128.0.0.0/1"):
            self.run(*ip4, "add", "route", prefix, f"interface={index}", "nexthop=0.0.0.0",
                     "metric=1", "store=active")
        # IPv6 into the adapter too, where it fails: blocked, never around the tunnel.
        for prefix in ("::/1", "8000::/1"):
            self.run("netsh", "interface", "ipv6", "add", "route", prefix, f"interface={index}",
                     "metric=1", "store=active", check=False)
        self.run("ipconfig", "/flushdns", check=False)
        self.log(f"Virtual adapter {ADAPTER} is up (interface {index}).")

    def teardown(self):
        if self.hev and self.hev.poll() is None:
            self.hev.terminate()  # Windows removes the adapter with its routes and DNS
            try:
                self.hev.wait(5)
            except subprocess.TimeoutExpired:
                pass
        if self.server_route:
            server, ifindex, gateway = self.server_route
            self.run("netsh", "interface", "ipv4", "delete", "route", f"{server}/32", f"interface={ifindex}",
                     f"nexthop={gateway}", "store=active", check=False)
            self.server_route = None
        self.run("ipconfig", "/flushdns", check=False)  # drop the placeholder addresses
        if self.workdir:
            shutil.rmtree(self.workdir, ignore_errors=True)

    def main(self):
        self.write_log(f"helper start: server={self.a.server} socks={self.a.socks_port}")
        try:
            self.sock = socket.create_connection(("127.0.0.1", int(self.a.control_port)), 10)
            self.sock.settimeout(None)  # block for "quit"/EOF: idle is normal, not a sign the app left
            self.sock.sendall(f"HELLO {self.a.token}\n".encode())
        except OSError as e:
            self.write_log(f"cannot reach the app: {e}")
            return 1
        try:
            self.setup()
        except Exception as e:
            self.send(f"ERROR {e}")
            self.teardown()
            return 1
        self.send("READY")

        stop = threading.Event()

        def control():
            buf = b""
            try:
                while not stop.is_set():
                    data = self.sock.recv(4096)
                    if not data:
                        break  # the app exited or crashed
                    buf += data
                    if b"quit" in buf:
                        break
            except OSError:
                pass
            stop.set()

        threading.Thread(target=control, daemon=True).start()
        while not stop.wait(0.5):
            if self.hev.poll() is not None:
                self.send(f"ERROR hev-socks5-tunnel exited unexpectedly (code {self.hev.returncode})")
                break
        self.teardown()
        self.write_log("helper stop: routing restored")
        try:
            self.sock.close()
        except OSError:
            pass
        return 0


def _kill_on_close_job(proc):
    """Put ``proc`` in a job that kills it when our handle closes (i.e. if the helper dies)."""
    class BasicLimit(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class IoCounters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

    class ExtendedLimit(ctypes.Structure):
        _fields_ = [("Basic", BasicLimit), ("Io", IoCounters), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32 = ctypes.windll.kernel32
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    job = k32.CreateJobObjectW(None, None)
    info = ExtendedLimit()
    info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    k32.SetInformationJobObject(wintypes.HANDLE(job), 9, ctypes.byref(info), ctypes.sizeof(info))
    k32.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(int(proc._handle)))
    return job  # kept open for the helper's lifetime


def helper_main(argv):
    parser = argparse.ArgumentParser(prog="cloaktunnel --route-helper")
    parser.add_argument("--control-port", required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--server", required=True)
    parser.add_argument("--socks-port", required=True)
    args = parser.parse_args(argv)
    socket.inet_aton(args.server)  # an IPv4 address, never a name or an option
    return _Helper(args).main()
