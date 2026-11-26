"""Point the Windows system proxy at the tunnel while connected, then restore it.

Windows counterpart of sysproxy.py. It edits the per-user Internet Settings
(the same values as Settings → Network → Proxy), so it needs no administrator
rights, unlike the original app's `reg add` through `runas`. Edge, Chrome and
most WinINet apps follow it; Firefox does when set to "Use system proxy".
The previous values are saved to settings.json first, so they can be
restored even after a crash (see ``restore_stale``).
"""

import ctypes

try:
    import winreg
except ImportError:  # not on Windows
    winreg = None

KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
VALUES = ("ProxyEnable", "ProxyServer", "ProxyOverride", "AutoConfigURL")
BYPASS = "<local>;localhost;127.*;10.*;172.16.*;192.168.*"
_INTERNET_OPTION_SETTINGS_CHANGED = 39
_INTERNET_OPTION_REFRESH = 37


def available():
    return winreg is not None


def _key(write=False):
    access = winreg.KEY_READ | (winreg.KEY_SET_VALUE if write else 0)
    return winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY, 0, access)


def snapshot():
    snap = {}
    with _key() as k:
        for name in VALUES:
            try:
                value, kind = winreg.QueryValueEx(k, name)
                snap[name] = [value, kind]
            except FileNotFoundError:
                snap[name] = None
    return snap


def _notify():
    """Tell running apps the proxy changed (as the Settings app does)."""
    try:
        wininet = ctypes.windll.wininet
        wininet.InternetSetOptionW(None, _INTERNET_OPTION_SETTINGS_CHANGED, None, 0)
        wininet.InternetSetOptionW(None, _INTERNET_OPTION_REFRESH, None, 0)
    except (AttributeError, OSError):
        pass


def apply(port, host="127.0.0.1"):
    with _key(write=True) as k:
        winreg.SetValueEx(k, "ProxyServer", 0, winreg.REG_SZ, f"socks={host}:{int(port)}")
        winreg.SetValueEx(k, "ProxyOverride", 0, winreg.REG_SZ, BYPASS)
        winreg.SetValueEx(k, "ProxyEnable", 0, winreg.REG_DWORD, 1)
        try:  # a PAC script would take priority over our proxy
            winreg.DeleteValue(k, "AutoConfigURL")
        except FileNotFoundError:
            pass
    _notify()


def restore(snap):
    with _key(write=True) as k:
        for name in VALUES:
            saved = snap.get(name)
            if saved is None:
                try:
                    winreg.DeleteValue(k, name)
                except FileNotFoundError:
                    pass
            else:
                winreg.SetValueEx(k, name, 0, saved[1], saved[0])
    _notify()


class SystemProxy:
    """Same interface as sysproxy.SystemProxy."""

    def __init__(self, settings):
        self.settings = settings

    @property
    def active(self):
        return self.settings.get("win_proxy_backup") is not None

    def enable(self, port):
        if not available():
            return False
        if not self.active:
            self.settings.set("win_proxy_backup", snapshot())
        apply(port)
        return True

    def disable(self):
        backup = self.settings.get("win_proxy_backup")
        if backup is None or not available():
            return False
        restore(backup)
        self.settings.set("win_proxy_backup", None)
        return True

    restore_stale = disable
