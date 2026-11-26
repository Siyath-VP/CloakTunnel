"""Qt 6 (PySide6) user interface: the Windows front end.

Mirrors the GTK app (app.py) on top of the same engine and profiles. Adds the
things Windows users expect: a tray icon, single-instance activation, and the
Windows light/dark theme and accent colour.
"""

import os
import sys
import time
from pathlib import Path

from PySide6.QtCore import QByteArray, QEasingCurve, QObject, QRectF, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QIntValidator, QPainter, QPalette, QPixmap, QTextCursor
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (QAbstractButton, QApplication, QComboBox, QFileDialog, QFrame, QHBoxLayout,
                               QInputDialog, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox,
                               QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QStackedWidget,
                               QSystemTrayIcon, QToolButton, QVBoxLayout, QWidget)

from . import APP_ID, APP_NAME, VERSION
from .profile import IS_WINDOWS, LOG_FILE, Profile, ProfileStore, Settings
from .tunnel import (ACTIVE_STATES, CONNECTED, CONNECTING, FAILED, LISTENING, RECONNECTING, STARTING,
                     STOPPED, TunnelEngine, forget_host_key)

BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
ICON_SVG = BASE_DIR / "data" / "icons" / "hicolor" / "scalable" / "apps" / f"{APP_ID}.svg"

TLS_CHOICES = [("auto", "Automatic"), ("tls1.3", "TLS 1.3"), ("tls1.2", "TLS 1.2"),
               ("tls1.1", "TLS 1.1 (legacy)"), ("tls1.0", "TLS 1.0 (legacy)")]

# 24x24 line icons (stroke = currentColor, replaced at render time)
_SVG = {
    "shield-off": '<path d="M12 3l7 3v6c0 4.2-2.9 7.7-7 9-4.1-1.3-7-4.8-7-9V6z"/><path d="M4 4l16 16"/>',
    "shield-busy": '<path d="M12 3l7 3v6c0 4.2-2.9 7.7-7 9-4.1-1.3-7-4.8-7-9V6z"/>'
                   '<path d="M9 12a3 3 0 0 1 5.2-2M15 12a3 3 0 0 1-5.2 2"/><path d="M14.5 7.8v2.4h-2.4M9.5 16.2v-2.4h2.4"/>',
    "shield-ok": '<path d="M12 3l7 3v6c0 4.2-2.9 7.7-7 9-4.1-1.3-7-4.8-7-9V6z"/><path d="M8.5 12.2l2.4 2.4 4.6-4.8"/>',
    "shield-all": '<path d="M12 3l7 3v6c0 4.2-2.9 7.7-7 9-4.1-1.3-7-4.8-7-9V6z"/><circle cx="12" cy="12" r="3.2"/>'
                  '<path d="M8.8 12h6.4M12 8.8c1.3 1.6 1.3 4.8 0 6.4M12 8.8c-1.3 1.6-1.3 4.8 0 6.4"/>',
    "plug": '<path d="M9 3v5M15 3v5M7 8h10v3a5 5 0 0 1-10 0zM12 16v5"/>',
    "alert": '<circle cx="12" cy="12" r="9"/><path d="M12 7.5v5.5M12 16.2v.3"/>',
    "copy": '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h8"/>',
    "menu": '<path d="M4 7h16M4 12h16M4 17h16"/>',
    "up": '<path d="M12 19V5M6 11l6-6 6 6"/>',
    "down": '<path d="M12 5v14M6 13l6 6 6-6"/>',
    "clock": '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
    "eye": '<path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12z"/><circle cx="12" cy="12" r="3"/>',
    "chevron": '<path d="M6 9l6 6 6-6"/>',
    "profile": '<path d="M6 3h8l4 4v14H6z"/><path d="M14 3v4h4M9 12h6M9 16h6"/>',
}


def svg_icon(name, color, size=24, stroke=1.8):
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="{color}" '
           f'stroke-width="{stroke}" stroke-linecap="round" stroke-linejoin="round">{_SVG[name]}</svg>')
    renderer = QSvgRenderer(QByteArray(svg.encode()))
    ratio = QGuiApplication.primaryScreen().devicePixelRatio() if QGuiApplication.primaryScreen() else 1
    pm = QPixmap(int(size * ratio), int(size * ratio))
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    renderer.render(p)
    p.end()
    pm.setDevicePixelRatio(ratio)
    return QIcon(pm)


def app_icon():
    if ICON_SVG.exists():
        return QIcon(str(ICON_SVG))
    return svg_icon("shield-ok", "#5b5bd6", 64)


# ---------------------------------------------------------------- theme

def is_dark():
    forced = os.environ.get("CLOAKTUNNEL_THEME", "").lower()
    if forced in ("dark", "light"):
        return forced == "dark"
    hints = QGuiApplication.styleHints()
    try:
        return hints.colorScheme() == Qt.ColorScheme.Dark
    except AttributeError:
        return QGuiApplication.palette().color(QPalette.Window).lightness() < 128


def tokens():
    pal = QGuiApplication.palette()
    accent = pal.color(QPalette.Accent) if hasattr(QPalette, "Accent") else QColor("#3584e4")
    if not accent.isValid() or accent.saturation() < 40:
        accent = QColor("#3584e4")
    if is_dark():
        return dict(bg="#1f1f22", card="#2b2b30", raised="#35353b", border="#3a3a40", text="#f2f2f4",
                    dim="#a3a3ab", accent=accent.name(), on_accent="#ffffff", ok="#2ec27e", warn="#e5a50a",
                    err="#e66161", err_bg="#4a2124", input="#232327", hover="#3d3d44", track="#55555c")
    return dict(bg="#f6f6f8", card="#ffffff", raised="#f0f0f3", border="#e2e2e7", text="#1d1d21",
                dim="#6a6a73", accent=accent.name(), on_accent="#ffffff", ok="#1f9d5b", warn="#b97f00",
                err="#c01c28", err_bg="#fbe3e4", input="#ffffff", hover="#ececf0", track="#c9c9d0")


def stylesheet(t):
    return f"""
    QWidget {{ color: {t['text']}; font-size: 10pt; }}
    QMainWindow, #page, QScrollArea, #scrollBody {{ background: {t['bg']}; }}
    QScrollArea {{ border: none; }}
    #topbar {{ background: {t['bg']}; border-bottom: 1px solid {t['border']}; }}
    QPushButton#seg {{ background: transparent; border: none; border-radius: 8px; padding: 6px 16px; font-weight: 600; color: {t['dim']}; }}
    QPushButton#seg:checked {{ background: {t['raised']}; color: {t['text']}; }}
    QPushButton#seg:hover:!checked {{ background: {t['hover']}; }}
    QToolButton#menuBtn {{ border: none; border-radius: 8px; padding: 6px; }}
    QToolButton#menuBtn:hover, QToolButton#flat:hover {{ background: {t['hover']}; }}
    QToolButton#menuBtn::menu-indicator {{ image: none; }}
    QToolButton#flat {{ border: none; border-radius: 14px; padding: 4px; }}
    #card, #group {{ background: {t['card']}; border: 1px solid {t['border']}; border-radius: 14px; }}
    #rowSep {{ background: {t['border']}; max-height: 1px; min-height: 1px; border: none; }}
    #groupTitle {{ font-weight: 700; font-size: 10.5pt; }}
    #dim, #rowSub {{ color: {t['dim']}; }}
    #rowSub {{ font-size: 8.8pt; }}
    #statusTitle {{ font-size: 19pt; font-weight: 800; }}
    #statValue {{ font-weight: 700; }}
    #badge {{ border-radius: 46px; background: {t['raised']}; }}
    #badge[tone="ok"] {{ background: {t['ok']}; }}
    #badge[tone="busy"] {{ background: {t['accent']}; }}
    #badge[tone="warn"] {{ background: {t['warn']}; }}
    #badge[tone="error"] {{ background: {t['err']}; }}
    QPushButton#connect {{ border: none; border-radius: 23px; min-height: 46px; min-width: 220px; font-size: 11.5pt;
                           font-weight: 800; background: {t['accent']}; color: {t['on_accent']}; }}
    QPushButton#connect:hover {{ background: {QColor(t['accent']).lighter(112).name()}; }}
    QPushButton#connect[danger="true"] {{ background: {t['err_bg']}; color: {t['err']}; }}
    QPushButton#connect:disabled {{ background: {t['raised']}; color: {t['dim']}; }}
    QLineEdit, QSpinBox, QComboBox {{ background: {t['input']}; border: 1px solid {t['border']}; border-radius: 8px;
                                      padding: 5px 8px; min-height: 22px; selection-background-color: {t['accent']}; }}
    QLineEdit:focus, QSpinBox:focus, QComboBox:focus {{ border: 1px solid {t['accent']}; }}
    QLineEdit[error="true"], QSpinBox[error="true"] {{ border: 1px solid {t['err']}; background: {t['err_bg']}; }}
    QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled {{ color: {t['dim']}; }}
    QComboBox QAbstractItemView {{ background: {t['card']}; border: 1px solid {t['border']}; selection-background-color: {t['accent']}; }}
    QPlainTextEdit {{ background: {t['card']}; border: none; font-family: Consolas, "Cascadia Mono", monospace; font-size: 9.5pt; padding: 10px; }}
    #actionBar {{ background: {t['bg']}; border-top: 1px solid {t['border']}; }}
    QPushButton#plain {{ background: {t['raised']}; border: none; border-radius: 8px; padding: 6px 14px; font-weight: 600; }}
    QPushButton#plain:hover {{ background: {t['hover']}; }}
    QPushButton#advanced {{ background: transparent; border: none; text-align: left; padding: 0; font-weight: 600; }}
    #toast {{ background: {t['text']}; color: {t['bg']}; border-radius: 18px; padding: 9px 18px; font-weight: 600; }}
    #banner {{ background: {t['accent']}; color: {t['on_accent']}; }}
    QMenu {{ background: {t['card']}; border: 1px solid {t['border']}; border-radius: 8px; padding: 4px; }}
    QMenu::item {{ padding: 6px 22px; border-radius: 6px; }}
    QMenu::item:selected {{ background: {t['hover']}; }}
    QMenu::separator {{ height: 1px; background: {t['border']}; margin: 4px 8px; }}
    QScrollBar:vertical {{ background: transparent; width: 10px; }}
    QScrollBar::handle:vertical {{ background: {t['track']}; border-radius: 4px; min-height: 30px; margin: 2px; }}
    QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
    """


# ---------------------------------------------------------------- widgets

class Toggle(QAbstractButton):
    """An iOS/libadwaita-style switch."""

    toggledByUser = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(46, 26)
        self._pos = 0.0
        self._anim = QVariantAnimation(self, duration=140, easingCurve=QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(self._set_pos)
        self.toggled.connect(self._animate)

    def _set_pos(self, v):
        self._pos = v
        self.update()

    def _animate(self, on):
        self._anim.stop()
        self._anim.setStartValue(self._pos)
        self._anim.setEndValue(1.0 if on else 0.0)
        self._anim.start()

    def setChecked(self, on):  # programmatic changes jump without animating
        super().setChecked(on)
        self._anim.stop()
        self._pos = 1.0 if on else 0.0
        self.update()

    def paintEvent(self, _):
        t = tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        track = QColor(t["accent"]) if self.isChecked() else QColor(t["track"])
        if not self.isEnabled():
            track.setAlphaF(0.45)
        p.setPen(Qt.NoPen)
        p.setBrush(track)
        p.drawRoundedRect(QRectF(0, 0, 46, 26), 13, 13)
        p.setBrush(QColor("#ffffff"))
        x = 3 + self._pos * 20
        p.drawEllipse(QRectF(x, 3, 20, 20))


class PortEdit(QLineEdit):
    """A port field. (QSpinBox loses its text when styled with a border and no buttons.)"""

    valueChanged = Signal(int)

    def __init__(self):
        super().__init__(alignment=Qt.AlignRight)
        self.setValidator(QIntValidator(1, 65535, self))
        self.setFixedWidth(96)
        self.textChanged.connect(lambda _: self.valueChanged.emit(self.value()))

    def value(self):
        return int(self.text()) if self.text().isdigit() else 0

    def setValue(self, v):
        self.setText(str(int(v)))


class Row(QWidget):
    """Title (+ subtitle) on the left, a control on the right."""

    def __init__(self, title, control=None, subtitle=None, stacked=False):
        super().__init__()
        lay = QVBoxLayout(self) if stacked else QHBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(6 if stacked else 12)
        text = QVBoxLayout()
        text.setSpacing(1)
        self.title = QLabel(title)
        text.addWidget(self.title)
        self.sub = None
        if subtitle:
            self.sub = QLabel(subtitle, objectName="rowSub", wordWrap=True)
            text.addWidget(self.sub)
        lay.addLayout(text, 1)
        if control is not None:
            lay.addWidget(control, 0 if not stacked else 0)
        self.control = control


class Group(QFrame):
    def __init__(self, rows):
        super().__init__(objectName="group")
        self.lay = QVBoxLayout(self)
        self.lay.setContentsMargins(0, 2, 0, 2)
        self.lay.setSpacing(0)
        for row in rows:
            self.add(row)

    def add(self, row):
        if self.lay.count():
            self.lay.addWidget(QFrame(objectName="rowSep"))
        self.lay.addWidget(row)
        return row


def section(title=None, description=None, body=None):
    box = QVBoxLayout()
    box.setSpacing(4)
    if title:
        box.addWidget(QLabel(title, objectName="groupTitle"))
    if description:
        box.addWidget(QLabel(description, objectName="dim", wordWrap=True))
    if body is not None:
        box.addSpacing(4)
        box.addWidget(body)
    return box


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


STATE_UI = {
    STOPPED: ("shield-off", "Disconnected", ""),
    STARTING: ("shield-busy", "Starting…", "busy"),
    CONNECTING: ("shield-busy", "Connecting…", "busy"),
    CONNECTED: ("shield-ok", "Connected", "ok"),
    RECONNECTING: ("shield-busy", "Reconnecting…", "warn"),
    LISTENING: ("plug", "Forwarder running", "ok"),
    FAILED: ("alert", "Connection failed", "error"),
}


class Bridge(QObject):
    """Carries engine events (from its thread) to the GUI thread."""
    event = Signal(str, object)


# ---------------------------------------------------------------- window

class Window(QMainWindow):
    def __init__(self, app):
        super().__init__()
        self.app = app
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(app_icon())
        self.resize(520, 880)
        self.setMinimumSize(380, 560)
        self.store = ProfileStore()
        self.settings = Settings()
        self.proxy = self._make_proxy()
        self.engine = None
        self.state = STOPPED
        self.route_state = "off"
        self._state_detail = ""
        self._loading = False
        self._last_stats = None
        self._rates = (0.0, 0.0)
        self._totals = (0, 0)
        self._quit_after_stop = False
        self._really_quit = False
        self.tray = None
        self.bridge = Bridge()
        self.bridge.event.connect(self._on_engine_event)
        self._save_timer = QTimer(self, singleShot=True, interval=500, timeout=self._save_now)

        if self.proxy and self.proxy.active and self.proxy.restore_stale():
            QTimer.singleShot(300, lambda: self.toast("Restored your previous system proxy settings"))

        names = self.store.ensure_default()
        last = self.settings.get("last_profile")
        self.profile = self._safe_load(last if last in names else names[0])

        self._build()
        self._refresh_profiles(select=self.profile.name)
        self._apply_profile(self.profile)
        self._render_state(STOPPED, "")
        self._build_tray()
        QTimer(self, interval=1000, timeout=self._update_stats).start()
        QGuiApplication.styleHints().colorSchemeChanged.connect(self._retheme)

    @staticmethod
    def _make_proxy():
        try:
            if IS_WINDOWS:
                from . import winproxy
                return winproxy.SystemProxy(Settings()) if winproxy.available() else None
            from . import sysproxy  # GNOME, needs PyGObject
            return sysproxy.SystemProxy(Settings()) if sysproxy.available() else None
        except Exception:
            return None

    # ------------------------------------------------------------ build

    def _build(self):
        self.t = tokens()
        self.app.setStyleSheet(stylesheet(self.t))
        root = QWidget(objectName="page")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        top = QFrame(objectName="topbar")
        tl = QHBoxLayout(top)
        tl.setContentsMargins(10, 8, 10, 8)
        tl.addStretch(1)
        self.seg_tunnel = QPushButton("Tunnel", objectName="seg", checkable=True, checked=True)
        self.seg_log = QPushButton("Log", objectName="seg", checkable=True)
        self.seg_tunnel.clicked.connect(lambda: self._show_page(0))
        self.seg_log.clicked.connect(lambda: self._show_page(1))
        tl.addWidget(self.seg_tunnel)
        tl.addWidget(self.seg_log)
        tl.addStretch(1)
        self.menu_btn = QToolButton(objectName="menuBtn", popupMode=QToolButton.InstantPopup)
        self.menu_btn.setMenu(self._main_menu())
        tl.addWidget(self.menu_btn)
        outer.addWidget(top)

        self.banner = QFrame(objectName="banner")
        bl = QHBoxLayout(self.banner)
        bl.setContentsMargins(14, 8, 10, 8)
        bl.addWidget(QLabel("Traffic routing from an earlier session is still active", objectName="banner"), 1)
        restore = QPushButton("Restore Network", objectName="plain")
        restore.clicked.connect(self._restore_network)
        bl.addWidget(restore)
        self.banner.setVisible(False)
        outer.addWidget(self.banner)

        self.pages = QStackedWidget()
        self.pages.addWidget(self._build_tunnel_page())
        self.pages.addWidget(self._build_log_page())
        outer.addWidget(self.pages, 1)

        self.toast_label = QLabel(root, objectName="toast")
        self.toast_label.hide()
        self._toast_timer = QTimer(self, singleShot=True, timeout=self.toast_label.hide)
        self._apply_icons()
        if not IS_WINDOWS:
            try:
                from . import routeall
                self.banner.setVisible(routeall.leftover_rules())
            except Exception:
                pass

    def _apply_icons(self):
        dim = self.t["dim"]
        self.menu_btn.setIcon(svg_icon("menu", self.t["text"], 20))
        self.reveal.setIcon(svg_icon("eye", dim, 18))
        for icon_label, name in self._stat_icons:
            icon_label.setPixmap(svg_icon(name, dim, 16).pixmap(16, 16))
        self.profile_icon.setPixmap(svg_icon("profile", dim, 18).pixmap(18, 18))

    def _retheme(self, *_):
        self.t = tokens()
        self.app.setStyleSheet(stylesheet(self.t))
        self._apply_icons()
        self._render_state(self.state, self._state_detail)

    def _main_menu(self):
        m = QMenu(self)
        self.profile_actions = []
        for label, cb in (("New Profile", self._profile_new), ("Duplicate Profile", self._profile_duplicate),
                          ("Rename Profile…", self._profile_rename), ("Delete Profile…", self._profile_delete)):
            self.profile_actions.append(m.addAction(label, cb))
        m.addSeparator()
        self.profile_actions.append(m.addAction("Import .tost Profile…", self._profile_import))
        m.addAction("Export .tost Profile…", self._profile_export)
        m.addSeparator()
        m.addAction("Forget Server Key", self._forget_host_key)
        m.addAction("Open Log Folder", lambda: os.startfile(LOG_FILE.parent) if IS_WINDOWS and LOG_FILE.parent.exists()
                    else self.toast(str(LOG_FILE.parent)))
        m.addAction(f"About {APP_NAME}", self._about)
        m.addSeparator()
        m.addAction("Quit", self.shutdown_and_quit)
        return m

    def _build_tunnel_page(self):
        scroll = QScrollArea(widgetResizable=True)
        body = QWidget(objectName="scrollBody")
        scroll.setWidget(body)
        center = QHBoxLayout(body)
        center.setContentsMargins(16, 18, 16, 24)
        col_w = QWidget()
        col_w.setMaximumWidth(600)
        col = QVBoxLayout(col_w)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(18)
        center.addStretch(1)
        center.addWidget(col_w, 100)
        center.addStretch(1)

        # status card
        card = QFrame(objectName="card")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(18, 26, 18, 22)
        cl.setSpacing(6)
        cl.setAlignment(Qt.AlignHCenter)
        self.badge = QLabel(objectName="badge", alignment=Qt.AlignCenter)
        self.badge.setFixedSize(92, 92)
        cl.addWidget(self.badge, 0, Qt.AlignHCenter)
        cl.addSpacing(8)
        self.status_title = QLabel(objectName="statusTitle", alignment=Qt.AlignCenter)
        cl.addWidget(self.status_title)
        self.status_detail = QLabel(objectName="dim", alignment=Qt.AlignCenter, wordWrap=True,
                                    textFormat=Qt.RichText)
        self.status_detail.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.status_detail.linkActivated.connect(lambda _: self._copy_proxy())
        cl.addWidget(self.status_detail)
        self.stats = QWidget()
        sl = QHBoxLayout(self.stats)
        sl.setContentsMargins(0, 8, 0, 0)
        sl.setSpacing(22)
        sl.addStretch(1)
        self._stat_icons = []
        self.stat_time = self._stat(sl, "clock", "Uptime")
        self.stat_up = self._stat(sl, "up", "Upload")
        self.stat_down = self._stat(sl, "down", "Download")
        sl.addStretch(1)
        cl.addWidget(self.stats)
        cl.addSpacing(14)
        self.connect_btn = QPushButton(objectName="connect", cursor=Qt.PointingHandCursor)
        self.connect_btn.clicked.connect(self._on_connect_clicked)
        cl.addWidget(self.connect_btn, 0, Qt.AlignHCenter)
        col.addWidget(card)

        # profile
        self.profile_combo = QComboBox(minimumWidth=180)
        self.profile_combo.currentIndexChanged.connect(self._on_profile_selected)
        prow = Row("Profile", self.profile_combo, "Saved automatically")
        self.profile_icon = QLabel()
        prow.layout().insertWidget(0, self.profile_icon)
        self.profile_group = Group([prow])
        col.addWidget(self.profile_group)

        # server
        self.host = QLineEdit(placeholderText="sg1.example.com")
        self.port = self._spin()
        self.user = QLineEdit()
        self.password = QLineEdit(echoMode=QLineEdit.Password)
        self.reveal = QToolButton(objectName="flat", checkable=True, toolTip="Show password")
        self.reveal.toggled.connect(lambda on: self.password.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password))
        pw = QWidget()
        pl = QHBoxLayout(pw)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.addWidget(self.password, 1)
        pl.addWidget(self.reveal)
        self.server_group = Group([Row("Host", self.host, stacked=True), Row("Port", self.port),
                                   Row("Username", self.user, stacked=True), Row("Password", pw, stacked=True)])
        col.addLayout(section("SSH Server", "The SSL/TLS-wrapped SSH server from your provider", self.server_group))

        # TLS
        self.sni = QLineEdit(placeholderText="zoom.us")
        self.tls = QComboBox()
        self.tls.addItems([label for _, label in TLS_CHOICES])
        self.tls_group = Group([Row("SNI host", self.sni, stacked=True), Row("TLS version", self.tls)])
        col.addLayout(section("TLS", "SNI is the server name sent in the TLS handshake, e.g. zoom.us", self.tls_group))

        # traffic
        self.socks = self._spin()
        self.reconnect = Toggle()
        self.sysproxy = Toggle()
        self.lan = Toggle()
        self.route = Toggle()
        self.socks_row = Row("SOCKS5 port", self.socks, "Set your browser's SOCKS5 proxy to 127.0.0.1:1080")
        self.route_row = Row("Route all traffic (VPN mode)", self.route,
                             "Every app goes through the tunnel. UDP and IPv6 are blocked. "
                             + ("Asks for administrator permission." if IS_WINDOWS else "Asks for your password."))
        self.sysproxy_row = Row("Use as system proxy", self.sysproxy,
                                "Route Edge, Chrome and other apps that follow Windows proxy settings through the tunnel"
                                if IS_WINDOWS else "Route GNOME apps and browsers through the tunnel while connected")
        self.traffic_group = Group([])
        self.traffic_group.add(self.route_row)
        self.traffic_group.add(self.socks_row)
        self.traffic_group.add(Row("Reconnect automatically", self.reconnect,
                                   "Restart the tunnel when the connection drops"))
        if self.proxy:
            self.traffic_group.add(self.sysproxy_row)
        self.traffic_group.add(Row("Share with local network", self.lan,
                                   "Let other devices on your Wi-Fi use this SOCKS proxy"))
        self.adv_btn = QPushButton("Advanced  ▸", objectName="advanced", checkable=True, cursor=Qt.PointingHandCursor)
        adv_row = QWidget()
        al = QHBoxLayout(adv_row)
        al.setContentsMargins(14, 10, 14, 10)
        al.addWidget(self.adv_btn, 1)
        self.traffic_group.add(adv_row)
        self.dns = QLineEdit(placeholderText="1.1.1.1")
        self.listen = self._spin()
        self.ssh_on = Toggle()
        self.adv_rows = []
        if not IS_WINDOWS:
            self.adv_rows.append(self.traffic_group.add(Row("DNS server for VPN mode (IPv4)", self.dns)))
        self.adv_rows.append(self.traffic_group.add(Row("TLS forwarder port", self.listen,
                                                        "Local port between SSH and the TLS connection")))
        self.adv_rows.append(self.traffic_group.add(Row("Run SSH client", self.ssh_on,
                                                        "Turn off to use only the TLS forwarder with another SSH app")))
        self.adv_btn.toggled.connect(self._toggle_advanced)
        self._toggle_advanced(False)
        col.addLayout(section("Traffic", None, self.traffic_group))
        col.addStretch(1)

        for w in (self.host, self.user, self.password, self.sni, self.dns):
            w.textChanged.connect(self._on_field_changed)
        for w in (self.port, self.socks, self.listen):
            w.valueChanged.connect(self._on_field_changed)
        for w in (self.reconnect, self.sysproxy, self.lan, self.route, self.ssh_on):
            w.toggled.connect(self._on_field_changed)
        self.tls.currentIndexChanged.connect(self._on_field_changed)
        return scroll

    def _toggle_advanced(self, on):
        self.adv_btn.setText("Advanced  ▾" if on else "Advanced  ▸")
        layout = self.traffic_group.lay
        for row in self.adv_rows:
            row.setVisible(on)
            sep = layout.itemAt(layout.indexOf(row) - 1).widget()
            if sep:
                sep.setVisible(on)

    def _spin(self):
        return PortEdit()

    def _stat(self, layout, icon, tip):
        w = QWidget(toolTip=tip)
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(6)
        il = QLabel()
        self._stat_icons.append((il, icon))
        h.addWidget(il)
        v = QLabel("–", objectName="statValue")
        h.addWidget(v)
        layout.addWidget(w)
        return v

    def _build_log_page(self):
        w = QWidget(objectName="page")
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        self.log_view = QPlainTextEdit(readOnly=True)
        self.log_view.setMaximumBlockCount(4000)
        v.addWidget(self.log_view, 1)
        bar = QFrame(objectName="actionBar")
        b = QHBoxLayout(bar)
        b.setContentsMargins(10, 8, 10, 8)
        copy = QPushButton("Copy All", objectName="plain")
        copy.clicked.connect(lambda: (QGuiApplication.clipboard().setText(self.log_view.toPlainText()),
                                      self.toast("Log copied")))
        clear = QPushButton("Clear", objectName="plain")
        clear.clicked.connect(self.log_view.clear)
        b.addWidget(copy)
        b.addStretch(1)
        b.addWidget(clear)
        v.addWidget(bar)
        return w

    def _show_page(self, i):
        self.pages.setCurrentIndex(i)
        self.seg_tunnel.setChecked(i == 0)
        self.seg_log.setChecked(i == 1)
        if i == 1:
            self.seg_log.setText("Log")

    # ------------------------------------------------------------ tray

    def _build_tray(self):
        self.tray = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QSystemTrayIcon(app_icon(), self)
        menu = QMenu()
        menu.addAction("Show", self.show_normal)
        self.tray_connect = menu.addAction("Connect", self._on_connect_clicked)
        menu.addSeparator()
        menu.addAction("Quit", self.shutdown_and_quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(lambda reason: self.show_normal()
                                    if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick) else None)
        self.tray.setToolTip(APP_NAME)
        self.tray.show()

    def show_normal(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _notify(self, title, body):
        if self.tray and not self.isVisible():
            self.tray.showMessage(title, body or "", app_icon(), 4000)

    # ------------------------------------------------------------ profiles

    def _safe_load(self, name):
        try:
            return self.store.load(name)
        except (OSError, ValueError) as e:
            QTimer.singleShot(300, lambda: self.toast(f"Could not load “{name}”: {e}"))
            return Profile(name=name)

    def _refresh_profiles(self, select=None):
        self._loading = True
        names = self.store.names()
        if names != [self.profile_combo.itemText(i) for i in range(self.profile_combo.count())]:
            self.profile_combo.clear()
            self.profile_combo.addItems(names)
        if select in names:
            self.profile_combo.setCurrentIndex(names.index(select))
        self._loading = False

    def _on_profile_selected(self, idx):
        if self._loading or idx < 0:
            return
        name = self.profile_combo.itemText(idx)
        if name and name != self.profile.name:
            self._save_now()
            self._switch_to(self._safe_load(name))

    def _switch_to(self, profile):
        self.profile = profile
        self.settings.set("last_profile", profile.name)
        self._apply_profile(profile)
        self._refresh_profiles(select=profile.name)
        if self.state not in ACTIVE_STATES:
            self._render_state(STOPPED, "")

    def _apply_profile(self, p):
        self._loading = True
        self.host.setText(p.ssh_host)
        self.port.setValue(p.ssh_port)
        self.user.setText(p.username)
        self.password.setText(p.password)
        self.sni.setText(p.sni)
        keys = [k for k, _ in TLS_CHOICES]
        self.tls.setCurrentIndex(keys.index(p.tls_version) if p.tls_version in keys else 0)
        self.socks.setValue(p.socks_port)
        self.listen.setValue(p.listen_port)
        self.reconnect.setChecked(p.auto_reconnect)
        self.sysproxy.setChecked(p.system_proxy)
        self.lan.setChecked(p.allow_lan)
        self.ssh_on.setChecked(p.ssh_enabled)
        self.route.setChecked(p.route_all)
        self.dns.setText(p.dns_server)
        self._loading = False
        self._clear_errors()
        self._update_hints()

    def _read_fields(self):
        p = self.profile.copy()
        p.ssh_host = self.host.text().strip()
        p.ssh_port = self.port.value()
        p.username = self.user.text().strip()
        p.password = self.password.text()
        p.sni = self.sni.text().strip()
        p.tls_version = TLS_CHOICES[self.tls.currentIndex()][0]
        p.socks_port = self.socks.value()
        p.listen_port = self.listen.value()
        p.auto_reconnect = self.reconnect.isChecked()
        p.system_proxy = self.sysproxy.isChecked()
        p.allow_lan = self.lan.isChecked()
        p.ssh_enabled = self.ssh_on.isChecked()
        p.route_all = self.route.isChecked()
        p.dns_server = self.dns.text().strip() or "1.1.1.1"
        return p

    def _update_hints(self):
        if self.socks_row.sub:
            self.socks_row.sub.setText(f"Set your browser's SOCKS5 proxy to 127.0.0.1:{self.socks.value()}")
        self.sysproxy.setEnabled(not self.route.isChecked())

    def _on_field_changed(self, *_):
        if self._loading:
            return
        w = self.sender()
        if w is not None and w.property("error"):
            self._set_error(w, False)
        self._update_hints()
        self._save_timer.start()
        if self.state not in ACTIVE_STATES:
            self._render_state(STOPPED, "")

    def _save_now(self):
        self._save_timer.stop()
        self.profile = self._read_fields()
        try:
            self.store.save(self.profile)
        except OSError as e:
            self.toast(f"Could not save profile: {e.strerror}")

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
        new, ok = QInputDialog.getText(self, "Rename Profile", "Name:", text=self.profile.name)
        new = new.strip()
        if not ok or not new or new == self.profile.name:
            return
        self._save_now()
        new = self.store.rename(self.profile.name, new)
        self._switch_to(self.profile.copy(name=new))
        self.toast(f"Renamed to “{new}”")

    def _profile_delete(self):
        r = QMessageBox.question(self, "Delete Profile",
                                 f"Delete “{self.profile.name}”?\nThis profile and its saved password will be removed.",
                                 QMessageBox.Cancel | QMessageBox.Yes, QMessageBox.Cancel)
        if r != QMessageBox.Yes:
            return
        self._save_timer.stop()
        self.store.delete(self.profile.name)
        names = self.store.ensure_default()
        self._switch_to(self._safe_load(names[0]))

    def _profile_import(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Import .tost Profiles", "", "Tunnel profiles (*.tost)")
        self.import_paths(paths)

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
        path, _ = QFileDialog.getSaveFileName(self, "Export Profile", f"{self.profile.name}.tost",
                                              "Tunnel profiles (*.tost)")
        if not path:
            return
        try:
            Path(path).write_bytes(self.profile.to_tost())
            self.toast(f"Exported to {Path(path).name} (includes the password)")
        except OSError as e:
            self.toast(f"Export failed: {e.strerror}")

    def _forget_host_key(self):
        p = self._read_fields()
        self.toast(f"Forgot the saved key for {p.ssh_host}:{p.ssh_port}" if forget_host_key(p)
                   else "No saved key for this server")

    def _about(self):
        QMessageBox.about(self, f"About {APP_NAME}",
                          f"<h3>{APP_NAME} {VERSION}</h3>"
                          "<p>SSH over TLS with a custom SNI, exposed as a local SOCKS5 proxy.</p>"
                          "<p>A rewrite of TCP Over SSL Tunnel 2.0.0, compatible with its .tost profiles.</p>"
                          "<p>License: MIT</p>")

    def _restore_network(self):
        from . import routeall
        if routeall.restore_network():
            self.banner.hide()
            self.toast("Network routing restored")
        else:
            self.toast("Could not restore: administrator permission was not granted")

    # ------------------------------------------------------------ connection

    def _on_connect_clicked(self):
        if self.engine and self.engine.running:
            self.engine.stop(wait=False)
            self.connect_btn.setEnabled(False)
            return
        self._save_now()
        p = self.profile
        problems = p.validate()
        if problems:
            fields = {"ssh_host": self.host, "ssh_port": self.port, "username": self.user,
                      "password": self.password, "sni": self.sni, "socks_port": self.socks,
                      "listen_port": self.listen, "dns_server": self.dns}
            for name, _ in problems:
                if name in fields:
                    self._set_error(fields[name], True)
            self.toast(problems[0][1])
            self._show_page(0)
            self.show_normal()
            return
        self._last_stats = None
        self._rates = (0.0, 0.0)
        self._totals = (0, 0)
        self.route_state = "off"
        self._log(f"——— {p.name}: {p.ssh_host}:{p.ssh_port}, SNI {p.clean_sni()} ———")
        self.engine = TunnelEngine(p, self.bridge.event.emit)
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

    def _on_state(self, state, detail):
        prev, self.state = self.state, state
        self._state_detail = detail
        p = self.engine.p if self.engine else self.profile
        if self.proxy:
            if state == CONNECTED and p.system_proxy and not p.route_all and not self.proxy.active:
                if self.proxy.enable(p.socks_port):
                    self._log(f"System proxy set to SOCKS 127.0.0.1:{p.socks_port}", "ok")
            if state in (STOPPED, FAILED) and self.proxy.active:
                self.proxy.disable()
                self._log("System proxy restored")
        if state == CONNECTED and prev != CONNECTED:
            self._notify("Tunnel connected", detail)
        if state in (RECONNECTING, FAILED):
            self._notify("Tunnel disconnected", detail)
        self._render_state(state, detail)
        if state not in ACTIVE_STATES and self._quit_after_stop:
            self._final_quit()

    def _render_state(self, state, detail):
        icon, title, tone = STATE_UI[state]
        if state == STOPPED:
            p = self._read_fields()
            detail = f"Ready to connect to {p.ssh_host}" if p.ssh_host else "Enter your server details below"
        elif state == CONNECTED and self.route_state == "active":
            icon, title, detail = "shield-all", "Connected · VPN mode", "All apps go through the tunnel"
        elif state == CONNECTED and self.route_state == "waiting":
            detail = "Waiting for administrator permission to route all traffic…"
        elif state == RECONNECTING and self.route_state == "active":
            detail = f"{detail} · apps are blocked until it's back"
        self.badge.setProperty("tone", tone)
        self.badge.style().unpolish(self.badge)
        self.badge.style().polish(self.badge)
        color = "#ffffff" if tone else self.t["dim"]
        self.badge.setPixmap(svg_icon(icon, color, 46, 1.6).pixmap(46, 46))
        self.status_title.setText(title)
        esc = (detail or "").replace("&", "&amp;").replace("<", "&lt;")
        if state == CONNECTED:
            esc += (f' &nbsp;·&nbsp; <a href="copy" style="color:{self.t["accent"]}; text-decoration:none">'
                    'Copy address</a>')
        self.status_detail.setText(esc)
        self.stats.setVisible(state in (CONNECTED, LISTENING, RECONNECTING))

        running = state in ACTIVE_STATES
        self.connect_btn.setEnabled(True)
        self.connect_btn.setProperty("danger", running)
        self.connect_btn.setText(("Cancel" if state in (STARTING, CONNECTING) else "Disconnect") if running
                                 else ("Retry" if state == FAILED else "Connect"))
        self.connect_btn.style().unpolish(self.connect_btn)
        self.connect_btn.style().polish(self.connect_btn)
        for g in (self.profile_group, self.server_group, self.tls_group, self.traffic_group):
            g.setEnabled(not running)
        for a in self.profile_actions:
            a.setEnabled(not running)
        if self.tray:
            self.tray.setToolTip(f"{APP_NAME} — {title}")
            self.tray_connect.setText("Disconnect" if running else "Connect")
        self._update_stats()

    def _update_stats(self):
        since = self.engine.connected_since if self.engine else None
        self.stat_time.setText(human_duration(time.monotonic() - since) if since else "–")
        up, down = self._rates
        self.stat_up.setText(human_rate(max(up, 0)))
        self.stat_down.setText(human_rate(max(down, 0)))
        self.stat_up.parent().setToolTip(f"Upload · {human_bytes(self._totals[0])} total")
        self.stat_down.parent().setToolTip(f"Download · {human_bytes(self._totals[1])} total")

    def _copy_proxy(self):
        port = self.engine.p.socks_port if self.engine else self.profile.socks_port
        QGuiApplication.clipboard().setText(f"socks5://127.0.0.1:{port}")
        self.toast("Proxy address copied")

    # ------------------------------------------------------------ log & helpers

    def _log(self, msg, level="info"):
        stamp = time.strftime("%H:%M:%S")
        try:
            if LOG_FILE.exists() and LOG_FILE.stat().st_size > 1_000_000:
                LOG_FILE.replace(LOG_FILE.with_suffix(".log.1"))
            LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            with LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d')} {stamp} [{level}] {msg}\n")
        except OSError:
            pass
        color = {"error": self.t["err"], "warn": self.t["warn"], "ok": self.t["ok"]}.get(level)
        esc = msg.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        line = f'<span style="color:{self.t["dim"]}">{stamp}</span>&nbsp;&nbsp;' + (
            f'<span style="color:{color}">{esc}</span>' if color else esc)
        self.log_view.appendHtml(line)
        self.log_view.moveCursor(QTextCursor.End)
        if level == "error" and self.pages.currentIndex() != 1:
            self.seg_log.setText("Log •")

    def toast(self, text):
        self.toast_label.setText(text)
        self.toast_label.adjustSize()
        self.toast_label.setMaximumWidth(self.width() - 40)
        self._place_toast()
        self.toast_label.show()
        self.toast_label.raise_()
        self._toast_timer.start(3200)

    def _place_toast(self):
        w = self.centralWidget()
        self.toast_label.move((w.width() - self.toast_label.width()) // 2, w.height() - self.toast_label.height() - 24)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self.toast_label.isVisible():
            self._place_toast()

    def _set_error(self, widget, on):
        widget.setProperty("error", on)
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    def _clear_errors(self):
        for w in (self.host, self.port, self.user, self.password, self.sni, self.socks, self.listen, self.dns):
            self._set_error(w, False)

    # ------------------------------------------------------------ closing

    def closeEvent(self, e):
        self._save_now()
        if self._really_quit or not (self.engine and self.engine.running):
            e.accept()
            if not self._really_quit:
                self._final_quit()
            return
        e.ignore()
        box = QMessageBox(self)
        box.setWindowTitle(APP_NAME)
        box.setText("<b>The tunnel is still running</b>")
        box.setInformativeText("Keep it running in the background, or disconnect and quit?"
                               + (" It stays available from the tray icon." if self.tray else ""))
        bg = box.addButton("Run in Background", QMessageBox.AcceptRole)
        quit_btn = box.addButton("Disconnect && Quit", QMessageBox.DestructiveRole)
        box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(bg)
        box.exec()
        if box.clickedButton() is bg:
            if self.tray:
                self.hide()
                self.tray.showMessage(APP_NAME, "Still connected. Click the tray icon to open.", app_icon(), 3000)
            else:
                self.showMinimized()
        elif box.clickedButton() is quit_btn:
            self.shutdown_and_quit()

    def shutdown_and_quit(self):
        self._save_now()
        if self.engine and self.engine.running:
            self._quit_after_stop = True
            self.engine.stop(wait=False)
            QTimer.singleShot(10000, self._final_quit)
        else:
            self._final_quit()

    def _final_quit(self):
        if self._really_quit:
            return
        self._really_quit = True
        if self.engine:
            self.engine.stop(wait=True)
        if self.proxy and self.proxy.active:
            self.proxy.disable()
        if self.tray:
            self.tray.hide()
        self.app.quit()


# ---------------------------------------------------------------- app

def _server_name():
    return f"{APP_ID}-{os.environ.get('USERNAME') or os.environ.get('USER') or 'user'}"


def main(argv):
    if IS_WINDOWS:
        try:  # group the taskbar button under our own icon
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        except (AttributeError, OSError):
            pass
    app = QApplication(argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(VERSION)
    app.setWindowIcon(app_icon())
    app.setQuitOnLastWindowClosed(False)
    app.setStyle("Fusion")
    files = [a for a in argv[1:] if a.lower().endswith(".tost")]

    # Single instance: hand our arguments to the running copy and exit.
    probe = QLocalSocket()
    probe.connectToServer(_server_name())
    if probe.waitForConnected(300):
        probe.write(("\n".join(["show", *files]) + "\n").encode())
        probe.waitForBytesWritten(1000)
        probe.disconnectFromServer()
        return 0
    QLocalServer.removeServer(_server_name())
    server = QLocalServer()
    server.listen(_server_name())

    win = Window(app)

    def on_peer():
        sock = server.nextPendingConnection()

        def read():
            lines = bytes(sock.readAll()).decode(errors="replace").split("\n")
            win.show_normal()
            win.import_paths([l for l in lines if l.lower().endswith(".tost")])
        sock.readyRead.connect(read)

    server.newConnection.connect(on_peer)
    win.show()
    if files:
        win.import_paths(files)
    return app.exec()
