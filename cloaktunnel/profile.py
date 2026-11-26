"""Tunnel profiles, stored in the Windows app's .tost format.

A .tost file is one base64-encoded ``KEY=value`` pair per line. We keep the
same keys (and the original values for TLS version, Yes/No flags, colors) so
profiles move freely between this app and the original TCP Over SSL Tunnel 2.0.0.
Settings the original lacks use extra keys, which it ignores but keeps. (They are
named LINUX_* for historical reasons; the Windows build reads them too.)
"""

import base64
import ipaddress
import json
import os
import re
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

IS_WINDOWS = os.name == "nt"

if IS_WINDOWS:
    CONFIG_DIR = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "CloakTunnel"
    STATE_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "CloakTunnel"
    LEGACY_CONFIG_DIR = CONFIG_DIR.with_name("TCP over SSL Tunnel")
else:
    CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "cloaktunnel"
    STATE_DIR = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "cloaktunnel"
    LEGACY_CONFIG_DIR = CONFIG_DIR.with_name("tcp-over-ssl-tunnel")
PROFILES_DIR = CONFIG_DIR / "profiles"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
KNOWN_HOSTS = CONFIG_DIR / "known_hosts"
LOG_FILE = STATE_DIR / "tunnel.log"
HOST_KEY_PREFIX = "cloaktunnel-"


def migrate_legacy_config():
    """Copy settings from the app's old name ("TCP over SSL Tunnel") on first run.

    Profiles, settings and remembered server keys come along; server-key
    entries are relabelled so they stay trusted. The old folder is left as is.
    """
    if CONFIG_DIR.exists() or not LEGACY_CONFIG_DIR.is_dir():
        return False
    import shutil
    shutil.copytree(LEGACY_CONFIG_DIR, CONFIG_DIR)
    if KNOWN_HOSTS.exists():
        lines = KNOWN_HOSTS.read_text().splitlines()
        KNOWN_HOSTS.write_text("".join(
            (HOST_KEY_PREFIX + l[len("tost-"):] if l.startswith("tost-") else l) + "\n" for l in lines))
    return True

# UI label -> value written to .tost (the Windows app's combo box texts).
TLS_VERSIONS = {
    "auto": "SSLv23",
    "tls1.3": "TLSv1.3",
    "tls1.2": "TLSv1.2",
    "tls1.1": "TLSv1.1",
    "tls1.0": "TLSv1",
}
_TLS_FROM_TOST = {v.lower(): k for k, v in TLS_VERSIONS.items()}


@dataclass
class Profile:
    name: str = "Default"
    ssh_host: str = ""
    ssh_port: int = 443
    username: str = ""
    password: str = ""
    sni: str = ""
    tls_version: str = "auto"
    socks_port: int = 1080
    listen_port: int = 8088
    ssh_enabled: bool = True
    auto_reconnect: bool = True
    allow_lan: bool = False
    system_proxy: bool = False
    route_all: bool = False
    dns_server: str = "1.1.1.1"
    # Keys we don't manage (Color, Font_Color, ...) are written back untouched.
    extra: dict = field(default_factory=dict)

    def copy(self, **changes):
        return replace(self, extra=dict(self.extra), **changes)

    def clean_sni(self):
        return re.sub(r"^https?://", "", self.sni.strip()).strip("/")

    def validate(self):
        """Return a list of (field_name, message) problems; empty when valid."""
        problems = []
        if not self.ssh_host.strip():
            problems.append(("ssh_host", "SSH host is required"))
        if not self.clean_sni():
            problems.append(("sni", "SNI host is required"))
        if self.ssh_enabled:
            if not self.username.strip():
                problems.append(("username", "Username is required"))
            if not self.password:
                problems.append(("password", "Password is required"))
        for name in ("ssh_port", "socks_port", "listen_port"):
            if not 1 <= int(getattr(self, name)) <= 65535:
                problems.append((name, "Port must be between 1 and 65535"))
        if self.ssh_enabled and self.socks_port == self.listen_port:
            problems.append(("socks_port", "SOCKS port and TLS listen port must differ"))
        if self.route_all:
            if not self.ssh_enabled:
                problems.append(("route_all", "Routing all traffic needs the SSH client (Advanced)"))
        if self.route_all and not IS_WINDOWS:  # Windows: the server resolves names (mapdns)
            try:
                ipaddress.IPv4Address(self.dns_server.strip())
            except ValueError:
                problems.append(("dns_server", "DNS server must be an IPv4 address, e.g. 1.1.1.1"))
        return problems

    # ---- .tost serialization ----

    def to_tost_dict(self):
        d = {"Version": "2.0.0", "Color": "#8686c4", "Font_Color": "#ffffff"}
        d.update(self.extra)
        yes = lambda b: "Yes" if b else "No"
        d.update({
            "LISTEN": str(self.listen_port),
            "SSH_A": yes(self.ssh_enabled),
            "SSH_R": yes(self.auto_reconnect),
            "SSH_HOST": self.ssh_host.strip(),
            "SSH_PORT": str(self.ssh_port),
            "SSH_LOGIN": self.username.strip(),
            "SSH_PASS": self.password,
            "SOCKS_PORT": str(self.socks_port),
            "SSL_PROTOCOL": TLS_VERSIONS.get(self.tls_version, "SSLv23"),
            "SNI": self.sni.strip(),
            "LINUX_ALLOW_LAN": yes(self.allow_lan),
            "LINUX_SYSTEM_PROXY": yes(self.system_proxy),
            "LINUX_ROUTE_ALL": yes(self.route_all),
            "LINUX_DNS": self.dns_server.strip(),
        })
        return d

    def to_tost(self):
        lines = (base64.b64encode(f"{k}={v}".encode()).decode() for k, v in self.to_tost_dict().items())
        return ("\r\n".join(lines) + "\r\n").encode()

    @classmethod
    def from_tost(cls, data, name):
        raw = {}
        for line in data.decode("ascii", "replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                key, _, value = base64.b64decode(line).decode("utf-8").partition("=")
            except ValueError as e:
                raise ValueError(f"Not a valid .tost profile ({e})") from None
            raw[key] = value.strip()
        if "SSH_HOST" not in raw:
            raise ValueError("Not a valid .tost profile (no SSH_HOST)")

        def num(key, default):
            try:
                return int(raw.pop(key, default))
            except ValueError:
                return default

        yes = lambda key, default: raw.pop(key, "Yes" if default else "No").lower() == "yes"
        p = cls(
            name=name,
            ssh_host=raw.pop("SSH_HOST", ""),
            ssh_port=num("SSH_PORT", 443),
            username=raw.pop("SSH_LOGIN", ""),
            password=raw.pop("SSH_PASS", ""),
            sni=raw.pop("SNI", ""),
            tls_version=_TLS_FROM_TOST.get(raw.pop("SSL_PROTOCOL", "SSLv23").lower(), "auto"),
            socks_port=num("SOCKS_PORT", 1080),
            listen_port=num("LISTEN", 8088),
            ssh_enabled=yes("SSH_A", True),
            auto_reconnect=yes("SSH_R", True),
            allow_lan=yes("LINUX_ALLOW_LAN", False),
            system_proxy=yes("LINUX_SYSTEM_PROXY", False),
            route_all=yes("LINUX_ROUTE_ALL", False),
            dns_server=raw.pop("LINUX_DNS", "1.1.1.1") or "1.1.1.1",
        )
        p.extra = raw
        return p

    @classmethod
    def load(cls, path):
        path = Path(path)
        return cls.from_tost(path.read_bytes(), path.stem)


def _write_private(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


class ProfileStore:
    """Profiles live in ~/.config/cloaktunnel/profiles/<name>.tost (mode 0600)."""

    def __init__(self, directory=PROFILES_DIR):
        self.dir = Path(directory)

    def path(self, name):
        return self.dir / f"{name}.tost"

    def names(self):
        if not self.dir.is_dir():
            return []
        return sorted((p.stem for p in self.dir.glob("*.tost")), key=str.lower)

    def load(self, name):
        return Profile.load(self.path(name))

    def save(self, profile):
        _write_private(self.path(profile.name), profile.to_tost())

    def delete(self, name):
        self.path(name).unlink(missing_ok=True)

    def rename(self, old, new):
        new = self.unique_name(new, ignore=old)
        os.replace(self.path(old), self.path(new))
        return new

    def unique_name(self, wanted, ignore=None):
        base = re.sub(r'[/\\\x00-\x1f:*?"<>|]', "_", wanted).strip(" .") or "Profile"  # Windows-safe
        existing = {n.lower() for n in self.names()} - {(ignore or "").lower()}
        name, i = base, 2
        while name.lower() in existing:
            name, i = f"{base} ({i})", i + 1
        return name

    def import_file(self, path):
        p = Profile.load(path)
        p.name = self.unique_name(p.name)
        self.save(p)
        return p

    def ensure_default(self):
        if not self.names():
            self.save(Profile())
        return self.names()


class Settings:
    """Small JSON file for app state (last profile, system-proxy backup)."""

    def __init__(self, path=SETTINGS_FILE):
        self.path = Path(path)
        try:
            self.data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        if value is None:
            self.data.pop(key, None)
        else:
            self.data[key] = value
        _write_private(self.path, json.dumps(self.data, indent=2).encode())


PROFILE_FIELDS = [f.name for f in fields(Profile) if f.name not in ("name", "extra")]
