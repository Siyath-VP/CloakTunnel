# CloakTunnel

A rewrite of *TCP Over SSL Tunnel 2.0.0* for **Linux and Windows**. It carries
SSH over TLS with a custom **SNI** (e.g. `zoom.us`) and gives you a local
**SOCKS5 proxy** to point your browser at.

```
browser ──SOCKS5──▶ SSH client (-D 127.0.0.1:1080) ──▶ 127.0.0.1:8088 (TLS forwarder) ──TLS, SNI=zoom.us──▶ server:444
```

It reads and writes the same `.tost` profiles as the original app, so you can
import your existing profiles and use them on both systems.

| | Linux | Windows |
|---|---|---|
| Interface | GTK 4 / libadwaita | Qt 6, with a tray icon |
| SSH client | OpenSSH (`ssh`) | Built in (asyncssh); nothing to install |
| Use as system proxy | GNOME proxy settings | Windows proxy settings (per user, no admin) |
| Route all traffic (VPN mode) | Yes (nftables) | Yes (Wintun virtual adapter) |
| Install | `sh install.sh` | Installer or portable zip, built with `windows\build.ps1` |

## Install on Linux

Needs `python3-gi`, `gir1.2-adw-1` and `openssh-client`. *Route all traffic*
also needs `nftables` and `pkexec`. All of these are present on a standard
Ubuntu desktop.

```bash
sh install.sh
```

This copies the app to `~/.local/share/cloaktunnel` and adds a launcher
to the app grid. Run `sh install.sh --uninstall` to remove it. To run without
installing, use `python3 bin/cloaktunnel` from this folder.

## Install on Windows

Build it once on a Windows PC (Windows 10 or 11, 64-bit):

1. Install Python 3.11 or newer from [python.org](https://www.python.org/downloads/windows/).
   Keep "py launcher" ticked.
2. Optional: install [Inno Setup 6](https://jrsoftware.org/isinfo.php) to also get a `setup.exe`.
3. Copy this folder to the PC, open PowerShell in it and run:

   ```powershell
   powershell -ExecutionPolicy Bypass -File windows\build.ps1
   ```

The build puts these in `dist\`:

- `CloakTunnel\CloakTunnel.exe`: the app. The folder is portable.
- `CloakTunnel-<version>-windows-x64.zip`: the same folder, zipped.
- `CloakTunnel-<version>-setup.exe`: only if Inno Setup is installed. It
  installs per user (no admin), adds Start Menu shortcuts, and can open `.tost`
  files with the app.

Windows may show a SmartScreen warning the first time, because the build isn't
code-signed. Click *More info → Run anyway*. The first time you use
**Share with local network**, Windows Firewall asks whether to allow the app.

## Use

1. Open **CloakTunnel**. Fill in the host, port, username, password and SNI,
   or use **Menu → Import .tost Profile…** to bring in an existing profile.
2. Click **Connect**. When the badge turns green, the SOCKS5 proxy is live.
3. Point your browser at SOCKS5 `127.0.0.1:1080`, or turn on **Use as system proxy**.
   Your previous proxy settings come back when you disconnect.
   - Linux: GNOME apps, Chrome, and Firefox set to "Use system proxy settings".
   - Windows: Edge, Chrome, and other apps that follow Windows proxy settings.
     Firefox does too when set to "Use system proxy settings".
   - In Firefox, also enable *Proxy DNS when using SOCKS v5*.

Closing the window while connected asks whether to keep the tunnel running in
the background. On Windows it then lives in the tray: click the icon to bring
the window back, or right-click it for Connect/Disconnect and Quit.

Where things are stored:

| | Linux | Windows |
|---|---|---|
| Profiles (include the password, as in the original app) | `~/.config/cloaktunnel/profiles` (mode 0600) | `%APPDATA%\CloakTunnel\profiles` |
| Log (also shown in the Log tab) | `~/.local/state/cloaktunnel/tunnel.log` | `%LOCALAPPDATA%\CloakTunnel\tunnel.log` (**Menu → Open Log Folder**) |

## Route all traffic (VPN mode)

Turn on **Route all traffic** to send every app through the tunnel: terminal
tools, apt, Snap and Flatpak apps, games, and apps that ignore proxy settings.
No proxy setup is needed in any app.

### Linux

```
any app ──TCP──▶ nftables redirect ──▶ transparent proxy :10801 ──▶ ssh SOCKS ──▶ tunnel
        ──DNS──▶ nftables redirect ──▶ DNS proxy :10853 ──TCP──▶ ssh SOCKS ──▶ 1.1.1.1
```

- When the tunnel connects, GNOME asks for your password once. A small root
  helper (`cloaktunnel/routehelper.py`) installs one nftables table, `inet cloaktunnel`, and
  holds it for the session.
- **Disconnect** removes the table. If the app crashes, the helper notices and
  removes the table itself. A reboot also clears it, because nothing is saved
  permanently.
- If rules are ever left behind, the app shows a **Restore Network** banner. You
  can also run `cloaktunnel --restore-network`, or `sudo nft delete table inet cloaktunnel`.

What gets through, and what doesn't:

| Traffic | In VPN mode |
|---|---|
| All TCP (web, apps, apt, git, ssh, …) | Through the tunnel |
| DNS (any resolver, including your router's) | Sent as TCP through the tunnel to the DNS server in **Advanced** (default `1.1.1.1`) |
| LAN (192.168.x, 10.x, printers, router page) | Direct, not tunnelled |
| Other UDP: voice/video calls, games, QUIC, NTP | **Blocked.** SSH SOCKS forwarding carries TCP only. Browsers fall back to TCP automatically. |
| IPv6 | **Blocked.** AAAA lookups return no address, so apps use IPv4 straight away. |
| Ping (ICMP) | Blocked |
| Connections already open when VPN mode starts | Reset, so they reconnect through the tunnel |
| Tunnel drops / reconnecting | Everything is blocked until it is back (kill switch), never sent around the tunnel |

Docker containers and VMs use their own network paths and are not covered.

### Windows

```
any app ──▶ routes 0.0.0.0/1, 128.0.0.0/1 ──▶ Wintun adapter "cloaktunnel-vpn" ──▶ hev-socks5-tunnel ──▶ SOCKS :1080 ──▶ tunnel
DNS     ──▶ 198.18.0.2 on the adapter: answered locally, the hostname is then opened through SOCKS
```

- When the tunnel connects, Windows shows one **administrator (UAC) prompt**.
  The app starts a copy of itself elevated as a helper (`cloaktunnel/winroute.py`). It
  creates a virtual network adapter with [Wintun](https://www.wintun.net) and runs
  [hev-socks5-tunnel](https://github.com/heiher/hev-socks5-tunnel), which turns the
  adapter's traffic into connections through the SOCKS port.
- The tunnel server keeps a route through your normal gateway, so the tunnel
  never loops into itself. LAN subnets keep their own routes and stay direct.
- **DNS** is answered on the adapter with placeholder addresses (`198.18.128.x`),
  and the real lookup happens on the SSH server when the connection is opened. No
  DNS server setting is needed, so **Advanced → DNS server** only applies on Linux.
- **Disconnect** removes everything. If the app crashes, the helper notices and
  cleans up. If the helper itself dies, Windows removes the adapter together with
  its routes and DNS setting. Nothing is saved permanently: routes go to the
  temporary ("active") store, so a reboot clears them too.

What gets through on Windows: all TCP goes through the tunnel; LAN is direct;
other UDP (QUIC, calls, games, NTP), IPv6 and ping are **blocked**; while the
tunnel reconnects, connections fail rather than going around it (kill switch).
Connections that were already open when VPN mode starts are not reset; they
stall, and apps reconnect through the tunnel.

The helper logs to `%LOCALAPPDATA%\CloakTunnel\route-helper.log`.

*Use as system proxy* is still there for when you only need browsers and apps
that follow Windows proxy settings; it needs no administrator rights.

## Terminal mode

```bash
cloaktunnel --cli "Profile name"     # or a path to a .tost file
cloaktunnel --restore-network        # Linux: remove routing rules left by a crash
```

On Windows, run it from source for console output: `py -m cloaktunnel --cli "Profile name"`.

## Project layout

```
cloaktunnel/     shared core: profiles (.tost), TLS forwarder, SSH supervisor, CLI
  tunnel.py      engine; SSH via OpenSSH (Linux) or asyncssh (Windows)
  app.py         Linux UI (GTK 4 / libadwaita)
  qtapp.py       Windows UI (Qt 6); also runs on Linux with --ui qt
  sysproxy.py    GNOME system proxy        winproxy.py  Windows system proxy
  routeall.py    VPN mode (Linux)          routehelper.py  its root helper
  winroute.py    VPN mode (Windows): Wintun adapter + elevated helper
bin/cloaktunnel  Linux launcher
install.sh       Linux installer
windows/         Windows build: build.ps1, installer.iss, launcher, icon;
                 vendor/ gets hev-socks5-tunnel and wintun.dll (fetched by build.ps1, pinned by SHA-256)
```

## Differences from the original 2.0.0

| Original 2.0.0 (Windows)                        | This version                                                     |
|-------------------------------------------------|------------------------------------------------------------------|
| plink.exe, password on the command line         | OpenSSH via `SSH_ASKPASS` (Linux) or in-process SSH (Windows); the password never appears in a process list |
| Accepts any server key (`ECHO Y \| plink`)      | Remembers the server key and refuses to connect if it changes, before sending the password (*Forget Server Key* resets it) |
| Retries forever, even with a wrong password     | Stops on a wrong password; reconnects with backoff otherwise     |
| Sets the IE proxy with `reg add` through an admin prompt | Sets the system proxy without admin rights and restores your previous settings afterwards |
| —                                               | IPv4-first DNS. Some routers stall AAAA lookups for 15 s.         |
| —                                               | Live upload/download speed, uptime, LAN sharing, multiple profiles, log file |
| —                                               | Route all traffic (VPN mode) with a kill switch                  |

The TLS layer does not verify the certificate, since the SNI is deliberately
not the server's real name. Encryption and server authentication come from the
SSH layer inside it.
