# TCP over SSL Tunnel for Linux

A Linux rewrite of the Windows app *TCP Over SSL Tunnel 2.0.0*, with a GTK 4 /
libadwaita interface. It carries SSH over TLS with a custom **SNI** (e.g.
`zoom.us`) and gives you a local **SOCKS5 proxy** to point your browser at.

```
browser ──SOCKS5──▶ ssh -D 127.0.0.1:1080 ──▶ 127.0.0.1:8088 (TLS forwarder) ──TLS, SNI=zoom.us──▶ server:444
```

It reads and writes the same `.tost` profiles as the Windows app, so you can
import your existing profiles and keep using them on both systems.

## Install

Needs `python3-gi`, `gir1.2-adw-1` and `openssh-client`. *Route all traffic*
also needs `nftables` and `pkexec`. All of these are present on a standard
Ubuntu desktop.

```bash
sh install.sh
```

This copies the app to `~/.local/share/tcp-over-ssl-tunnel` and adds a launcher
to the app grid. Run `sh install.sh --uninstall` to remove it. To run without
installing, use `python3 tcp-over-ssl-tunnel` from this folder.

## Use

1. Open **TCP over SSL Tunnel**. Fill in the host, port, username, password and SNI,
   or use **Menu → Import .tost Profile…** to bring in your Windows profile.
2. Click **Connect**. When the badge turns green, the SOCKS5 proxy is live.
3. Point your browser at SOCKS5 `127.0.0.1:1080`, or turn on **Use as system proxy**
   so GNOME apps, Chrome and Firefox (with "Use system proxy settings") use it
   automatically. The original settings come back when you disconnect.
   In Firefox, also enable *Proxy DNS when using SOCKS v5*.

Profiles are saved automatically to `~/.config/tcp-over-ssl-tunnel/profiles`
(mode 0600). As in the Windows app, the password is stored in the profile.

## Route all traffic (VPN mode)

Turn on **Route all traffic** to send every app through the tunnel: terminal
tools, apt, Snap and Flatpak apps, games, and apps that ignore proxy settings.
No proxy setup is needed in any app.

```
any app ──TCP──▶ nftables redirect ──▶ transparent proxy :10801 ──▶ ssh SOCKS ──▶ tunnel
        ──DNS──▶ nftables redirect ──▶ DNS proxy :10853 ──TCP──▶ ssh SOCKS ──▶ 1.1.1.1
```

- When the tunnel connects, GNOME asks for your password once. A small root
  helper (`tost/routehelper.py`) installs one nftables table, `inet tost`, and
  holds it for the session.
- **Disconnect** removes the table. If the app crashes, the helper notices and
  removes the table itself. A reboot also clears it, because nothing is saved
  permanently.
- If rules are ever left behind, the app shows a **Restore Network** banner. You
  can also run `tcp-over-ssl-tunnel --restore-network`, or `sudo nft delete table inet tost`.

What gets through, and what doesn't:

| Traffic | In VPN mode |
|---|---|
| All TCP (web, apps, apt, git, ssh, …) | Through the tunnel |
| DNS (any resolver, including your router's) | Sent as TCP through the tunnel to the DNS server in **Advanced** (default `1.1.1.1`) |
| LAN (192.168.x, 10.x, printers, router page) | Direct, not tunnelled |
| Other UDP: voice/video calls, games, QUIC, NTP | **Blocked.** `ssh -D` carries TCP only. Browsers fall back to TCP automatically. |
| IPv6 | **Blocked.** AAAA lookups return no address, so apps use IPv4 straight away. |
| Ping (ICMP) | Blocked |
| Connections already open when VPN mode starts | Reset, so they reconnect through the tunnel |
| Tunnel drops / reconnecting | Everything is blocked until it is back (kill switch), never sent around the tunnel |

Docker containers and VMs use their own network paths and are not covered.

### Terminal mode

```bash
tcp-over-ssl-tunnel --cli "Profile name"     # or a path to a .tost file
tcp-over-ssl-tunnel --restore-network        # remove routing rules left by a crash
```

## Differences from the Windows version

| Windows 2.0.0                                   | Linux                                                            |
|-------------------------------------------------|------------------------------------------------------------------|
| plink.exe, password on the command line         | OpenSSH, password passed through `SSH_ASKPASS` (not visible in `ps`) |
| Accepts any server key (`ECHO Y \| plink`)      | Remembers the server key and warns if it changes (*Forget Server Key* resets it) |
| Retries forever, even with a wrong password     | Stops on wrong password; reconnects with backoff otherwise       |
| Sets the IE proxy through the registry          | Sets the GNOME system proxy and restores it afterwards           |
| —                                               | IPv4-first DNS. Some routers stall AAAA lookups for 15 s.         |
| —                                               | Live upload/download speed, uptime, LAN sharing, multiple profiles |

The TLS layer does not verify the certificate, since the SNI is deliberately
not the server's real name. Encryption and server authentication come from the
SSH layer inside it.
