"""Root helper for "Route all traffic" mode. Started through pkexec, stdlib only.

It installs one nftables table (``inet cloaktunnel``) that sends every outgoing TCP
connection to the app's local transparent proxy and DNS to its DNS proxy, and
rejects everything else that would leave the machine outside the tunnel
(UDP, IPv6, ping). LAN addresses and the tunnel server itself stay direct.

The helper keeps the rules only while its stdin is open: it removes them on
"quit", on EOF (the app exited or crashed) and on SIGTERM/SIGHUP.

    routehelper.py --server IP --tcp-port N --dns-port N   apply, wait, clean up
    routehelper.py --cleanup                               remove leftovers
"""

import argparse
import ipaddress
import os
import signal
import subprocess
import sys

TABLE = "cloaktunnel"
PID_FILE = "/run/cloaktunnel-route.pid"
LEGACY = ("tost", "/run/tost-route.pid")  # before the app was renamed

LAN4 = ["0.0.0.0/8", "10.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
        "192.168.0.0/16", "224.0.0.0/4", "255.255.255.255/32"]
LAN6 = ["::1/128", "fe80::/10", "fc00::/7", "ff00::/8"]


def find_nft():
    for path in ("/usr/sbin/nft", "/sbin/nft", "/usr/bin/nft"):
        if os.access(path, os.X_OK):
            return path
    sys.exit("ERROR nftables (nft) is not installed")


def ruleset(servers, tcp_port, dns_port):
    bypass4 = ", ".join(LAN4 + [f"{ip}/32" for ip in servers])
    bypass6 = ", ".join(LAN6)
    return f"""
table inet {TABLE}
delete table inet {TABLE}
table inet {TABLE} {{
    set bypass4 {{ type ipv4_addr; flags interval; elements = {{ {bypass4} }} }}
    set bypass6 {{ type ipv6_addr; flags interval; elements = {{ {bypass6} }} }}

    chain nat_output {{
        type nat hook output priority -100; policy accept;
        # DNS to any server (router, ISP, public) goes to the app's resolver.
        meta nfproto ipv4 udp dport 53 ip daddr != 127.0.0.0/8 redirect to :{dns_port}
        meta nfproto ipv6 udp dport 53 ip6 daddr != ::1 redirect to :{dns_port}
        meta nfproto ipv4 tcp dport 53 ip daddr != 127.0.0.0/8 redirect to :{tcp_port}
        meta nfproto ipv6 tcp dport 53 ip6 daddr != ::1 redirect to :{tcp_port}
        meta nfproto ipv4 ip daddr @bypass4 return
        meta nfproto ipv4 meta l4proto tcp redirect to :{tcp_port}
    }}

    chain filter_output {{
        type filter hook output priority 0; policy accept;
        oifname "lo" accept
        ct direction reply accept
        ct state related accept
        meta nfproto ipv4 ip daddr @bypass4 accept
        meta nfproto ipv6 ip6 daddr @bypass6 accept
        # Anything left would bypass the tunnel: connections opened before the
        # rules, UDP (QUIC, calls, games), IPv6 and ping. Refuse it quickly so
        # apps fall back to TCP/IPv4 instead of hanging.
        meta l4proto tcp reject with tcp reset
        reject
    }}
}}
"""


def nft(args, stdin=None):
    return subprocess.run([find_nft(), *args], input=stdin, capture_output=True, text=True)


def remove_rules():
    for table, pid_file in ((TABLE, PID_FILE), LEGACY):
        nft(["delete", "table", "inet", table])
        try:
            os.unlink(pid_file)
        except FileNotFoundError:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", action="append", default=[])
    ap.add_argument("--tcp-port", type=int)
    ap.add_argument("--dns-port", type=int)
    ap.add_argument("--cleanup", action="store_true")
    args = ap.parse_args()

    if os.geteuid() != 0:
        sys.exit("ERROR must run as root")
    if args.cleanup:
        remove_rules()
        print("DONE", flush=True)
        return 0

    try:
        servers = [str(ipaddress.IPv4Address(s)) for s in args.server]
    except ValueError as e:
        sys.exit(f"ERROR bad server address: {e}")
    if not servers:
        sys.exit("ERROR no server address")
    for port in (args.tcp_port, args.dns_port):
        if port is None or not 1 <= port <= 65535:
            sys.exit("ERROR bad port")

    def on_signal(*_):
        remove_rules()
        print("DONE", flush=True)
        os._exit(0)

    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, on_signal)

    r = nft(["-f", "-"], stdin=ruleset(servers, args.tcp_port, args.dns_port))
    if r.returncode != 0:
        print(f"ERROR nft: {r.stderr.strip()}", flush=True)
        return 1
    try:
        with open(PID_FILE, "w") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass
    print("READY", flush=True)

    try:
        for line in sys.stdin:  # blocks until "quit" or EOF
            if line.strip() == "quit":
                break
    finally:
        remove_rules()
        print("DONE", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
