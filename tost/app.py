"""GTK 4 / libadwaita user interface."""

import signal
import threading
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from . import APP_ID, APP_NAME, VERSION, routeall, sysproxy  # noqa: E402
from .profile import Profile, ProfileStore, Settings  # noqa: E402
from .tunnel import (ACTIVE_STATES, CONNECTED, CONNECTING, FAILED, LISTENING,  # noqa: E402
                     RECONNECTING, STARTING, STOPPED, TunnelEngine, forget_host_key)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
LOG_FILE = Path(GLib.get_user_state_dir()) / "tcp-over-ssl-tunnel" / "tunnel.log"

TLS_CHOICES = [("auto", "Automatic"), ("tls1.3", "TLS 1.3"), ("tls1.2", "TLS 1.2"),
               ("tls1.1", "TLS 1.1 (legacy)"), ("tls1.0", "TLS 1.0 (legacy)")]

STATE_UI = {
    STOPPED: ("network-vpn-disabled-symbolic", "Disconnected", ""),
    STARTING: ("network-vpn-acquiring-symbolic", "Starting…", "busy"),
    CONNECTING: ("network-vpn-acquiring-symbolic", "Connecting…", "busy"),
    CONNECTED: ("network-vpn-symbolic", "Connected", "ok"),
    RECONNECTING: ("network-vpn-acquiring-symbolic", "Reconnecting…", "warn"),
    LISTENING: ("network-wired-symbolic", "Forwarder running", "ok"),
    FAILED: ("dialog-error-symbolic", "Connection failed", "error"),
}

CSS = """
.status-card { padding: 28px 18px 22px 18px; }
.status-badge { min-width: 92px; min-height: 92px; border-radius: 999px;
                background: alpha(currentColor, 0.08); color: alpha(currentColor, 0.55);
                transition: background 250ms ease, color 250ms ease; }
.status-badge.ok    { background: var(--success-bg-color); color: var(--success-fg-color); }
.status-badge.busy  { background: var(--accent-bg-color);  color: var(--accent-fg-color); }
.status-badge.warn  { background: var(--warning-bg-color); color: var(--warning-fg-color); }
.status-badge.error { background: var(--error-bg-color);   color: var(--error-fg-color); }
.status-badge.busy image, .status-badge.warn image { animation: tost-pulse 0.9s ease-in-out infinite alternate; }
@keyframes tost-pulse { from { opacity: 1; } to { opacity: 0.35; } }
.stat { font-feature-settings: "tnum"; }
.stat-value { font-weight: 700; font-feature-settings: "tnum"; }
.connect-button { min-width: 220px; min-height: 46px; font-size: 1.1em; font-weight: 700; }
.log-view { font-family: monospace; font-size: 0.92em; }
"""


def human_rate(bps):
    for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
        if bps < 1024 or unit == "GB/s":
            return f"{bps:.0f} {unit}" if unit == "B/s" else f"{bps:.1f} {unit}"
        bps /= 1024


def human_bytes(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def human_duration(s):
    s = int(s)
    h, m = divmod(s // 60, 60)
    return f"{h}:{m:02d}:{s % 60:02d}" if h else f"{m:02d}:{s % 60:02d}"


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title=APP_NAME, default_width=500, default_height=860)
        self.set_size_request(360, 560)
        self.store = ProfileStore()
        self.settings = Settings()
        self.proxy = sysproxy.SystemProxy(self.settings)
        self.engine = None
        self.state = STOPPED
        self._loading = False
        self._save_source = 0
        self._last_stats = None
        self._rates = (0.0, 0.0)
        self._totals = (0, 0)
        self._quit_after_stop = False
        self.route_state = "off"
        self._state_detail = ""

        if self.proxy.active and self.proxy.restore_stale():
            GLib.idle_add(self.toast, "Restored your previous system proxy settings")

        names = self.store.ensure_default()
        last = self.settings.get("last_profile")
        self.profile = self._safe_load(last if last in names else names[0])

        self._build_actions()
        self._build_ui()
        self._refresh_profiles(select=self.profile.name)
        self._apply_profile(self.profile)
        self._render_state(STOPPED, "")
        self.banner.set_revealed(routeall.leftover_rules())
        GLib.timeout_add_seconds(1, self._tick)
        self.connect("close-request", self._on_close_request)

    # ------------------------------------------------------------ building

    def _build_actions(self):
        for name, cb in [
            ("toggle-connection", self._on_connect_clicked),
            ("profile-new", self._profile_new),
            ("profile-duplicate", self._profile_duplicate),
            ("profile-rename", self._profile_rename),
            ("profile-delete", self._profile_delete),
            ("profile-import", self._profile_import),
            ("profile-export", self._profile_export),
            ("forget-host-key", self._forget_host_key),
            ("about", self._about),
        ]:
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _a, _p, cb=cb: cb())
            self.add_action(action)

    def _build_ui(self):
        provider = Gtk.CssProvider()
        provider.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        self.toasts = Adw.ToastOverlay()
        self.set_content(self.toasts)
        toolbar = Adw.ToolbarView()
        self.toasts.set_child(toolbar)

        header = Adw.HeaderBar()
        toolbar.add_top_bar(header)
        self.banner = Adw.Banner(
            title="Traffic routing from an earlier session is still active, so the internet may not work",
            button_label="Restore Network")
        self.banner.connect("button-clicked", self._restore_network)
        toolbar.add_top_bar(self.banner)
        self.stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=self._main_menu(),
                                       primary=True, tooltip_text="Main Menu"))
        toolbar.set_content(self.stack)

        self.stack.add_titled_with_icon(self._build_tunnel_page(), "tunnel", "Tunnel",
                                        "network-vpn-symbolic")
        self.log_page = self.stack.add_titled_with_icon(self._build_log_page(), "log", "Log",
                                                        "utilities-terminal-symbolic")
        self.stack.connect("notify::visible-child-name", self._on_page_changed)

    def _main_menu(self):
        menu = Gio.Menu()
        profiles = Gio.Menu()
        profiles.append("New Profile", "win.profile-new")
        profiles.append("Duplicate Profile", "win.profile-duplicate")
        profiles.append("Rename Profile…", "win.profile-rename")
        profiles.append("Delete Profile…", "win.profile-delete")
        menu.append_section(None, profiles)
        files = Gio.Menu()
        files.append("Import .tost Profile…", "win.profile-import")
        files.append("Export .tost Profile…", "win.profile-export")
        menu.append_section(None, files)
        other = Gio.Menu()
        other.append("Forget Server Key", "win.forget-host-key")
        other.append("About TCP over SSL Tunnel", "win.about")
        menu.append_section(None, other)
        return menu

    def _build_tunnel_page(self):
        page = Adw.PreferencesPage()

        # Status card
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                       css_classes=["card", "status-card"])
        self.badge = Gtk.Box(halign=Gtk.Align.CENTER, css_classes=["status-badge"], margin_bottom=10)
        self.badge_icon = Gtk.Image(pixel_size=44, hexpand=True, vexpand=True,
                                    halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.badge.append(self.badge_icon)
        card.append(self.badge)
        self.status_title = Gtk.Label(css_classes=["title-1"])
        card.append(self.status_title)
        detail_box = Gtk.Box(halign=Gtk.Align.CENTER, spacing=4)
        self.status_detail = Gtk.Label(css_classes=["dim-label"], wrap=True, justify=Gtk.Justification.CENTER,
                                       wrap_mode=Pango.WrapMode.WORD_CHAR)
        self.copy_btn = Gtk.Button(icon_name="edit-copy-symbolic", css_classes=["flat", "circular"],
                                   tooltip_text="Copy proxy address", valign=Gtk.Align.CENTER)
        self.copy_btn.connect("clicked", self._copy_proxy)
        detail_box.append(self.status_detail)
        detail_box.append(self.copy_btn)
        card.append(detail_box)

        self.stats_box = Gtk.Box(halign=Gtk.Align.CENTER, spacing=22, margin_top=8)
        self.stat_time = self._stat("alarm-symbolic", "Uptime")
        self.stat_up = self._stat("go-up-symbolic", "Upload")
        self.stat_down = self._stat("go-down-symbolic", "Download")
        card.append(self.stats_box)

        self.connect_btn = Gtk.Button(halign=Gtk.Align.CENTER, margin_top=16,
                                      css_classes=["pill", "connect-button"])
        self.connect_btn.connect("clicked", lambda *_: self._on_connect_clicked())
        card.append(self.connect_btn)
        status_group = Adw.PreferencesGroup()
        status_group.add(card)
        page.add(status_group)

        # Profile picker
        self.profile_group = Adw.PreferencesGroup()
        self.profile_row = Adw.ComboRow(title="Profile", subtitle="Saved automatically")
        self.profile_row.add_prefix(Gtk.Image(icon_name="document-properties-symbolic"))
        self.profile_row.connect("notify::selected", self._on_profile_selected)
        self.profile_group.add(self.profile_row)
        page.add(self.profile_group)

        # Server
        self.server_group = Adw.PreferencesGroup(title="SSH Server",
                                                 description="The SSL/TLS-wrapped SSH server from your provider")
        self.host_row = Adw.EntryRow(title="Host")
        self.port_row = Adw.SpinRow.new_with_range(1, 65535, 1)
        self.port_row.set_title("Port")
        self.user_row = Adw.EntryRow(title="Username")
        self.pass_row = Adw.PasswordEntryRow(title="Password")
        for row in (self.host_row, self.port_row, self.user_row, self.pass_row):
            self.server_group.add(row)
        page.add(self.server_group)

        # TLS
        self.tls_group = Adw.PreferencesGroup(
            title="TLS", description="SNI is the server name sent in the TLS handshake, e.g. zoom.us")
        self.sni_row = Adw.EntryRow(title="SNI host")
        self.tls_row = Adw.ComboRow(title="TLS version",
                                    model=Gtk.StringList.new([label for _, label in TLS_CHOICES]))
        self.tls_group.add(self.sni_row)
        self.tls_group.add(self.tls_row)
        page.add(self.tls_group)

        # Proxy
        self.proxy_group = Adw.PreferencesGroup(title="Traffic")
        self.route_row = Adw.SwitchRow(
            title="Route all traffic (VPN mode)",
            subtitle="Every app goes through the tunnel. UDP (calls, games) and IPv6 are blocked. "
                     "Asks for your password when connecting.")
        self.route_row.add_prefix(Gtk.Image(icon_name="network-vpn-symbolic"))
        self.socks_row = Adw.SpinRow.new_with_range(1, 65535, 1)
        self.socks_row.set_title("SOCKS5 port")
        self.reconnect_row = Adw.SwitchRow(title="Reconnect automatically",
                                           subtitle="Restart the tunnel when the connection drops")
        self.sysproxy_row = Adw.SwitchRow(title="Use as system proxy",
                                          subtitle="Route GNOME apps and browsers through the tunnel while connected")
        self.sysproxy_row.set_visible(sysproxy.available())
        self.lan_row = Adw.SwitchRow(title="Share with local network",
                                     subtitle="Let other devices on your Wi-Fi use this SOCKS proxy")
        advanced = Adw.ExpanderRow(title="Advanced")
        self.listen_row = Adw.SpinRow.new_with_range(1, 65535, 1)
        self.listen_row.set_title("TLS forwarder port")
        self.listen_row.set_subtitle("Local port between SSH and the TLS connection")
        self.ssh_row = Adw.SwitchRow(title="Run SSH client",
                                     subtitle="Turn off to use only the TLS forwarder with another SSH app")
        self.dns_row = Adw.EntryRow(title="DNS server for VPN mode (IPv4)")
        advanced.add_row(self.dns_row)
        advanced.add_row(self.listen_row)
        advanced.add_row(self.ssh_row)
        for row in (self.route_row, self.socks_row, self.reconnect_row, self.sysproxy_row, self.lan_row,
                    advanced):
            self.proxy_group.add(row)
        page.add(self.proxy_group)

        for row in (self.host_row, self.user_row, self.pass_row, self.sni_row, self.dns_row):
            row.connect("changed", self._on_field_changed)
        for row in (self.port_row, self.socks_row, self.listen_row):
            row.connect("notify::value", self._on_field_changed)
        for row in (self.route_row, self.reconnect_row, self.sysproxy_row, self.lan_row, self.ssh_row):
            row.connect("notify::active", self._on_field_changed)
        self.tls_row.connect("notify::selected", self._on_field_changed)
        return page

    def _stat(self, icon, tooltip):
        box = Gtk.Box(spacing=6, css_classes=["stat"], tooltip_text=tooltip)
        box.append(Gtk.Image(icon_name=icon, css_classes=["dim-label"]))
        value = Gtk.Label(label="–", css_classes=["stat-value"])
        box.append(value)
        self.stats_box.append(box)
        return value

    def _build_log_page(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.log_view = Gtk.TextView(editable=False, cursor_visible=False, monospace=True,
                                     wrap_mode=Gtk.WrapMode.WORD_CHAR, css_classes=["log-view"],
                                     top_margin=12, bottom_margin=12, left_margin=14, right_margin=14)
        self.log_buf = self.log_view.get_buffer()
        for tag, color in (("error", "#e01b24"), ("warn", "#c88800"), ("ok", "#26a269")):
            self.log_buf.create_tag(tag, foreground=color)
        self.log_buf.create_tag("time", foreground="#888888")
        self._log_end = self.log_buf.create_mark("end", self.log_buf.get_end_iter(), False)
        scroller = Gtk.ScrolledWindow(vexpand=True, child=self.log_view)
        box.append(scroller)
        bar = Gtk.ActionBar()
        copy = Gtk.Button(label="Copy All")
        copy.connect("clicked", lambda *_: self._set_clipboard(self._log_text(), "Log copied"))
        clear = Gtk.Button(label="Clear")
        clear.connect("clicked", lambda *_: self.log_buf.set_text(""))
        bar.pack_start(copy)
        bar.pack_end(clear)
        box.append(bar)
        return box

    # ------------------------------------------------------------ profiles

    def _safe_load(self, name):
        try:
            return self.store.load(name)
        except (OSError, ValueError) as e:
            GLib.idle_add(self.toast, f"Could not load “{name}”: {e}")
            return Profile(name=name)

    def _refresh_profiles(self, select=None):
        self._loading = True
        names = self.store.names()
        # Only replace the model when the list changed: swapping it while the
        # combo row is handling a selection frees objects GTK still uses.
        if names != getattr(self, "_profile_names", None):
            self._profile_names = names
            self.profile_row.set_model(Gtk.StringList.new(names))
        if select in names and self.profile_row.get_selected() != names.index(select):
            self.profile_row.set_selected(names.index(select))
        self._loading = False

    def _on_profile_selected(self, *_):
        if self._loading:
            return
        idx = self.profile_row.get_selected()
        if idx == Gtk.INVALID_LIST_POSITION or idx >= len(self._profile_names):
            return
        name = self._profile_names[idx]
        if name != self.profile.name:
            GLib.idle_add(self._switch_to_name, name)  # leave the signal handler first

    def _switch_to_name(self, name):
        if name != self.profile.name:
            self._save_now()
            self._switch_to(self._safe_load(name))
        return GLib.SOURCE_REMOVE

    def _switch_to(self, profile):
        self.profile = profile
        self.settings.set("last_profile", profile.name)
        self._apply_profile(profile)
        self._refresh_profiles(select=profile.name)
        if self.state not in ACTIVE_STATES:
            self._render_state(STOPPED, "")

    def _apply_profile(self, p):
        self._loading = True
        self.host_row.set_text(p.ssh_host)
        self.port_row.set_value(p.ssh_port)
        self.user_row.set_text(p.username)
        self.pass_row.set_text(p.password)
        self.sni_row.set_text(p.sni)
        keys = [k for k, _ in TLS_CHOICES]
        self.tls_row.set_selected(keys.index(p.tls_version) if p.tls_version in keys else 0)
        self.socks_row.set_value(p.socks_port)
        self.listen_row.set_value(p.listen_port)
        self.reconnect_row.set_active(p.auto_reconnect)
        self.sysproxy_row.set_active(p.system_proxy)
        self.lan_row.set_active(p.allow_lan)
        self.ssh_row.set_active(p.ssh_enabled)
        self.route_row.set_active(p.route_all)
        self.dns_row.set_text(p.dns_server)
        self._loading = False
        self._clear_errors()
        self._update_socks_subtitle()
        self._update_route_dependents()

    def _read_fields(self):
        p = self.profile.copy()
        p.ssh_host = self.host_row.get_text().strip()
        p.ssh_port = int(self.port_row.get_value())
        p.username = self.user_row.get_text().strip()
        p.password = self.pass_row.get_text()
        p.sni = self.sni_row.get_text().strip()
        p.tls_version = TLS_CHOICES[self.tls_row.get_selected()][0]
        p.socks_port = int(self.socks_row.get_value())
        p.listen_port = int(self.listen_row.get_value())
        p.auto_reconnect = self.reconnect_row.get_active()
        p.system_proxy = self.sysproxy_row.get_active()
        p.allow_lan = self.lan_row.get_active()
        p.ssh_enabled = self.ssh_row.get_active()
        p.route_all = self.route_row.get_active()
        p.dns_server = self.dns_row.get_text().strip()
        return p

    def _update_route_dependents(self):
        # With everything routed, the system proxy setting is redundant.
        self.sysproxy_row.set_sensitive(not self.route_row.get_active())

    def _on_field_changed(self, row, *_):
        if self._loading:
            return
        row.remove_css_class("error")
        self._update_socks_subtitle()
        self._update_route_dependents()
        if self._save_source:
            GLib.source_remove(self._save_source)
        self._save_source = GLib.timeout_add(500, self._save_now)
        if self.state not in ACTIVE_STATES:
            self._render_state(STOPPED, "")

    def _save_now(self):
        if self._save_source:
            GLib.source_remove(self._save_source)
            self._save_source = 0
        self.profile = self._read_fields()
        try:
            self.store.save(self.profile)
        except OSError as e:
            self.toast(f"Could not save profile: {e.strerror}")
        return GLib.SOURCE_REMOVE

    def _update_socks_subtitle(self):
        self.socks_row.set_subtitle(f"Set your browser's SOCKS5 proxy to 127.0.0.1:{int(self.socks_row.get_value())}")

    def _profile_new(self):
        self._save_now()
        p = Profile(name=self.store.unique_name("New Profile"))
        self.store.save(p)
        self._switch_to(p)
        self.toast(f"Created “{p.name}”")

    def _profile_duplicate(self):
        self._save_now()
        p = self.profile.copy(name=self.store.unique_name(f"{self.profile.name} copy"))
        self.store.save(p)
        self._switch_to(p)
        self.toast(f"Created “{p.name}”")

    def _profile_rename(self):
        entry = Gtk.Entry(text=self.profile.name, activates_default=True)
        dialog = Adw.AlertDialog(heading="Rename Profile", extra_child=entry)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("rename", "Rename")
        dialog.set_response_appearance("rename", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("rename")
        dialog.set_close_response("cancel")

        def on_response(_d, response):
            new = entry.get_text().strip()
            if response != "rename" or not new or new == self.profile.name:
                return
            self._save_now()
            new = self.store.rename(self.profile.name, new)
            self._switch_to(self.profile.copy(name=new))
            self.toast(f"Renamed to “{new}”")

        dialog.connect("response", on_response)
        dialog.present(self)

    def _profile_delete(self):
        dialog = Adw.AlertDialog(heading=f"Delete “{self.profile.name}”?",
                                 body="This profile and its saved password will be removed.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("delete", "Delete")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response("cancel")

        def on_response(_d, response):
            if response != "delete":
                return
            if self._save_source:
                GLib.source_remove(self._save_source)
                self._save_source = 0
            self.store.delete(self.profile.name)
            names = self.store.ensure_default()
            self._switch_to(self._safe_load(names[0]))

        dialog.connect("response", on_response)
        dialog.present(self)

    def _tost_filters(self):
        filters = Gio.ListStore.new(Gtk.FileFilter)
        f = Gtk.FileFilter(name="Tunnel profiles (*.tost)")
        f.add_pattern("*.tost")
        filters.append(f)
        return filters

    def _profile_import(self):
        dialog = Gtk.FileDialog(title="Import .tost Profiles", filters=self._tost_filters())

        def done(d, result):
            try:
                files = d.open_multiple_finish(result)
            except GLib.Error:
                return
            self.import_paths([f.get_path() for f in files])

        dialog.open_multiple(self, None, done)

    def import_paths(self, paths):
        imported = []
        for path in paths:
            try:
                imported.append(self.store.import_file(path))
            except (OSError, ValueError) as e:
                self.toast(f"{Path(path).name}: {e}")
        if imported:
            self._save_now()
            self._switch_to(imported[-1])
            self.toast(f"Imported {', '.join(p.name for p in imported)}")

    def _profile_export(self):
        self._save_now()
        dialog = Gtk.FileDialog(title="Export Profile", filters=self._tost_filters(),
                                initial_name=f"{self.profile.name}.tost")

        def done(d, result):
            try:
                path = d.save_finish(result).get_path()
            except GLib.Error:
                return
            try:
                Path(path).write_bytes(self.profile.to_tost())
                self.toast(f"Exported to {Path(path).name} (includes the password)")
            except OSError as e:
                self.toast(f"Export failed: {e.strerror}")

        dialog.save(self, None, done)

    def _forget_host_key(self):
        p = self._read_fields()
        if forget_host_key(p):
            self.toast(f"Forgot the saved key for {p.ssh_host}:{p.ssh_port}")
        else:
            self.toast("No saved key for this server")

    def _about(self):
        about = Adw.AboutDialog(
            application_name=APP_NAME, application_icon=APP_ID, version=VERSION,
            comments="SSH over TLS with a custom SNI, exposed as a local SOCKS5 proxy.\n"
                     "A Linux rewrite of TCP Over SSL Tunnel 2.0.0 for Windows, "
                     "compatible with its .tost profiles.",
            license_type=Gtk.License.MIT_X11)
        about.present(self)

    # ------------------------------------------------------------ connection

    def _on_connect_clicked(self):
        if self.engine and self.engine.running:
            self.engine.stop(wait=False)
            self.connect_btn.set_sensitive(False)
            return
        self._save_now()
        p = self.profile
        problems = p.validate()
        if problems:
            rows = {"ssh_host": self.host_row, "ssh_port": self.port_row, "username": self.user_row,
                    "password": self.pass_row, "sni": self.sni_row, "socks_port": self.socks_row,
                    "listen_port": self.listen_row, "route_all": self.route_row,
                    "dns_server": self.dns_row}
            for field, _ in problems:
                rows[field].add_css_class("error")
            self.toast(problems[0][1])
            self.stack.set_visible_child_name("tunnel")
            return
        self._last_stats = None
        self._rates = (0.0, 0.0)
        self._totals = (0, 0)
        self.route_state = "off"
        self._log("—" * 3 + f" {p.name}: {p.ssh_host}:{p.ssh_port}, SNI {p.clean_sni()} " + "—" * 3)
        self.engine = TunnelEngine(p, lambda kind, data: GLib.idle_add(self._on_engine_event, kind, data))
        self.engine.start()

    def _on_engine_event(self, kind, data):
        if kind == "log":
            self._log(data["msg"], data["level"])
        elif kind == "state":
            level = {FAILED: "error", RECONNECTING: "warn", CONNECTED: "ok"}.get(data["state"], "info")
            self._log(f"State: {data['state']}" + (f" — {data['detail']}" if data["detail"] else ""), level)
            self._on_state(data["state"], data["detail"])
        elif kind == "route":
            self._log(f"VPN mode: {data['state']}" + (f" — {data['detail']}" if data["detail"] else ""))
            self.route_state = data["state"]
            if self.route_state == "failed":
                self.toast(f"Could not route all traffic: {data['detail']}")
            self._render_state(self.state, self._state_detail)
        elif kind == "stats":
            now = time.monotonic()
            if self._last_stats:
                t, up, down = self._last_stats
                dt = max(now - t, 0.001)
                self._rates = ((data["up"] - up) / dt, (data["down"] - down) / dt)
            self._last_stats = (now, data["up"], data["down"])
            self._totals = (data["up"], data["down"])
            self._update_stats()
        return GLib.SOURCE_REMOVE

    def _on_state(self, state, detail):
        prev, self.state = self.state, state
        self._state_detail = detail
        p = self.engine.p if self.engine else self.profile
        if state == CONNECTED and p.system_proxy and not p.route_all and not self.proxy.active:
            if self.proxy.enable(p.socks_port):
                self._log("System proxy set to SOCKS 127.0.0.1:%d" % p.socks_port, "ok")
        if state in (STOPPED, FAILED) and self.proxy.active:
            self.proxy.disable()
            self._log("System proxy restored")
        if state == CONNECTED and prev != CONNECTED and not self.is_visible():
            self._notify("Tunnel connected", detail)
        if state in (RECONNECTING, FAILED) and not self.is_visible():
            self._notify("Tunnel disconnected", detail)
        self._render_state(state, detail)
        if state not in ACTIVE_STATES and self._quit_after_stop:
            self.get_application().quit()

    def _render_state(self, state, detail):
        icon, title, style = STATE_UI[state]
        self.badge_icon.set_from_icon_name(icon)
        for cls in ("ok", "busy", "warn", "error"):
            self.badge.remove_css_class(cls)
        if style:
            self.badge.add_css_class(style)
        if state == STOPPED:
            p = self._read_fields()
            detail = (f"Ready to connect to {p.ssh_host}" if p.ssh_host
                      else "Enter your server details below")
        elif state == CONNECTED and self.route_state == "active":
            title, detail = "Connected · VPN mode", "All apps go through the tunnel"
        elif state == CONNECTED and self.route_state == "waiting":
            detail = "Waiting for administrator permission to route all traffic…"
        elif state == RECONNECTING and self.route_state == "active":
            detail = f"{detail} · apps are blocked until it's back"
        self.status_title.set_label(title)
        self.status_detail.set_label(detail or "")
        connected = state in (CONNECTED, LISTENING)
        self.copy_btn.set_visible(state == CONNECTED)
        self.stats_box.set_visible(connected or state == RECONNECTING)

        running = state in ACTIVE_STATES
        self.connect_btn.set_sensitive(True)
        for cls in ("suggested-action", "destructive-action"):
            self.connect_btn.remove_css_class(cls)
        if running:
            self.connect_btn.set_label("Cancel" if state in (STARTING, CONNECTING) else "Disconnect")
            self.connect_btn.add_css_class("destructive-action")
        else:
            self.connect_btn.set_label("Retry" if state == FAILED else "Connect")
            self.connect_btn.add_css_class("suggested-action")
        for group in (self.profile_group, self.server_group, self.tls_group, self.proxy_group):
            group.set_sensitive(not running)
        for name in ("profile-new", "profile-duplicate", "profile-rename", "profile-delete",
                     "profile-import"):
            self.lookup_action(name).set_enabled(not running)
        self._update_stats()

    def _tick(self):
        self._update_stats()
        return GLib.SOURCE_CONTINUE

    def _update_stats(self):
        since = self.engine.connected_since if self.engine else None
        self.stat_time.set_label(human_duration(time.monotonic() - since) if since else "–")
        up, down = self._rates
        self.stat_up.set_label(human_rate(max(up, 0)))
        self.stat_down.set_label(human_rate(max(down, 0)))
        self.stat_up.get_parent().set_tooltip_text(f"Upload · {human_bytes(self._totals[0])} total")
        self.stat_down.get_parent().set_tooltip_text(f"Download · {human_bytes(self._totals[1])} total")

    def _copy_proxy(self, *_):
        port = self.engine.p.socks_port if self.engine else self.profile.socks_port
        self._set_clipboard(f"socks5://127.0.0.1:{port}", "Proxy address copied")

    # ------------------------------------------------------------ log

    def _log(self, msg, level="info"):
        try:
            if LOG_FILE.exists() and LOG_FILE.stat().st_size > 1_000_000:
                LOG_FILE.replace(LOG_FILE.with_suffix(".log.1"))
            LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            with LOG_FILE.open("a") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{level}] {msg}\n")
        except OSError:
            pass
        buf = self.log_buf
        end = buf.get_end_iter()
        buf.insert_with_tags_by_name(end, time.strftime("%H:%M:%S  "), "time")
        if level in ("error", "warn", "ok"):
            buf.insert_with_tags_by_name(buf.get_end_iter(), msg + "\n", level)
        else:
            buf.insert(buf.get_end_iter(), msg + "\n")
        if buf.get_line_count() > 4000:
            buf.delete(buf.get_start_iter(), buf.get_iter_at_line(1000)[1])
        self.log_view.scroll_mark_onscreen(self._log_end)
        if level == "error" and self.stack.get_visible_child_name() != "log":
            self.log_page.set_needs_attention(True)

    def _log_text(self):
        return self.log_buf.get_text(self.log_buf.get_start_iter(), self.log_buf.get_end_iter(), False)

    def _on_page_changed(self, *_):
        if self.stack.get_visible_child_name() == "log":
            self.log_page.set_needs_attention(False)

    # ------------------------------------------------------------ helpers

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=3))
        return GLib.SOURCE_REMOVE

    def _set_clipboard(self, text, message):
        self.get_clipboard().set_content(Gdk.ContentProvider.new_for_value(text))
        self.toast(message)

    def _clear_errors(self):
        for row in (self.host_row, self.port_row, self.user_row, self.pass_row, self.sni_row,
                    self.socks_row, self.listen_row, self.route_row, self.dns_row):
            row.remove_css_class("error")

    def _restore_network(self, *_):
        self.banner.set_sensitive(False)

        def work():
            ok = routeall.restore_network()
            GLib.idle_add(done, ok)

        def done(ok):
            self.banner.set_sensitive(True)
            if ok:
                self.banner.set_revealed(False)
                self.toast("Network routing restored")
            else:
                self.toast("Could not restore: administrator permission was not granted")
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    def _notify(self, title, body):
        n = Gio.Notification.new(title)
        n.set_body(body or "")
        self.get_application().send_notification("tunnel-state", n)

    # ------------------------------------------------------------ closing

    def _on_close_request(self, *_):
        self._save_now()
        if not (self.engine and self.engine.running):
            return False
        dialog = Adw.AlertDialog(heading="The tunnel is still running",
                                 body="Keep it running in the background, or disconnect and quit? "
                                      "Open the app again from your launcher to bring this window back.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("background", "Run in Background")
        dialog.add_response("quit", "Disconnect & Quit")
        dialog.set_response_appearance("quit", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("background")
        dialog.set_close_response("cancel")

        def on_response(_d, response):
            if response == "background":
                self.set_visible(False)
            elif response == "quit":
                self.shutdown_and_quit()

        dialog.connect("response", on_response)
        dialog.present(self)
        return True

    def shutdown_and_quit(self):
        self._save_now()
        if self.engine and self.engine.running:
            self._quit_after_stop = True
            self.engine.stop(wait=False)
            GLib.timeout_add_seconds(10, lambda: self.get_application().quit())
        else:
            self.get_application().quit()


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_OPEN)
        self.window = None
        GLib.set_application_name(APP_NAME)

    def do_startup(self):
        Adw.Application.do_startup(self)
        icons = DATA_DIR / "icons"
        if icons.is_dir():
            Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(str(icons))
        Gtk.Window.set_default_icon_name(APP_ID)
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self._request_quit())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Control>q"])
        self.set_accels_for_action("win.toggle-connection", ["<Control>Return"])
        for sig in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self._on_signal)

    def do_activate(self):
        if not self.window:
            self.window = Window(self)
        self.window.present()

    def do_open(self, files, _n, _hint):
        self.do_activate()
        self.window.import_paths([f.get_path() for f in files if f.get_path()])

    def _request_quit(self):
        if self.window:
            self.window.shutdown_and_quit()
        else:
            self.quit()

    def _on_signal(self):
        self._request_quit()
        return GLib.SOURCE_REMOVE

    def do_shutdown(self):
        if self.window:
            if self.window.engine:
                self.window.engine.stop(wait=True)
            if self.window.proxy.active:
                self.window.proxy.disable()
        Adw.Application.do_shutdown(self)


def main(argv):
    return App().run(argv)
