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

Needs `python3-gi`, `gir1.2-adw-1` and `openssh-client`. All three are present on
a standard Ubuntu desktop.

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

### Terminal mode

```bash
tcp-over-ssl-tunnel --cli "Profile name"     # or a path to a .tost file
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
