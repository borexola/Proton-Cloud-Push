#!/usr/bin/env python3
"""Ubuntu desktop app for Proton Cloud Push: overview, pause, locations, activity, history and restore."""
from __future__ import annotations

import contextlib
import ctypes
import ctypes.util
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

import proton_cloud_push_control as control
import proton_cloud_push_restore as restore
from proton_cloud_push import DESKTOP_ID, gb, load_config
from proton_cloud_push_monitor import (
    SOCKETS_COMMAND, STAMP, Progress, SpeedMeter, TransferMonitor, activity_row, duration, history_progress,
    PlainScans, overdue_days, parse_sockets, plain_card, speed_text,
)


APP_NAME = "Proton Cloud Push"
APP_ICON = "proton-cloud-push"  # icons/proton-cloud-push.svg, installed by install-desktop.sh
ICON = "proton-cloud-push-symbolic"  # one-colour versions for the tray
ICON_DONE, ICON_FAILED, ICON_PAUSED = (
    "proton-cloud-push-ok-symbolic", "proton-cloud-push-error-symbolic", "proton-cloud-push-paused-symbolic")
ICON_BUSY = tuple(f"proton-cloud-push-busy{n}-symbolic" for n in (1, 2, 3))  # the arrow climbs while uploading
ICONS = Path(__file__).resolve().with_name("icons")
BACKUP = "proton-cloud-push.service"
TIMER = "proton-cloud-push.timer"
CLI = Path(__file__).with_name("proton_cloud_push.py")
CONFIG = CLI.with_name("config.toml")
RESULT_NAMES = {"ok": "Completed", "problems": "Failed", "unfinished": "Paused"}
CSS = b"""
.pcp-card { background-color: alpha(@theme_fg_color, 0.055); border: 1px solid alpha(@theme_fg_color, 0.10);
            border-radius: 14px; padding: 16px; }
.pcp-hero { background-image: linear-gradient(135deg, alpha(#7c5cff, 0.34), alpha(#3a1fa6, 0.10));
            border: 1px solid alpha(#7c5cff, 0.50); border-radius: 18px; padding: 22px; }
.pcp-headline { font-size: 1.55em; font-weight: 800; }
.pcp-speed { font-size: 1.55em; font-weight: 800; }
.pcp-section { font-size: 1.08em; font-weight: 700; }
.pcp-title { font-weight: 700; font-size: 1.05em; }
.pcp-brand { font-weight: 700; }
.pcp-chip { border-radius: 999px; padding: 2px 11px; font-size: 0.85em; font-weight: 700;
            background-color: alpha(@theme_fg_color, 0.12); }
.pcp-chip.active { background-color: #7c5cff; color: #ffffff; }
.pcp-chip.ok { background-color: alpha(#2ec27e, 0.30); }
.pcp-chip.warn { background-color: alpha(#e5a50a, 0.35); }
.pcp-chip.bad { background-color: alpha(#e01b24, 0.45); }
progressbar.pcp-big trough { min-height: 12px; border-radius: 6px; }
progressbar.pcp-big progress { min-height: 12px; border-radius: 6px; border: none;
                               background-image: linear-gradient(90deg, #7c5cff, #b9a6ff); }
progressbar text { color: @theme_fg_color; font-weight: bold; }
button.pcp-primary { background-image: none; background-color: #7c5cff; color: #ffffff; border-color: #6748e8;
                     font-weight: 700; text-shadow: none; }
button.pcp-primary:hover { background-color: #8e72ff; }
button.pcp-primary:disabled { background-color: alpha(#7c5cff, 0.30); color: alpha(#ffffff, 0.55); }
button.pcp-primary label { color: inherit; }
.pcp-page { padding: 18px; }
/* The desktop theme's accent (orange on Ubuntu) is replaced by the app's purple everywhere in this app. */
@define-color theme_selected_bg_color #7c5cff;
@define-color theme_selected_fg_color #ffffff;
treeview.view:selected, treeview.view:selected:focus, treeview.view:selected:backdrop,
list row:selected, row:selected, iconview:selected, flowboxchild:selected, .view:selected, .view:selected:focus {
    background-color: alpha(#7c5cff, 0.30); background-image: none; color: @theme_fg_color; }
treeview.view.trough, treeview.view.trough:selected, treeview.view.trough:selected:focus {
    background-color: alpha(@theme_fg_color, 0.14); background-image: none; color: @theme_fg_color;
    border-radius: 5px; border: none; }
treeview.view.progressbar, treeview.view.progressbar:selected, treeview.view.progressbar:selected:focus,
treeview.view.progressbar:backdrop {
    background-color: #7c5cff; background-image: none; color: #ffffff; border-radius: 5px; border: none;
    box-shadow: none; }
progressbar progress { background-color: #7c5cff; background-image: linear-gradient(90deg, #7c5cff, #b9a6ff);
                       border: none; }
selection, *:selected selection, entry selection, label selection, textview text selection, spinbutton selection {
    background-color: alpha(#7c5cff, 0.60); color: #ffffff; }
entry:focus, spinbutton:focus, combobox entry:focus { border-color: #7c5cff; box-shadow: inset 0 0 0 1px #7c5cff; }
*:focus { outline-color: alpha(#7c5cff, 0.65); }
checkbutton check:checked, checkbutton check:indeterminate, radiobutton radio:checked,
treeview.view check:checked, treeview.view radio:checked, menuitem check:checked, menuitem radio:checked {
    background-color: #7c5cff; background-image: none; border-color: #6748e8; color: #ffffff; }
switch:checked { background-color: #7c5cff; background-image: none; border-color: #6748e8; }
scale highlight { background-color: #7c5cff; border-color: #6748e8; }
menu menuitem:hover, .menu menuitem:hover, popover modelbutton:hover, combobox window menuitem:hover {
    background-color: alpha(#7c5cff, 0.35); color: @theme_fg_color; }
button.suggested-action { background-image: none; background-color: #7c5cff; border-color: #6748e8; color: #ffffff; }
placessidebar row:selected, filechooser .sidebar row:selected { background-color: alpha(#7c5cff, 0.30); }
*:link, link, button.link { color: #b9a6ff; }
"""


def run_command(argv, callback):
    try:
        process = Gio.Subprocess.new(argv, Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE)
    except GLib.Error as error:
        callback(False, "", str(error))
        return

    def completed(proc, result):
        try:
            _, stdout, stderr = proc.communicate_utf8_finish(result)
        except GLib.Error as error:
            callback(False, "", str(error))
            return
        callback(proc.get_successful(), stdout or "", stderr or "")

    process.communicate_utf8_async(None, None, completed)


def read_only(directory: Path):
    path = directory / "state.sqlite"
    if not path.is_file():
        return None
    return contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1))


def read_history(directory: Path) -> list:
    opened = read_only(directory)
    if opened is None:
        return []
    with opened as db:
        return db.execute(
            "SELECT started, finished, result, summary FROM runs ORDER BY id DESC LIMIT 100"
        ).fetchall()


_uploaded_cache: dict = {}


def read_uploaded(directory: Path) -> dict:
    """What this PC recorded as uploaded, per job: (files, bytes, time of the last upload)."""
    opened = read_only(directory)
    if opened is None:
        return {}
    # Counting every row is only repeated after the record changed (it is rewritten at each confirmed batch).
    changed = tuple((info.st_mtime_ns, info.st_size) for info in (
        path.stat() for path in (directory / "state.sqlite", directory / "state.sqlite-wal") if path.exists()))
    with opened as db:
        if _uploaded_cache.get(directory, (None,))[0] != changed:
            _uploaded_cache[directory] = (changed, {job: (count, size or 0, last) for job, count, size, last in db.execute(
                "SELECT job, COUNT(*), SUM(size), MAX(uploaded) FROM files GROUP BY job")})
    return _uploaded_cache[directory][1]


def read_not_read_back(directory: Path) -> dict:
    """Archive files that were uploaded while the read-back was switched off, per job."""
    opened = read_only(directory)
    if opened is None:
        return {}
    with opened as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='not_read_back'").fetchone():
            return {}
        return dict(db.execute("SELECT job, COUNT(*) FROM not_read_back GROUP BY job"))


def read_restore_points(directory: Path) -> str:
    opened = read_only(directory)
    if opened is None:
        return "No archive restore points yet."
    with opened as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='archive_points'").fetchone():
            return "No archive restore points yet."
        rows = db.execute(
            "SELECT stamp, catalog, status FROM archive_points WHERE status!='retired' ORDER BY seq DESC"
        ).fetchall()
    text = "Archives keep three verified, dated restore points per job. Choose one above to restore it.\n\n"
    text += "\n\n".join(
        f"{stamp} · {'Verified' if status == 'complete' else 'Pending upload, not complete'}\n{catalog}"
        for stamp, catalog, status in rows
    ) or "No archive restore points yet."
    return text


def backup_lock_held(directory: Path) -> bool:
    # Read-only probe: trying the lock here could make a backup that starts at that instant fail.
    return restore.lock_is_held(directory / "lock")


def read_tail(path: Path, limit: int = 16 * 1024) -> str:
    try:
        with path.open("rb") as handle:
            start = max(0, handle.seek(0, 2) - limit)
            handle.seek(start)
            if start:
                handle.readline()
            return handle.read().decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def read_activity(directory: Path) -> str:
    return read_tail(directory / "proton-cloud-push.log", 64 * 1024)


def switched_off(config_path: Path) -> list:
    """(name, kind, reason) of locations that are in the configuration but turned off."""
    try:
        with config_path.open("rb") as handle:
            settings = tomllib.load(handle)
    except (OSError, ValueError):
        return []
    return [
        (job.get("name", "Unnamed"), kind, job.get("pending_reason", "Turned off in the configuration."))
        for kind in ("plain", "archive") for job in settings.get(kind, []) if not job.get("enabled", True)
    ]


def styled(widget, *classes):
    for name in classes:
        widget.get_style_context().add_class(name)
    return widget


def dim(text="", **options):
    options.setdefault("xalign", 0)
    return styled(Gtk.Label(label=text, **options), "dim-label")


class Tray:
    """Use Ubuntu's AppIndicator library with the GTK menu owned by PyGObject."""

    def __init__(self, show, toggle_pause, quit_app):
        library = ctypes.util.find_library("ayatana-appindicator3")
        if not library:
            raise RuntimeError("The Ayatana AppIndicator library is required for the tray icon.")
        self.lib = ctypes.CDLL(library)
        self.lib.app_indicator_new.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
        self.lib.app_indicator_new.restype = ctypes.c_void_p
        for symbol, arguments in (
            ("app_indicator_set_menu", [ctypes.c_void_p, ctypes.c_void_p]),
            ("app_indicator_set_status", [ctypes.c_void_p, ctypes.c_int]),
            ("app_indicator_set_title", [ctypes.c_void_p, ctypes.c_char_p]),
            ("app_indicator_set_icon_full", [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]),
            ("app_indicator_set_icon_theme_path", [ctypes.c_void_p, ctypes.c_char_p]),
        ):
            function = getattr(self.lib, symbol)
            function.argtypes = arguments
            function.restype = None

        self.menu = Gtk.Menu()
        self.pause_item = None
        for label, action in (("Open Proton Cloud Push", show), ("Pause backup", toggle_pause), ("Quit tray app", quit_app)):
            item = Gtk.MenuItem.new_with_label(label)
            item.connect("activate", lambda _, callback=action: callback())
            self.menu.append(item)
            if action is toggle_pause:
                self.pause_item = item
                item.set_sensitive(False)
        self.menu.show_all()

        # AppIndicatorCategory APPLICATION_STATUS = 0; AppIndicatorStatus ACTIVE = 1.
        self.indicator = self.lib.app_indicator_new(b"proton-cloud-push", ICON.encode(), 0)
        capsule_pointer = ctypes.pythonapi.PyCapsule_GetPointer
        capsule_pointer.argtypes = [ctypes.py_object, ctypes.c_char_p]
        capsule_pointer.restype = ctypes.c_void_p
        self.lib.app_indicator_set_menu(self.indicator, capsule_pointer(self.menu.__gpointer__, None))
        if ICONS.is_dir():  # found even if the icons were not installed into the icon theme
            self.lib.app_indicator_set_icon_theme_path(self.indicator, str(ICONS).encode())
        self.lib.app_indicator_set_icon_full(self.indicator, ICON.encode(), APP_NAME.encode())
        self.lib.app_indicator_set_title(self.indicator, APP_NAME.encode())
        self.lib.app_indicator_set_status(self.indicator, 1)
        self.frames, self.frame, self.description = (), 0, APP_NAME.encode()

    def set_state(self, title: str, *, busy: bool, failed: bool, done: bool = False, paused: bool = False,
                  can_pause: bool = False):
        # The app's own cloud in every state: ! failed, pause bars, a climbing arrow while uploading,
        # tick when the last backup completed, plain arrow when ready.
        self.frames = ICON_BUSY if busy and not paused and not failed else ()
        icon = ICON_FAILED if failed else ICON_PAUSED if paused else ICON_BUSY[0] if busy else ICON_DONE if done else ICON
        self.description = f"{APP_NAME}: {title}".encode()
        self.lib.app_indicator_set_icon_full(self.indicator, icon.encode(), self.description)
        self.lib.app_indicator_set_title(self.indicator, self.description)
        self.pause_item.set_label("Resume backup" if paused else "Pause backup")
        self.pause_item.set_sensitive(can_pause)

    def animate(self):
        if self.frames:
            self.frame = (self.frame + 1) % len(self.frames)
            self.lib.app_indicator_set_icon_full(self.indicator, self.frames[self.frame].encode(), self.description)

    def close(self):
        self.lib.app_indicator_set_status(self.indicator, 0)


STATUS_ITEM_XML = """<node><interface name="org.kde.StatusNotifierItem">
<property name="Category" type="s" access="read"/><property name="Id" type="s" access="read"/>
<property name="Title" type="s" access="read"/><property name="Status" type="s" access="read"/>
<property name="IconName" type="s" access="read"/><property name="IconThemePath" type="s" access="read"/>
<property name="Menu" type="o" access="read"/><property name="ItemIsMenu" type="b" access="read"/>
<property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
<method name="Activate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
<method name="SecondaryActivate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
<method name="ContextMenu"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
<method name="Scroll"><arg name="delta" type="i" direction="in"/><arg name="orientation" type="s" direction="in"/></method>
<method name="ProvideXdgActivationToken"><arg name="token" type="s" direction="in"/></method>
<signal name="NewIcon"/><signal name="NewTitle"/><signal name="NewToolTip"/>
<signal name="NewStatus"><arg name="status" type="s"/></signal>
</interface></node>"""


class StatusItem:
    """The tray icon, spoken directly over D-Bus (StatusNotifierItem), so that it has what the AppIndicator
    library lacks: `Activate`. Ubuntu's tray calls that on a double-click, and it opens the app.
    A single click shows the menu, as before. Same methods as Tray, which stays as the fallback.
    """

    INTERFACE, PATH, MENU_PATH = "org.kde.StatusNotifierItem", "/StatusNotifierItem", "/org/proton_cloud_push/Menu"
    WATCHER = "org.kde.StatusNotifierWatcher"

    def __init__(self, show, toggle_pause, quit_app, item_id="proton-cloud-push"):
        gi.require_version("Dbusmenu", "0.4")
        from gi.repository import Dbusmenu

        self.show, self.token = show, ""
        self.item_id, self.status, self.icon, self.title = item_id, "Active", ICON, APP_NAME
        self.frames, self.frame = (), 0
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)

        self.menu = Dbusmenu.Server.new(self.MENU_PATH)
        root = Dbusmenu.Menuitem.new()
        self.items = []
        self.pause_item = None
        for label, action in (("Open Proton Cloud Push", show), ("Pause backup", toggle_pause), ("Quit tray app", quit_app)):
            item = Dbusmenu.Menuitem.new()
            item.property_set(Dbusmenu.MENUITEM_PROP_LABEL, label)
            item.connect("item-activated", lambda _item, _time, callback=action: callback())
            root.child_append(item)
            self.items.append(item)
            if action is toggle_pause:
                self.pause_item = item
                item.property_set_bool(Dbusmenu.MENUITEM_PROP_ENABLED, False)
        self.label, self.enabled = Dbusmenu.MENUITEM_PROP_LABEL, Dbusmenu.MENUITEM_PROP_ENABLED
        self.menu.set_root(root)

        info = Gio.DBusNodeInfo.new_for_xml(STATUS_ITEM_XML).interfaces[0]
        self.registration = self.bus.register_object(self.PATH, info, self.called, self.read, None)
        self.watch = Gio.bus_watch_name_on_connection(
            self.bus, self.WATCHER, Gio.BusNameWatcherFlags.NONE, lambda *_: self.register(), None)

    def register(self):
        """Tell the desktop's tray about this icon; called again whenever the tray (re)starts."""
        self.bus.call(self.WATCHER, "/StatusNotifierWatcher", self.WATCHER, "RegisterStatusNotifierItem",
                      GLib.Variant("(s)", (self.PATH,)), None, Gio.DBusCallFlags.NONE, -1, None, None)

    def read(self, _bus, _sender, _path, _interface, name):
        values = {
            "Category": GLib.Variant("s", "ApplicationStatus"), "Id": GLib.Variant("s", self.item_id),
            "Title": GLib.Variant("s", self.title), "Status": GLib.Variant("s", self.status),
            "IconName": GLib.Variant("s", self.icon),
            "IconThemePath": GLib.Variant("s", str(ICONS) if ICONS.is_dir() else ""),
            "Menu": GLib.Variant("o", self.MENU_PATH), "ItemIsMenu": GLib.Variant("b", False),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", ("", [], self.title, "")),
        }
        return values.get(name)

    def called(self, _bus, _sender, _path, _interface, method, parameters, invocation):
        if method == "ProvideXdgActivationToken":
            self.token = parameters.unpack()[0]  # lets the window come to the front on Wayland
        elif method in ("Activate", "SecondaryActivate"):  # double-click, middle-click
            GLib.idle_add(lambda: self.show() and False)
        invocation.return_value(None)

    def take_token(self) -> str:
        token, self.token = self.token, ""
        return token

    def emit(self, signal, parameters=None):
        with contextlib.suppress(GLib.Error):
            self.bus.emit_signal(None, self.PATH, self.INTERFACE, signal, parameters)

    def set_icon(self, icon):
        if icon != self.icon:
            self.icon = icon
            self.emit("NewIcon")

    def set_state(self, title: str, *, busy: bool, failed: bool, done: bool = False, paused: bool = False,
                  can_pause: bool = False):
        self.frames = ICON_BUSY if busy and not paused and not failed else ()
        self.set_icon(ICON_FAILED if failed else ICON_PAUSED if paused else ICON_BUSY[0] if busy else ICON_DONE if done else ICON)
        title = f"{APP_NAME}: {title}"
        if title != self.title:
            self.title = title
            self.emit("NewTitle")
            self.emit("NewToolTip")
        self.pause_item.property_set(self.label, "Resume backup" if paused else "Pause backup")
        self.pause_item.property_set_bool(self.enabled, can_pause)

    def animate(self):
        if self.frames:
            self.frame = (self.frame + 1) % len(self.frames)
            self.set_icon(self.frames[self.frame])

    def close(self):
        self.status = "Passive"
        self.emit("NewStatus", GLib.Variant("(s)", ("Passive",)))
        Gio.bus_unwatch_name(self.watch)
        self.bus.unregister_object(self.registration)


def text_area():
    text = Gtk.TextView(editable=False, cursor_visible=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
    text.set_margin_start(12)
    text.set_margin_end(12)
    text.set_pixels_above_lines(3)
    scroll = Gtk.ScrolledWindow()
    scroll.add(text)
    return scroll, text


class Desktop(Gtk.Application):
    def __init__(self, background=False):
        super().__init__(application_id=DESKTOP_ID)
        self.background = background
        self.window = None
        self.tray = None
        self.service = {}
        self.timer = {}
        self.polling = False
        self.start_pending = False
        self.schedule_pending = False
        self.history = []
        self.history_displayed = None
        self.activity = ""
        self.activity_displayed = None
        self.transfer_monitor = TransferMonitor()
        self.plain_scans = PlainScans()
        self.progress = Progress()
        self.journal = ""
        self.journal_invocation = None
        self.tray_state = None
        self.unchecked = {}
        self.overdue_told = float("-inf")
        self.restore_unit = {}
        self.restore_pending = False
        self.restore_jobs = []
        self.restore_known = None
        self.backup_busy = False
        self.pause_state = "idle"
        self.pause_retries = 0
        self.speed_meter = SpeedMeter()
        self.speed_polling = False
        self.speed_connections = 0
        self.speed_tool = shutil.which(SOCKETS_COMMAND[0])
        self.locations_shown = None
        self.cfg = None
        self.config_error = ""
        self.load_settings()

    def load_settings(self):
        try:
            self.cfg = load_config(CONFIG)
            self.config_error = ""
        except (SystemExit, OSError, ValueError, KeyError, TypeError) as error:
            self.cfg = None
            self.config_error = str(error)
        self.restore_jobs = restore.restore_jobs(self.cfg) if self.cfg is not None else []

    def do_startup(self):
        Gtk.Application.do_startup(self)
        if ICONS.is_dir():
            Gtk.IconTheme.get_default().append_search_path(str(ICONS))
        Gtk.Window.set_default_icon_name(APP_ICON)
        self.load_style()
        try:
            self.tray = StatusItem(self.activate, self.toggle_pause, self.quit)
        except (GLib.Error, ValueError, ImportError, AttributeError, TypeError) as error:
            print(f"Tray with double-click unavailable ({error}); using the plain one.", file=sys.stderr)
            try:
                self.tray = Tray(self.activate, self.toggle_pause, self.quit)
            except (OSError, RuntimeError) as error:
                print(f"Tray unavailable: {error}", file=sys.stderr)
        if self.tray is not None:
            self.hold()
            GLib.timeout_add(800, self.animate_tray)
        GLib.timeout_add_seconds(2, self.refresh)

    @staticmethod
    def load_style():
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        screen = Gdk.Screen.get_default()
        if screen is not None:
            Gtk.StyleContext.add_provider_for_screen(screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def animate_tray(self):
        if self.tray is not None:
            self.tray.animate()
        return GLib.SOURCE_CONTINUE

    def do_activate(self):
        if self.window is None:
            self.build_window()
        if not self.background or self.tray is None:
            token = self.tray.take_token() if hasattr(self.tray, "take_token") else ""
            if token:
                self.window.set_startup_id(token)  # asked for by a click on the tray icon: may take the focus
            self.window.deiconify()
            self.window.show_all()
            self.window.present()
            self.render()
        self.background = False
        self.refresh()

    def do_shutdown(self):
        if self.tray is not None:
            self.tray.close()
        Gtk.Application.do_shutdown(self)

    # ----- window

    def build_window(self):
        self.window = Gtk.ApplicationWindow(application=self, title=APP_NAME, default_width=1120, default_height=760)
        self.window.set_icon_name(APP_ICON)
        self.window.connect("delete-event", self.close_window)
        self.window.connect("window-state-event", self.window_state_changed)

        header = Gtk.HeaderBar(show_close_button=True, decoration_layout=":minimize,close")
        self.window.set_titlebar(header)
        brand = Gtk.Box(spacing=8)
        logo = Gtk.Image.new_from_icon_name(APP_ICON, Gtk.IconSize.LARGE_TOOLBAR)
        logo.set_pixel_size(26)
        brand.pack_start(logo, False, False, 0)
        brand.pack_start(styled(Gtk.Label(label=APP_NAME), "pcp-brand"), False, False, 0)
        header.pack_start(brand)

        self.pages = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=120)
        self.pages.connect("notify::visible-child-name", lambda *_: self.render())  # fill the page being opened
        header.set_custom_title(Gtk.StackSwitcher(stack=self.pages))
        self.start_button = styled(Gtk.Button(label="Back Up Now", sensitive=False), "pcp-primary")
        self.start_button.connect("clicked", self.start_backup)
        header.pack_end(self.start_button)
        self.pause_button = Gtk.Button(label="Pause", sensitive=False)
        self.pause_button.set_tooltip_text(
            "Hold the backup where it is. The file being sent finishes, then nothing more is uploaded until you resume.")
        self.pause_button.connect("clicked", self.toggle_pause)
        header.pack_end(self.pause_button)

        self.window.add(self.pages)
        self.pages.add_titled(self.build_overview(), "overview", "Overview")
        self.pages.add_titled(self.build_activity(), "activity", "Activity")
        self.pages.add_titled(self.build_history(), "history", "History")
        self.pages.add_titled(self.build_restore_page(), "restore", "Restore")

    def build_overview(self):
        page = styled(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18), "pcp-page")

        hero = styled(Gtk.Box(spacing=20), "pcp-hero")
        self.status_icon = Gtk.Image.new_from_icon_name(APP_ICON, Gtk.IconSize.DIALOG)
        self.status_icon.set_pixel_size(84)
        self.status_icon.set_valign(Gtk.Align.CENTER)
        hero.pack_start(self.status_icon, False, False, 0)
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7, valign=Gtk.Align.CENTER)
        hero.pack_start(words, True, True, 0)
        top = Gtk.Box(spacing=10)
        self.headline = styled(Gtk.Label(label="Checking backup status…", xalign=0), "pcp-headline")
        top.pack_start(self.headline, False, False, 0)
        self.state_chip = styled(Gtk.Label(valign=Gtk.Align.CENTER), "pcp-chip")
        self.state_chip.set_no_show_all(True)
        top.pack_start(self.state_chip, False, False, 0)
        # Live network speed of the backup's own connections, on the right of the headline.
        self.speed_box = Gtk.Box(spacing=10, valign=Gtk.Align.CENTER)
        self.speed_box.set_no_show_all(True)
        self.speed_caption = dim(xalign=1)
        self.speed_value = styled(Gtk.Label(xalign=1), "pcp-speed")
        self.speed_box.pack_start(self.speed_caption, False, False, 0)
        self.speed_box.pack_start(self.speed_value, False, False, 0)
        self.speed_box.set_tooltip_text(
            "Measured now, over the last 10 seconds, from this backup's own network connections. "
            "Archives are uploaded and then downloaded again to check them, so the arrow changes direction.")
        top.pack_end(self.speed_box, False, False, 0)
        words.pack_start(top, False, False, 0)
        # Not selectable: a selectable label takes the keyboard focus and shows a text cursor in the status card.
        self.detail = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
        words.pack_start(self.detail, False, False, 0)
        self.progress_bar = styled(Gtk.ProgressBar(), "pcp-big")
        self.progress_bar.set_tooltip_text(
            "Confirmed files in the current transfer step. Archives count after read-back verification. "
            "This is not a percentage for all configured jobs."
        )
        words.pack_start(self.progress_bar, False, False, 4)
        self.progress_text = dim()
        words.pack_start(self.progress_text, False, False, 0)
        self.pace_text = dim()
        self.pace_text.set_no_show_all(True)
        words.pack_start(self.pace_text, False, False, 0)
        page.pack_start(hero, False, False, 0)

        title = Gtk.Box(spacing=10)
        title.pack_start(styled(Gtk.Label(label="Backup locations", xalign=0), "pcp-section"), False, False, 0)
        self.destination = dim()
        title.pack_start(self.destination, True, True, 0)
        self.add_button = Gtk.Button(label="Add Location…")
        self.add_button.connect("clicked", self.add_location)
        title.pack_end(self.add_button, False, False, 0)
        page.pack_start(title, False, False, 0)
        self.locations = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, column_spacing=12,
                                     row_spacing=12, min_children_per_line=1, max_children_per_line=3,
                                     valign=Gtk.Align.START)
        page.pack_start(self.locations, False, False, 0)

        weekly = styled(Gtk.Box(spacing=14), "pcp-card")
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        words.pack_start(styled(Gtk.Label(label="Weekly backup", xalign=0), "pcp-title"), False, False, 0)
        self.schedule = dim(wrap=True)
        words.pack_start(self.schedule, False, False, 0)
        weekly.pack_start(words, True, True, 0)
        self.schedule_button = Gtk.Button(label="Turn On…", sensitive=False, valign=Gtk.Align.CENTER)
        self.schedule_button.connect("clicked", self.toggle_schedule)
        weekly.pack_end(self.schedule_button, False, False, 0)
        page.pack_start(weekly, False, False, 0)

        checking = styled(Gtk.Box(spacing=14), "pcp-card")
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        words.pack_start(styled(Gtk.Label(label="Check archives after upload", xalign=0), "pcp-title"), False, False, 0)
        self.read_back_text = dim(wrap=True)
        words.pack_start(self.read_back_text, False, False, 0)
        checking.pack_start(words, True, True, 0)
        self.read_back_switch = Gtk.Switch(valign=Gtk.Align.CENTER, sensitive=False)
        self.read_back_switch.set_tooltip_text("Download each archive file again after it was uploaded and compare it")
        self.read_back_handler = self.read_back_switch.connect("notify::active", self.toggle_read_back)
        checking.pack_end(self.read_back_switch, False, False, 0)
        page.pack_start(checking, False, False, 0)

        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroll.add(page)
        return scroll

    def build_activity(self):
        activity = styled(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8), "pcp-page")
        toolbar = Gtk.Box(spacing=12)
        toolbar.pack_start(dim("Newest first · select a row for its full details"), True, True, 0)
        self.follow_activity = Gtk.CheckButton(label="Follow latest")
        self.follow_activity.set_active(True)
        toolbar.pack_end(self.follow_activity, False, False, 0)
        raw = Gtk.ToggleButton(label="Raw log")
        raw.connect("toggled", lambda button: self.activity_views.set_visible_child_name(
            "raw" if button.get_active() else "table"))
        toolbar.pack_end(raw, False, False, 0)
        activity.pack_start(toolbar, False, False, 0)

        self.activity_rows = Gtk.ListStore(str, str, str, str, str, str)  # the last one is the tooltip, as markup
        self.activity_table = Gtk.TreeView(model=self.activity_rows, headers_visible=True, enable_search=True)
        self.activity_table.set_search_column(3)
        self.activity_table.set_tooltip_column(5)
        for index, (name, width) in enumerate((("Time", 85), ("Job", 140), ("Action", 90), ("Details", 500))):
            if index == 3:
                cell = Gtk.CellRendererText(wrap_mode=Pango.WrapMode.WORD_CHAR, wrap_width=350,
                                            ellipsize=Pango.EllipsizeMode.NONE, ypad=7, yalign=0)
                self.activity_details_cell = cell
            else:
                cell = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.END, ypad=7, yalign=0)
            column = Gtk.TreeViewColumn(name, cell, text=index)
            column.set_resizable(True)
            column.set_min_width(width if index < 3 else 200)
            column.set_expand(index == 3)
            if index == 3:
                self.activity_details_column = column
                column.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
                column.set_fixed_width(350)
                column.connect("notify::width", self.resize_activity_details)
            self.activity_table.append_column(column)
        self.activity_table.connect("size-allocate", self.resize_activity_details)
        self.activity_scroll = Gtk.ScrolledWindow()
        self.activity_scroll.add(self.activity_table)
        self.activity_scroll.set_min_content_height(80)
        self.activity_pane = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL, wide_handle=True)
        self.activity_pane.pack1(self.activity_scroll, resize=True, shrink=False)
        details = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        detail_tools = Gtk.Box(spacing=10, margin_top=6)
        detail_tools.pack_start(dim("Full event details · drag the divider to resize"), True, True, 0)
        self.expand_details_button = Gtk.Button(label="Expand details…", sensitive=False)
        self.expand_details_button.connect("clicked", self.expand_activity_detail)
        detail_tools.pack_end(self.expand_details_button, False, False, 0)
        details.pack_start(detail_tools, False, False, 0)
        detail_scroll, self.activity_detail = text_area()
        self.activity_detail.set_cursor_visible(True)
        detail_scroll.set_min_content_height(90)
        details.pack_start(detail_scroll, True, True, 0)
        self.activity_pane.pack2(details, resize=False, shrink=False)
        self.activity_pane.set_position(380)
        self.activity_detail.get_buffer().set_text("Select an event to see its full details.")
        self.activity_table.get_selection().connect("changed", self.show_activity_detail)
        self.activity_table.connect("row-activated", lambda *_: self.expand_activity_detail(None))

        scroll, self.log = text_area()
        self.log.get_buffer().set_text("No backup activity yet.")
        self.activity_views = Gtk.Stack()
        self.activity_views.add_named(self.activity_pane, "table")
        self.activity_views.add_named(scroll, "raw")
        activity.pack_start(self.activity_views, True, True, 0)
        return activity

    def build_history(self):
        self.rows = Gtk.ListStore(str, str, str, str, int, str, str)  # the last one is the tooltip, as markup
        table = Gtk.TreeView(model=self.rows, headers_visible=True, enable_search=False)
        self.history_table = table
        for index, name in enumerate(("Started", "Finished", "Result", "Summary")):
            cell = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.END, single_paragraph_mode=True, ypad=7)
            column = Gtk.TreeViewColumn(name, cell, text=index)
            column.set_resizable(True)
            column.set_expand(index == 3)
            if index < 3:
                column.set_min_width(165 if index < 2 else 105)
            if index == 3:
                column.set_min_width(200)
                column.set_max_width(450)
            table.append_column(column)
        progress_cell = Gtk.CellRendererProgress()
        progress_column = Gtk.TreeViewColumn("Step progress", progress_cell, value=4, text=5)
        progress_column.set_min_width(120)
        table.insert_column(progress_column, 3)
        table.set_tooltip_column(6)
        history_scroll = Gtk.ScrolledWindow()
        history_scroll.add(table)
        history = styled(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8), "pcp-page")
        history.pack_start(history_scroll, True, True, 0)
        self.history_detail = Gtk.Label(label="No backup runs yet.", xalign=0, wrap=True, selectable=True,
                                        max_width_chars=100)
        self.history_detail.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        history.pack_start(styled(self.wrap(self.history_detail), "pcp-card"), False, False, 0)
        table.get_selection().connect("changed", self.show_run_summary)
        return history

    @staticmethod
    def wrap(widget):
        box = Gtk.Box()
        box.pack_start(widget, True, True, 0)
        return box

    # ----- locations

    def location_cards(self, busy: bool, paused: bool) -> list:
        """(name, kind, folders, chip text, chip style, status line) for every location."""
        if self.cfg is None:
            return []
        uploaded = {}
        with contextlib.suppress(sqlite3.Error, OSError):
            uploaded = read_uploaded(self.cfg.state_dir)
        scans = self.plain_scans.update(self.cfg.state_dir)
        self.unchecked = {}
        with contextlib.suppress(sqlite3.Error, OSError):
            self.unchecked = read_not_read_back(self.cfg.state_dir)
        # Only the main service backs up every location; a single-location run leaves the others for later.
        queued = busy and self.service.get("ActiveState") in ("activating", "active")
        cards = []
        for job in self.restore_jobs:
            archive = job["kind"] == "archive"
            kind = "Encrypted archive" if archive else "Plain files"
            count, size, last = uploaded.get(job["ledger"], (0, 0, None))
            points = restore.known_points(self.cfg.state_dir, job) if archive else []
            if busy and self.progress.job == job["name"]:
                percent = self.progress.percent
                line = self.progress.phase + (f" · {percent:.1f}%" if percent is not None else "")
                chip = ("Paused", "warn") if paused else ("Backing up", "active")
            elif archive and points:
                chip = ("Backed up", "ok")
                line = f"Latest restore point {str(points[0][0])[:16].replace('T', ' ')} · {len(points)} kept · {gb(size)}"
                if self.unchecked.get(job["ledger"]):
                    chip = ("Backed up, not checked", "warn")
                    line += f" · {self.unchecked[job['ledger']]:,} files not read back"
            elif archive and count:
                chip = ("Not finished", "warn")
                line = f"{count:,} archive files uploaded ({gb(size)}); no finished restore point yet"
            elif not archive:
                *chip, line = plain_card(scans.get(job["name"]), count, gb(size), last, queued)
            else:
                chip = ("Waiting for its first backup", "")
                line = "Nothing uploaded yet"
            cards.append((job["name"], kind, tuple(job["sources"]), chip[0], chip[1], line))
        for name, kind, reason in switched_off(CONFIG):
            cards.append((name, "Encrypted archive" if kind == "archive" else "Plain files", (), "Off", "", reason))
        return cards

    def render_locations(self, busy: bool, paused: bool):
        cards = self.location_cards(busy, paused)
        self.destination.set_text(f"Stored in Proton Drive under {self.cfg.remote_root}" if self.cfg is not None else "")
        if cards == self.locations_shown:
            return
        self.locations_shown = cards
        for child in self.locations.get_children():
            self.locations.remove(child)
        for name, kind, folders, chip_text, chip_style, line in cards:
            card = styled(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6), "pcp-card")
            top = Gtk.Box(spacing=8)
            top.pack_start(styled(Gtk.Label(label=name, xalign=0, ellipsize=Pango.EllipsizeMode.END), "pcp-title"),
                           True, True, 0)
            top.pack_end(styled(Gtk.Label(label=chip_text), "pcp-chip", *([chip_style] if chip_style else [])),
                         False, False, 0)
            card.pack_start(top, False, False, 0)
            card.pack_start(dim(kind), False, False, 0)
            for folder in folders:
                label = Gtk.Label(label=folder, xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
                label.set_tooltip_text(folder)
                card.pack_start(label, False, False, 0)
            card.pack_start(dim(line, wrap=True, max_width_chars=38), False, False, 0)
            self.locations.add(card)
        for child in self.locations.get_children():
            child.set_can_focus(False)
        self.locations.show_all()

    def add_location(self, _button):
        dialog = Gtk.Dialog(title="Add a backup location", transient_for=self.window, modal=True)
        dialog.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Add Location", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        grid = Gtk.Grid(column_spacing=12, row_spacing=10, margin=18)
        dialog.get_content_area().add(grid)
        folder = Gtk.FileChooserButton(title="Folder to back up", action=Gtk.FileChooserAction.SELECT_FOLDER, hexpand=True)
        name = Gtk.Entry(placeholder_text="A short name, for example Music", activates_default=True)
        plain = Gtk.RadioButton.new_with_label(None, "Plain files")
        archive = Gtk.RadioButton.new_with_label_from_widget(plain, "Encrypted archive")
        folder.connect("file-set", lambda chooser: name.get_text().strip() or name.set_text(
            Path(chooser.get_filename() or "").name))
        grid.attach(dim("Folder", xalign=1), 0, 0, 1, 1)
        grid.attach(folder, 1, 0, 1, 1)
        grid.attach(dim("Name", xalign=1), 0, 1, 1, 1)
        grid.attach(name, 1, 1, 1, 1)
        grid.attach(dim("Store as", xalign=1, yalign=0), 0, 2, 1, 1)
        choice = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        choice.pack_start(plain, False, False, 0)
        choice.pack_start(dim("Each file is uploaded as it is, so you can browse and download single files in "
                              "Proton Drive. Best for photos.", wrap=True, max_width_chars=60, margin_start=26), False, False, 0)
        choice.pack_start(archive, False, False, 0)
        choice.pack_start(dim("Compressed and encrypted, with three dated restore points; only changes are uploaded. "
                              "Best for documents and projects.", wrap=True, max_width_chars=60, margin_start=26), False, False, 0)
        grid.attach(choice, 1, 2, 1, 1)
        grid.attach(dim("Videos over the size limit and excluded names are left out, as for every location. "
                        "The new location is included from the next backup run.", wrap=True, max_width_chars=60), 1, 3, 1, 1)
        problem = Gtk.Label(xalign=0, wrap=True, max_width_chars=60, selectable=True)
        problem.set_no_show_all(True)
        grid.attach(problem, 1, 4, 1, 1)
        dialog.show_all()
        added = None
        while added is None and dialog.run() == Gtk.ResponseType.OK:
            try:
                added = control.add_location(CONFIG, "archive" if archive.get_active() else "plain",
                                             name.get_text(), folder.get_filename() or "")
            except (ValueError, OSError) as error:
                problem.set_markup("<b>" + GLib.markup_escape_text(str(error)) + "</b>")
                problem.show()
        dialog.destroy()
        if added is not None:
            self.load_settings()
            self.fill_restore_jobs()
            self.locations_shown = None
            self.render()

    # ----- restore from Proton Drive (the work is done by proton_cloud_push_restore.py in its own unit)

    def build_restore_page(self):
        page = styled(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12), "pcp-page")
        card = styled(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12), "pcp-card")
        page.pack_start(card, False, False, 0)
        form = Gtk.Grid(column_spacing=12, row_spacing=8)
        card.pack_start(form, False, False, 0)

        def field(row, text, widget, extra=None):
            form.attach(dim(text, xalign=1), 0, row, 1, 1)
            widget.set_hexpand(True)
            form.attach(widget, 1, row, 1 if extra else 2, 1)
            if extra:
                form.attach(extra, 2, row, 1, 1)

        self.restore_job = Gtk.ComboBoxText()
        field(0, "Backup", self.restore_job)
        self.restore_point = Gtk.ComboBoxText()
        field(1, "Restore point", self.restore_point)
        self.restore_path = Gtk.ComboBoxText.new_with_entry()
        field(2, "What to restore", self.restore_path)
        self.restore_destination = Gtk.Entry(text=str(Path.home() / "Proton Restores"))
        choose = Gtk.Button(label="Choose…")
        choose.connect("clicked", self.choose_restore_folder)
        field(3, "Save into", self.restore_destination, choose)
        form.attach(dim(
            "A new folder is created inside “Save into”. Nothing existing is overwritten and your originals are never "
            "touched. Uploads go first: a restore waits while a backup is running. Pause the backup to restore now.",
            wrap=True, max_width_chars=100), 1, 4, 2, 1)

        buttons = Gtk.Box(spacing=8)
        self.restore_button = styled(Gtk.Button(label="Restore…", sensitive=False), "pcp-primary")
        self.restore_button.connect("clicked", self.start_restore)
        self.resume_restore_button = Gtk.Button(label="Resume Last Restore", sensitive=False)
        self.resume_restore_button.connect("clicked", lambda _button: self.launch_restore(None))
        self.stop_restore_button = Gtk.Button(label="Stop Restore", sensitive=False)
        self.stop_restore_button.connect("clicked", self.stop_restore)
        self.open_restore_button = Gtk.Button(label="Open Restored Folder", sensitive=False)
        self.open_restore_button.connect("clicked", self.open_restore_folder)
        for button in (self.restore_button, self.resume_restore_button, self.stop_restore_button):
            buttons.pack_start(button, False, False, 0)
        buttons.pack_end(self.open_restore_button, False, False, 0)
        card.pack_start(buttons, False, False, 0)

        self.restore_state = Gtk.Label(label="No restore has been run.", xalign=0, wrap=True, selectable=True,
                                       max_width_chars=100)
        self.restore_state.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        card.pack_start(self.restore_state, False, False, 0)
        self.restore_bar = styled(Gtk.ProgressBar(show_text=True), "pcp-big")
        self.restore_bar.set_text("No restore running")
        card.pack_start(self.restore_bar, False, False, 0)
        scroll, self.restore_points = text_area()
        page.pack_start(scroll, True, True, 0)

        self.restore_job.connect("changed", self.restore_job_changed)
        self.fill_restore_jobs()
        return page

    def fill_restore_jobs(self):
        chosen = self.restore_job.get_active_id()
        self.restore_job.remove_all()
        for job in self.restore_jobs:
            kind = "encrypted archive" if job["kind"] == "archive" else "plain files"
            self.restore_job.append(job["name"], f"{job['name']} · {kind}")
        if self.restore_jobs and (chosen is None or not self.restore_job.set_active_id(chosen)):
            self.restore_job.set_active(0)

    def selected_restore_job(self):
        name = self.restore_job.get_active_id()
        return next((job for job in self.restore_jobs if job["name"] == name), None)

    def restore_job_changed(self, _combo):
        job = self.selected_restore_job()
        entry = self.restore_path.get_child()
        self.restore_path.remove_all()
        entry.set_text("")
        self.restore_known = None
        if job is None:
            return
        if job["kind"] == "archive":
            for source in job["sources"]:
                self.restore_path.append_text(source)
            entry.set_placeholder_text("Everything, or pick or type the original full path of one folder or file")
        else:
            entry.set_placeholder_text("Everything, or a folder or file inside this backup, for example 2019/Trip")
        self.fill_restore_points(job)

    def fill_restore_points(self, job):
        known = restore.known_points(self.cfg.state_dir, job)
        if known == self.restore_known:
            return
        self.restore_known = known
        chosen = self.restore_point.get_active_id()
        self.restore_point.remove_all()
        if job["kind"] == "archive":
            self.restore_point.append("latest", "Latest verified restore point in Proton Drive")
            for stamp, catalog in known:
                self.restore_point.append(catalog, str(stamp)[:19].replace("T", " "))
        else:
            self.restore_point.append("", "Current copy in Proton Drive (plain files have no dated points)")
        self.restore_point.set_sensitive(job["kind"] == "archive")
        if chosen is None or not self.restore_point.set_active_id(chosen):
            self.restore_point.set_active(0)

    def choose_restore_folder(self, _button):
        dialog = Gtk.FileChooserDialog(title="Save restored files into", transient_for=self.window,
                                       action=Gtk.FileChooserAction.SELECT_FOLDER)
        dialog.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Choose", Gtk.ResponseType.OK)
        current = Path(self.restore_destination.get_text().strip() or Path.home()).expanduser()
        while not current.is_dir() and current != current.parent:
            current = current.parent
        dialog.set_current_folder(str(current))
        if dialog.run() == Gtk.ResponseType.OK and dialog.get_filename():
            self.restore_destination.set_text(dialog.get_filename())
        dialog.destroy()

    def message(self, title, detail):
        dialog = Gtk.MessageDialog(transient_for=self.window, modal=True, message_type=Gtk.MessageType.ERROR,
                                   buttons=Gtk.ButtonsType.CLOSE, text=title)
        dialog.format_secondary_text(detail)
        dialog.connect("response", lambda window, _response: window.destroy())
        dialog.show()

    def start_restore(self, _button):
        job = self.selected_restore_job()
        if job is None or self.cfg is None:
            return
        try:
            request = restore.make_request(
                self.cfg, job["name"], self.restore_point.get_active_id() or "",
                self.restore_path.get_child().get_text(), self.restore_destination.get_text().strip(),
            )
        except (restore.RestoreError, OSError) as error:
            self.message("This restore cannot start.", str(error))
            return
        lines = [f"Restored files go into the new folder:\n{request['result_dir']}"]
        known = None
        with contextlib.suppress(sqlite3.Error, OSError):
            known = restore.estimate(self.cfg.state_dir, job, request["path"])
        if job["kind"] == "archive":
            size = f" (about {gb(known[1])})" if known else ""
            lines.append(f"The whole archive{size} is downloaded first, into:\n{request['download_dir']}\n"
                         "It is kept there so that later restores do not download it again.")
        elif known:
            lines.append(f"About {known[0]:,} files, {gb(known[1])}.")
        if self.backup_busy and self.pause_state not in ("pausing", "paused"):
            lines.append("A backup is uploading now. The restore will wait until it finishes or you pause it, "
                         "then start by itself.")
        dialog = Gtk.MessageDialog(
            transient_for=self.window, modal=True, message_type=Gtk.MessageType.QUESTION,
            text=f"Restore {job['name']}" + (f" · {request['path']}" if request["path"] else "") + " from Proton Drive?",
        )
        dialog.format_secondary_text("\n\n".join(lines))
        dialog.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Restore", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        accepted = dialog.run() == Gtk.ResponseType.OK
        dialog.destroy()
        if accepted:
            self.launch_restore(request)

    def launch_restore(self, request):
        """Start the restore worker for a new request, or again for the saved one (resume)."""
        if self.cfg is None or self.restore_pending:
            return
        try:
            if request is not None:
                restore.save_request(self.cfg, request)
        except (OSError, SystemExit) as error:
            self.message("The restore could not be saved.", str(error))
            return
        self.restore_pending = True
        self.render_restore()
        run_command(restore.launch_argv(CONFIG), self.restore_launched)

    def restore_launched(self, ok, _stdout, stderr):
        self.restore_pending = False
        if not ok:
            self.message("The restore could not start.", stderr.strip() or "systemd could not start the restore.")
        self.refresh()

    def stop_restore(self, _button):
        run_command(["systemctl", "--user", "stop", restore.UNIT], lambda *_result: self.refresh())

    def open_restore_folder(self, _button):
        status = restore.read_json(self.cfg.state_dir / restore.STATUS) if self.cfg is not None else None
        folder = Path((status or {}).get("result_dir") or "")
        if status and folder.is_dir():
            with contextlib.suppress(GLib.Error):
                Gio.AppInfo.launch_default_for_uri(folder.as_uri(), None)

    def render_restore(self):
        if self.cfg is None:
            self.restore_state.set_text("Configuration needs attention.")
            return
        directory = self.cfg.state_dir
        status = restore.read_json(directory / restore.STATUS)
        state = (status or {}).get("state")
        unit_active = self.restore_unit.get("ActiveState") in ("active", "activating", "deactivating", "reloading")
        running = unit_active or self.restore_pending
        done, total = (status or {}).get("done") or 0, (status or {}).get("total") or 0
        fraction, bar = 0.0, "No restore running"
        if status is None:
            text = "No restore has been run."
        else:
            what = status.get("job", "") + (f" · {status['path']}" if status.get("path") else "")
            if running and state == "waiting":
                text = (f"{what}: waiting for the backup. Uploads go first; the restore starts by itself when the "
                        "backup finishes or you pause it.")
                bar = "Waiting for the backup"
            elif running:
                counts = f" · {done:,} / {total:,} files" if total else (f" · {done:,} files" if done else "")
                text = f"{what}: {status.get('phase', 'Working')}{counts} · {gb(status.get('bytes_done') or 0)}"
                fraction = min(1.0, done / total) if total else 0.0
                bar = f"{fraction * 100:.1f}% · {status.get('phase', '')}" if total else status.get("phase", "Working")
            elif state in restore.UNFINISHED:
                text = f"{what}: the restore was interrupted. Resume Last Restore continues where it stopped."
                bar = "Interrupted"
            else:
                title = {"done": "Restore finished", "incomplete": "Restore incomplete", "failed": "Restore failed",
                         "cancelled": "Restore stopped"}.get(state, "Restore")
                text = f"{what}: {title}. {status.get('message', '')}"
                fraction, bar = (1.0, "100% · Restore finished") if state == "done" else (0.0, title)
            problems = status.get("problems") or []
            if problems:
                text += f"\n{len(problems)} recent problem(s); the latest: {problems[-1]}"
        if self.restore_state.get_text() != text:
            self.restore_state.set_text(text)
        self.restore_bar.set_fraction(fraction)
        self.restore_bar.set_text(bar)
        self.restore_button.set_sensitive(bool(self.restore_jobs) and not running)
        self.resume_restore_button.set_sensitive(
            not running and status is not None and state != "done" and (directory / restore.REQUEST).is_file())
        self.stop_restore_button.set_sensitive(unit_active)
        self.open_restore_button.set_sensitive(bool(status and status.get("result_dir")) and Path(status["result_dir"]).is_dir())
        job = self.selected_restore_job()
        if job is not None:
            self.fill_restore_points(job)
        points = "No archive restore points yet."
        with contextlib.suppress(sqlite3.Error, OSError):
            points = read_restore_points(directory)
        log = read_tail(directory / restore.LOG)
        shown = (f"Restore log\n───────────\n{log}\n\n" if log else "") + "Restore points\n──────────────\n" + points
        buffer = self.restore_points.get_buffer()
        if buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) != shown:
            buffer.set_text(shown)
            if log and running:
                self.restore_points.scroll_to_iter(buffer.get_iter_at_line(max(0, log.count("\n") + 1)), 0, False, 0, 0)

    # ----- window behaviour and details

    def close_window(self, window, _event):
        if self.tray is not None:
            window.hide()
            return True
        return False

    def window_state_changed(self, window, event):
        if (self.tray is not None
                and event.changed_mask & Gdk.WindowState.ICONIFIED
                and event.new_window_state & Gdk.WindowState.ICONIFIED):
            window.hide()
        return False

    def show_run_summary(self, selection):
        model, row = selection.get_selected()
        self.history_detail.set_text(model[row][3] if row is not None else "Select a run to see its full summary.")

    def show_activity_detail(self, selection):
        model, row = selection.get_selected()
        self.expand_details_button.set_sensitive(row is not None)
        text = model[row][4] if row is not None else "Select an event to see its full details."
        buffer = self.activity_detail.get_buffer()
        if buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) != text:
            buffer.set_text(text)

    def resize_activity_details(self, *_args):
        width = max(120, self.activity_details_column.get_width() - 16)
        if self.activity_details_cell.get_property("wrap-width") != width:
            self.activity_details_cell.set_property("wrap-width", width)
            self.activity_table.queue_resize()

    def expand_activity_detail(self, _button):
        model, row = self.activity_table.get_selection().get_selected()
        if row is None:
            return None
        dialog = Gtk.Dialog(title="Full activity details", transient_for=self.window,
                            default_width=900, default_height=420, destroy_with_parent=True)
        dialog.add_button("Close", Gtk.ResponseType.CLOSE)
        scroll, text = text_area()
        text.set_cursor_visible(True)
        text.get_buffer().set_text(model[row][4])
        dialog.get_content_area().pack_start(scroll, True, True, 0)
        dialog.connect("response", lambda window, _response: window.destroy())
        dialog.show_all()
        return dialog

    # ----- state

    def refresh(self):
        if not self.polling:
            self.polling = True
            run_command(
                ["systemctl", "--user", "show", "-p", "Id,LoadState,ActiveState,Result,InvocationID,NextElapseUSecRealtime",
                 BACKUP, TIMER, restore.UNIT],
                self.update_services,
            )
        self.sample_speed()
        return GLib.SOURCE_CONTINUE

    def showing(self, page: str) -> bool:
        """Whether the owner can see this page now. Pages nobody is looking at are not redrawn: the app
        sits in the tray for days while games run on this PC."""
        return self.window is not None and self.window.get_visible() and self.pages.get_visible_child_name() == page

    def sample_speed(self):
        """Ask the kernel for the byte counters of the backup's connections; only while it is worth showing."""
        measuring = (self.speed_tool is not None and self.showing("overview")
                     and self.backup_busy and self.pause_state == "running")
        if not measuring:
            self.speed_meter.reset()
            self.speed_connections = 0
            self.show_speed()
        elif not self.speed_polling:
            self.speed_polling = True
            run_command(list(SOCKETS_COMMAND), self.update_speed)

    def update_speed(self, ok, stdout, _stderr):
        self.speed_polling = False
        if ok:
            sockets = parse_sockets(stdout, control.BACKUP_UNITS, control.NOT_BACKUPS)
            self.speed_connections = len(sockets)
            self.speed_meter.add(sockets, time.monotonic())
        self.show_speed()

    def show_speed(self):
        if self.window is None:
            return
        speeds = self.speed_meter.speeds()
        if speeds is None or not (self.speed_connections or max(speeds) >= 1000):
            self.speed_box.hide()  # not uploading right now (compressing, scanning, paused, idle)
            return
        up, down = speeds
        if down > up and down >= 50_000:
            self.speed_caption.set_text("Checking the upload")
            self.speed_value.set_text("↓ " + speed_text(down))
        else:
            self.speed_caption.set_text("Upload speed")
            self.speed_value.set_text("↑ " + speed_text(up))
        self.speed_caption.show()
        self.speed_value.show()
        self.speed_box.show()

    def update_services(self, _ok, stdout, _stderr):
        self.polling = False
        for block in stdout.strip().split("\n\n"):
            properties = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            if properties.get("Id") == BACKUP:
                self.service = properties
            elif properties.get("Id") == TIMER:
                self.timer = properties
            elif properties.get("Id") == restore.UNIT:
                self.restore_unit = properties
        if self.service.get("ActiveState") == "failed":
            invocation = self.service.get("InvocationID", "")
            if invocation != self.journal_invocation:
                self.journal_invocation = invocation
                run_command(
                    ["journalctl", "--user", "--unit", BACKUP, "--lines", "60", "--no-pager", "--output", "cat"],
                    self.update_journal,
                )
        else:
            self.journal = ""
            self.journal_invocation = None
        self.keep_paused()
        self.render()

    def update_journal(self, ok, stdout, _stderr):
        if ok and self.service.get("ActiveState") == "failed":
            self.journal = stdout.strip()
            self.render()

    def keep_paused(self):
        """Read whether the backup is held. A backup that starts while the owner's pause is on is held too."""
        if self.cfg is None:
            self.pause_state = "idle"
            return
        self.pause_state = control.keep_held(self.cfg.state_dir, control.BACKUP_UNITS, Path(self.cfg.cli).name)

    def settle_pause(self):
        """Shortly after Pause: the hold waits for a short Proton call to end, which takes a few seconds."""
        self.pause_retries -= 1
        if self.cfg is None or not control.pause_requested(self.cfg.state_dir):
            self.pause_retries = 0
        else:
            self.keep_paused()
            self.render()
            if self.pause_state != "running":
                self.pause_retries = 0
        return GLib.SOURCE_CONTINUE if self.pause_retries > 0 else GLib.SOURCE_REMOVE

    def toggle_pause(self, _button=None):
        if self.cfg is None:
            return
        directory = self.cfg.state_dir
        try:
            if control.pause_requested(directory) or self.pause_state in ("pausing", "paused"):
                control.resume(directory, control.BACKUP_UNITS)
                if self.pause_state == "idle" and self.service.get("LoadState") == "loaded":
                    # Paused across a restart: the backup is not running any more, so start it again.
                    self.start_pending = True
                    run_command(["systemctl", "--user", "start", "--no-block", BACKUP], self.backup_started)
            elif self.pause_state == "running":
                held = control.pause(directory, control.BACKUP_UNITS, Path(self.cfg.cli).name)
                if not held and self.pause_retries <= 0:
                    self.pause_retries = 240  # one minute of quick tries; the 2-second refresh carries on after
                    GLib.timeout_add(250, self.settle_pause)
        except (OSError, SystemExit) as error:
            self.message("The backup could not be paused or resumed.", str(error))
        self.keep_paused()
        self.render()

    def render(self):
        if self.window is None:
            return
        active = self.service.get("ActiveState")
        locked = False
        pause_wanted = False
        if self.cfg is not None:
            directory = self.cfg.state_dir
            locked = backup_lock_held(directory)
            pause_wanted = control.pause_requested(directory)
            with contextlib.suppress(sqlite3.Error, OSError):
                self.history = read_history(directory)
            with contextlib.suppress(OSError):
                self.activity = read_activity(directory)
        busy = self.start_pending or locked or active in ("activating", "active", "deactivating")
        pausing = busy and (self.pause_state == "pausing" or (pause_wanted and self.pause_state == "running"))
        paused = pause_wanted or (busy and self.pause_state in ("pausing", "paused"))
        self.backup_busy = busy
        if self.showing("restore"):
            self.render_restore()
        self.progress = Progress(phase="Waiting for activity")
        if self.cfg is not None and self.history and busy and not self.history[0][1]:
            try:
                self.progress = self.transfer_monitor.update(self.cfg.state_dir, self.history[0][0])
            except (sqlite3.Error, OSError):
                self.progress = Progress(phase="Progress temporarily unavailable")
        latest_result = self.history[0][2] if self.history else None
        installed = self.service.get("LoadState") == "loaded"
        overdue = None
        if self.cfg is not None and not busy and not paused:
            overdue = overdue_days(self.history, time.strftime(STAMP))
        failed = not busy and not paused and (active == "failed" or latest_result == "problems" or self.cfg is None
                                              or overdue is not None)

        event = activity_row(self.activity.rsplit("\n", 1)[-1]) if self.activity else None
        latest = f"{event.job} · {event.action}: {event.detail}" if event else ""
        chip = None
        if self.cfg is None:
            title, detail = "Configuration needs attention", self.config_error
            chip = ("Needs attention", "bad")
        elif pausing:
            title, detail = "Pausing the backup…", "The file being sent is finishing. After that nothing more is uploaded."
            chip = ("Pausing", "warn")
        elif paused and busy:
            title, detail = "Backup paused", "Nothing is being uploaded. Resume carries on exactly where it stopped."
            chip = ("Paused", "warn")
        elif paused:
            title = "Backup paused"
            detail = "The backup is not running. Resume starts it again where it stopped; so does the next login."
            chip = ("Paused", "warn")
        elif busy:
            title = f"Backing up {self.progress.job}" if self.progress.job else "Backup in progress"
            detail = latest or "Starting the backup service…"
            chip = ("Uploading", "active")
        elif overdue is not None:
            title = f"No complete backup for {overdue} days"
            detail = "Press Back Up Now. If it fails again, Activity shows the backup log and the error."
            chip = ("Overdue", "bad")
            if time.monotonic() - self.overdue_told > 86400:  # a reminder a day, also when the window is closed
                self.overdue_told = time.monotonic()
                run_command(["notify-send", "--app-name=Proton Cloud Push", "--icon=dialog-warning",
                             f"--hint=string:desktop-entry:{DESKTOP_ID}", title,
                             "Open Proton Cloud Push to start a backup or to see what went wrong."], lambda *_: None)
        elif failed:
            title, detail = "Backup failed", "See Activity for the backup log and the error."
            chip = ("Failed", "bad")
        elif self.history and latest_result != "ok":
            title, detail = "Backup incomplete", "The next run retries the files that were not confirmed as uploaded."
            chip = ("Incomplete", "warn")
        elif self.history:
            title, detail = "Everything is backed up", f"Last backup finished {self.history[0][1]}"
            chip = ("Up to date", "ok")
        else:
            title, detail = "Ready to back up", "No backup has run yet."

        self.headline.set_text(title)
        self.detail.set_text(detail)
        self.detail.set_tooltip_text(detail)
        context = self.state_chip.get_style_context()
        for name in ("active", "ok", "warn", "bad"):
            context.remove_class(name)
        self.state_chip.set_visible(chip is not None)
        if chip is not None:
            self.state_chip.set_text(chip[0])
            context.add_class(chip[1])
        if busy:
            pct = self.progress.percent
            if pct is None:
                if paused:
                    self.progress_bar.set_fraction(0)
                else:
                    self.progress_bar.pulse()
                self.progress_text.set_text(self.progress.label)
            else:
                self.progress_bar.set_fraction(pct / 100)
                self.progress_text.set_text(
                    f"{self.progress.phase}: {pct:.1f}% · {self.progress.done:,} of {self.progress.total:,} files confirmed"
                    f" · {self.progress.bytes_done / 1e9:.2f} GB  (this step, not the whole backup)")
            self.progress_bar.set_tooltip_text(self.progress.detail)
            rate = left = None
            if not paused and pct is not None:
                with contextlib.suppress(sqlite3.Error, OSError):
                    rate, left = self.transfer_monitor.pace(self.cfg.state_dir, self.progress, time.strftime(STAMP))
            if rate:
                what = "upload and check together" if "verify" in self.progress.phase.lower() else "confirmed uploads"
                self.pace_text.set_text(
                    f"Average {speed_text(rate)} over the last 15 minutes ({what})"
                    + (f" · about {duration(left)} left in this step" if left else ""))
            self.pace_text.set_visible(bool(rate))
        else:
            self.pace_text.hide()
            self.progress_bar.set_fraction(1 if latest_result == "ok" and not paused else 0)
            self.progress_text.set_text("All locations finished their last backup." if latest_result == "ok" and not paused else "")
        if self.timer.get("ActiveState") == "active":
            self.schedule.set_text(
                "On · next run " + self.timer.get("NextElapseUSecRealtime", "pending")
                + "\nA run missed while the PC was off starts the next time you log in.")
        else:
            self.schedule.set_text(
                "Off · Sundays at 03:00 when turned on. Turn it on to have missed runs made up after the PC starts.\n"
                "A backup that was interrupted carries on the next time you log in, with or without the schedule."
                if installed else "The backup service is not installed.")
        self.start_button.set_sensitive(installed and self.cfg is not None and not busy and not paused)
        can_pause = self.cfg is not None and (paused or (busy and self.pause_state == "running"))
        self.pause_button.set_sensitive(can_pause)
        self.pause_button.set_label("Resume" if paused else "Pause")
        scheduled = self.timer.get("ActiveState") == "active"
        self.schedule_button.set_label("Turn Off" if scheduled else "Turn On…")
        self.schedule_button.set_sensitive(self.timer.get("LoadState") == "loaded" and not self.schedule_pending)
        self.add_button.set_sensitive(self.cfg is not None)
        self.render_locations(busy, paused)
        self.render_read_back(sum(self.unchecked.values()))

        done = latest_result == "ok"
        tray_state = (title, busy, failed, done, paused, can_pause)
        if self.tray is not None and tray_state != self.tray_state:
            self.tray.set_state(title, busy=busy, failed=failed, done=done, paused=paused, can_pause=can_pause)
            self.tray_state = tray_state

        if self.showing("activity"):
            self.render_activity()
        if self.showing("history"):
            self.render_history(busy, active, paused)

    def render_activity(self):
        activity = self.activity or "No backup activity yet."
        if self.journal:
            activity += "\n\nService journal\n───────────────\n" + self.journal
        if activity != self.activity_displayed:
            self.activity_displayed = activity
            selection = self.activity_table.get_selection()
            model, row = selection.get_selected()
            selected = model[row][4] if row is not None else None
            adjustment = self.activity_scroll.get_vadjustment()
            old_position = adjustment.get_value()
            self.activity_rows.clear()
            for line in reversed(activity.splitlines()[-300:]):
                if not line.strip():
                    continue
                event = activity_row(line)
                row = self.activity_rows.append((event.time, event.job, event.action, event.detail, event.raw,
                                                 GLib.markup_escape_text(event.raw)))
                if event.raw == selected:
                    selection.select_iter(row)
            if selection.get_selected()[1] is None and len(self.activity_rows):
                selection.select_path(Gtk.TreePath.new_first())
            if self.follow_activity.get_active():
                self.activity_table.scroll_to_cell(Gtk.TreePath.new_first(), None, True, 0, 0)
            else:
                adjustment.set_value(old_position)
        buffer = self.log.get_buffer()
        if buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) != activity:
            buffer.set_text(activity)
            if self.follow_activity.get_active():
                self.log.scroll_to_iter(buffer.get_end_iter(), 0, False, 0, 0)

    def render_history(self, busy, active, paused):
        signature = (self.history, busy, active, self.progress, paused)
        if signature != self.history_displayed:
            self.history_displayed = signature
            selection = self.history_table.get_selection()
            model, row = selection.get_selected()
            selected_start = model[row][0] if row is not None else None
            self.rows.clear()
            for position, (started, finished, result, summary) in enumerate(self.history):
                unfinished = "Interrupted"
                if position == 0 and busy:
                    unfinished = "Paused" if paused else "In progress"
                if position == 0 and active == "failed":
                    unfinished = "Failed"
                live = self.progress if position == 0 and busy and not finished else None
                value, text, extra = history_progress(result, live)
                description = summary or extra or ""
                if live is not None and summary:
                    description += "\n" + extra
                row = self.rows.append((started, finished or "-", RESULT_NAMES.get(result, unfinished),
                                        description, value, text, GLib.markup_escape_text(description)))
                if started == selected_start or selected_start is None and position == 0:
                    selection.select_iter(row)
            if not self.history:
                self.history_detail.set_text("No backup runs yet.")

    # ----- backup service

    def start_backup(self, _button):
        dialog = Gtk.MessageDialog(
            transient_for=self.window, modal=True, message_type=Gtk.MessageType.QUESTION,
            text="Start a backup to Proton Drive?",
        )
        dialog.format_secondary_text("This uploads every location and can run for several hours. You can pause it at any time.")
        dialog.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Back Up Now", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        accepted = dialog.run() == Gtk.ResponseType.OK
        dialog.destroy()
        if accepted:
            self.start_pending = True
            self.render()
            run_command(["systemctl", "--user", "start", "--no-block", BACKUP], self.backup_started)

    def backup_started(self, ok, _stdout, stderr):
        self.start_pending = False
        if not ok:
            self.message("The backup could not start.", stderr.strip() or "The backup service could not be started.")
        self.refresh()

    def toggle_read_back(self, switch, _property):
        if self.cfg is None:
            return
        try:
            control.set_read_back(self.cfg.state_dir, switch.get_active())
        except (OSError, SystemExit) as error:
            self.message("The setting could not be saved", str(error))
        self.render()

    def render_read_back(self, unchecked: int):
        """The switch follows the setting on disk; the text says what it costs and what is still unchecked."""
        enabled = self.cfg is None or control.read_back_enabled(self.cfg.state_dir)
        self.read_back_switch.handler_block(self.read_back_handler)
        self.read_back_switch.set_active(enabled)
        self.read_back_switch.handler_unblock(self.read_back_handler)
        self.read_back_switch.set_sensitive(self.cfg is not None)
        if enabled:
            text = ("On · every archive file is downloaded again after upload and compared. It proves that what is "
                    "in Proton Drive can be restored, and takes about four times as long as uploading alone.")
            if unchecked:
                text += f"\n{unchecked:,} files uploaded without this check are checked by the next backup."
        else:
            text = ("Off · archives are uploaded without being downloaded again. Faster, but a file that was stored "
                    "wrongly is only noticed when you restore. Turn it on and the next backup checks what was skipped."
                    + (f"\n{unchecked:,} archive files are not checked yet." if unchecked else ""))
        self.read_back_text.set_text(text)

    def toggle_schedule(self, _button):
        enabling = self.timer.get("ActiveState") != "active"
        if enabling:
            dialog = Gtk.MessageDialog(
                transient_for=self.window, modal=True, message_type=Gtk.MessageType.QUESTION,
                text="Turn on weekly Proton backups?",
            )
            dialog.format_secondary_text(
                "Backups will run Sundays at 03:00 local time. A missed run can start immediately. "
                "Locations that are turned off are not included."
            )
            dialog.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Turn On", Gtk.ResponseType.OK)
            accepted = dialog.run() == Gtk.ResponseType.OK
            dialog.destroy()
            if not accepted:
                return
        self.schedule_pending = True
        self.render()
        run_command(
            ["systemctl", "--user", "enable" if enabling else "disable", "--now", TIMER],
            self.schedule_changed,
        )

    def schedule_changed(self, ok, stdout, stderr):
        self.schedule_pending = False
        self.backup_started(ok, stdout, stderr)


def end_pause_at_login() -> None:
    """A pause does not outlast a restart or a new login: an unfinished backup must carry on by itself."""
    with contextlib.suppress(SystemExit, OSError, ValueError, KeyError, TypeError):
        directory = load_config(CONFIG).state_dir
        if control.pause_requested(directory):
            control.resume(directory, control.BACKUP_UNITS)


if __name__ == "__main__":
    background = "--background" in sys.argv
    if background:
        end_pause_at_login()
        # Runs after graphical login, when the desktop keyring is available. systemd coalesces starts.
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(
                ["systemctl", "--user", "start", "--no-block", "proton-cloud-push-resume.service"],
                capture_output=True, timeout=10,
            )
    sys.exit(Desktop(background=background).run([arg for arg in sys.argv if arg != "--background"]))
