"""Point GNOME's system proxy at the tunnel while connected, then restore it.

This is the Linux counterpart of the Windows app's "add SOCKS to IE" feature.
The previous settings are saved to settings.json first, so they can be
restored even after a crash (see ``restore_stale``).
"""

from gi.repository import Gio

SCHEMA = "org.gnome.system.proxy"
_SUBS = ("http", "https", "ftp", "socks")


def available():
    source = Gio.SettingsSchemaSource.get_default()
    return bool(source and source.lookup(SCHEMA, True))


def _settings():
    return Gio.Settings.new(SCHEMA), {s: Gio.Settings.new(f"{SCHEMA}.{s}") for s in _SUBS}


def snapshot():
    root, subs = _settings()
    snap = {"mode": root.get_string("mode")}
    for name, s in subs.items():
        snap[name] = [s.get_string("host"), s.get_int("port")]
    return snap


def apply(port, host="127.0.0.1"):
    root, subs = _settings()
    for name, s in subs.items():
        if name == "socks":
            s.set_string("host", host)
            s.set_int("port", int(port))
        else:  # don't let stale HTTP proxy values become active alongside ours
            s.set_string("host", "")
    root.set_string("mode", "manual")
    Gio.Settings.sync()


def restore(snap):
    root, subs = _settings()
    for name, s in subs.items():
        if name in snap:
            host, port = snap[name]
            s.set_string("host", host)
            s.set_int("port", int(port))
    root.set_string("mode", snap.get("mode", "none"))
    Gio.Settings.sync()


class SystemProxy:
    def __init__(self, settings):
        self.settings = settings  # profile.Settings, holds the backup

    @property
    def active(self):
        return self.settings.get("proxy_backup") is not None

    def enable(self, port):
        if not available():
            return False
        if not self.active:
            self.settings.set("proxy_backup", snapshot())
        apply(port)
        return True

    def disable(self):
        backup = self.settings.get("proxy_backup")
        if backup is None or not available():
            return False
        restore(backup)
        self.settings.set("proxy_backup", None)
        return True

    restore_stale = disable
