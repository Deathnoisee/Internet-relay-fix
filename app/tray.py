"""Native Wayland StatusNotifierItem + DBusMenu tray + desktop notifications (Gio.DBus, stdlib/GTK only)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

from gi.repository import Gio, GLib

ICON_DIR = str(Path(__file__).resolve().parent / "icons")

SNI_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionMovieName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="Activate">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
    <method name="ContextMenu">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
    <method name="Scroll">
      <arg type="i" name="delta" direction="in"/>
      <arg type="s" name="orientation" direction="in"/>
    </method>
    <method name="ProvideXdgActivationToken">
      <arg type="s" name="token" direction="in"/>
    </method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewOverlayIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus">
      <arg type="s" name="status"/>
    </signal>
  </interface>
</node>
"""

MENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg type="i" name="parentId" direction="in"/>
      <arg type="i" name="recursionDepth" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="u" name="revision" direction="out"/>
      <arg type="(ia{sv}av)" name="layout" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="a(ia{sv})" name="properties" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="name" direction="in"/>
      <arg type="v" name="value" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="eventId" direction="in"/>
      <arg type="v" name="data" direction="in"/>
      <arg type="u" name="timestamp" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg type="a(isvu)" name="events" direction="in"/>
      <arg type="ai" name="idErrors" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg type="i" name="id" direction="in"/>
      <arg type="b" name="needUpdate" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="ai" name="updatesNeeded" direction="out"/>
      <arg type="ai" name="idErrors" direction="out"/>
    </method>
    <signal name="LayoutUpdated">
      <arg type="u" name="revision"/>
      <arg type="i" name="parent"/>
    </signal>
  </interface>
</node>
"""

SNI_PATH = "/StatusNotifierItem"
MENU_PATH = "/MenuBar"


class TrayService:
    """Exports StatusNotifierItem + DBusMenu to Noctalia/KDE tray hosts."""

    def __init__(
        self,
        on_activate: Callable[[], None],
        on_check: Callable[[], None],
        on_toggle_poe: Callable[[], None],
        on_toggle_deadlock: Callable[[], None],
        on_quit: Callable[[], None],
        on_launch_poe: Callable[[], None] | None = None,
        on_launch_deadlock: Callable[[], None] | None = None,
    ) -> None:
        self._on_activate = on_activate
        self._on_check = on_check
        self._on_toggle_poe = on_toggle_poe
        self._on_toggle_deadlock = on_toggle_deadlock
        self._on_quit = on_quit
        self._on_launch_poe = on_launch_poe
        self._on_launch_deadlock = on_launch_deadlock

        self._bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        self._conn: Gio.DBusConnection | None = None
        self._reg_ids: list[int] = []
        self._owner_id: int = 0
        self._watch_sub_id: int = 0
        self._rev: int = 1
        self._notif_id: int = 0

        self._state = {
            "poe_on": False,
            "poe_busy": False,
            "deadlock_on": False,
            "deadlock_busy": False,
            "probing": False,
            "visible": False,
            "tooltip": "Gaming Relay — Ready",
        }

    def start(self) -> None:
        self._conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        sni_info = Gio.DBusNodeInfo.new_for_xml(SNI_XML).interfaces[0]
        menu_info = Gio.DBusNodeInfo.new_for_xml(MENU_XML).interfaces[0]

        self._reg_ids.append(
            self._conn.register_object(
                SNI_PATH,
                sni_info,
                self._sni_method_call,
                self._sni_get_prop,
                None,
            )
        )
        self._reg_ids.append(
            self._conn.register_object(
                MENU_PATH,
                menu_info,
                self._menu_method_call,
                self._menu_get_prop,
                None,
            )
        )

        self._owner_id = Gio.bus_own_name_on_connection(
            self._conn,
            self._bus_name,
            Gio.BusNameOwnerFlags.NONE,
            lambda *_a: self._register_with_watcher(),
            None,
        )

        # Re-register automatically if Noctalia restarts
        self._watch_sub_id = self._conn.signal_subscribe(
            "org.freedesktop.DBus",
            "org.freedesktop.DBus",
            "NameOwnerChanged",
            "/org/freedesktop/DBus",
            "org.kde.StatusNotifierWatcher",
            Gio.DBusSignalFlags.NONE,
            self._on_watcher_changed,
        )

    def stop(self) -> None:
        if self._conn is not None:
            if self._watch_sub_id:
                self._conn.signal_unsubscribe(self._watch_sub_id)
                self._watch_sub_id = 0
            for rid in self._reg_ids:
                self._conn.unregister_object(rid)
            self._reg_ids.clear()
        if self._owner_id:
            Gio.bus_unown_name(self._owner_id)
            self._owner_id = 0

    def update(self, **kwargs: object) -> None:
        changed = False
        for k, v in kwargs.items():
            if k in self._state and self._state[k] != v:
                self._state[k] = v
                changed = True
        if not changed or self._conn is None:
            return
        self._rev += 1
        try:
            self._conn.emit_signal(None, SNI_PATH, "org.kde.StatusNotifierItem", "NewIcon", None)
            self._conn.emit_signal(None, SNI_PATH, "org.kde.StatusNotifierItem", "NewToolTip", None)
            self._conn.emit_signal(
                None,
                MENU_PATH,
                "com.canonical.dbusmenu",
                "LayoutUpdated",
                GLib.Variant("(ui)", (self._rev, 0)),
            )
        except GLib.Error:
            pass

    def send_notification(self, summary: str, body: str) -> None:
        if self._conn is None:
            return
        icon = "gaming-relay-active" if (self._state["poe_on"] or self._state["deadlock_on"]) else "gaming-relay-idle"
        try:
            res = self._conn.call_sync(
                "org.freedesktop.Notifications",
                "/org/freedesktop/Notifications",
                "org.freedesktop.Notifications",
                "Notify",
                GLib.Variant(
                    "(susssasa{sv}i)",
                    ("Gaming Relay", self._notif_id, icon, summary, body, [], {}, 6000),
                ),
                GLib.VariantType("(u)"),
                Gio.DBusCallFlags.NONE,
                1500,
                None,
            )
            self._notif_id = int(res.unpack()[0])
        except GLib.Error:
            pass

    def _on_watcher_changed(self, _conn, _sender, _path, _iface, _signal, params) -> None:
        _name, _old, new = params.unpack()
        if new:
            GLib.timeout_add(300, lambda: (self._register_with_watcher(), False)[1])

    def _register_with_watcher(self) -> None:
        if self._conn is None:
            return
        try:
            self._conn.call(
                "org.kde.StatusNotifierWatcher",
                "/StatusNotifierWatcher",
                "org.kde.StatusNotifierWatcher",
                "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (self._bus_name,)),
                None,
                Gio.DBusCallFlags.NONE,
                2000,
                None,
                None,
            )
        except GLib.Error:
            pass

    # ---- StatusNotifierItem handlers
    def _icon_name(self) -> str:
        if self._state["poe_on"] or self._state["deadlock_on"]:
            return "gaming-relay-active"
        return "gaming-relay-idle"

    def _sni_get_prop(self, _conn, _sender, _path, _iface, prop_name: str):
        empty_pix = GLib.Variant("a(iiay)", [])
        props = {
            "Category": GLib.Variant("s", "SystemServices"),
            "Id": GLib.Variant("s", "gaming-relay"),
            "Title": GLib.Variant("s", "Gaming Relay"),
            "Status": GLib.Variant("s", "Active"),
            "WindowId": GLib.Variant("i", 0),
            "IconName": GLib.Variant("s", self._icon_name()),
            "IconPixmap": empty_pix,
            "IconThemePath": GLib.Variant("s", ICON_DIR),
            "OverlayIconName": GLib.Variant("s", ""),
            "OverlayIconPixmap": empty_pix,
            "AttentionIconName": GLib.Variant("s", ""),
            "AttentionIconPixmap": empty_pix,
            "AttentionMovieName": GLib.Variant("s", ""),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", ("", [], "Gaming Relay", str(self._state["tooltip"]))),
            "ItemIsMenu": GLib.Variant("b", False),
            "Menu": GLib.Variant("o", MENU_PATH),
        }
        return props.get(prop_name)

    def _sni_method_call(self, _conn, _sender, _path, _iface, method: str, _params, inv: Gio.DBusMethodInvocation) -> None:
        if method == "Activate":
            GLib.idle_add(self._on_activate)
        elif method == "SecondaryActivate":
            GLib.idle_add(self._on_check)
        inv.return_value(None)

    # ---- DBusMenu handlers
    def _menu_items(self) -> list[tuple[int, dict[str, GLib.Variant]]]:
        check_lbl = "Checking Internet…" if self._state["probing"] else "Check Internet && Suggest"
        poe_lbl = "PoE 2 Relay: …" if self._state["poe_busy"] else ("PoE 2 Relay: ON" if self._state["poe_on"] else "PoE 2 Relay: OFF")
        dl_lbl = "Deadlock Relay: …" if self._state["deadlock_busy"] else ("Deadlock Relay: ON" if self._state["deadlock_on"] else "Deadlock Relay: OFF")
        win_lbl = "Hide Window" if self._state["visible"] else "Open Window"
        return [
            (1, {"label": GLib.Variant("s", check_lbl), "enabled": GLib.Variant("b", not self._state["probing"])}),
            (2, {
                "label": GLib.Variant("s", poe_lbl),
                "toggle-type": GLib.Variant("s", "checkmark"),
                "toggle-state": GLib.Variant("i", 1 if self._state["poe_on"] else 0),
                "enabled": GLib.Variant("b", not self._state["poe_busy"]),
            }),
            (3, {
                "label": GLib.Variant("s", dl_lbl),
                "toggle-type": GLib.Variant("s", "checkmark"),
                "toggle-state": GLib.Variant("i", 1 if self._state["deadlock_on"] else 0),
                "enabled": GLib.Variant("b", not self._state["deadlock_busy"]),
            }),
            (10, {"type": GLib.Variant("s", "separator")}),
            (11, {"label": GLib.Variant("s", "Launch PoE 2"), "enabled": GLib.Variant("b", True)}),
            (12, {"label": GLib.Variant("s", "Launch Deadlock"), "enabled": GLib.Variant("b", True)}),
            (4, {"type": GLib.Variant("s", "separator")}),
            (5, {"label": GLib.Variant("s", win_lbl), "enabled": GLib.Variant("b", True)}),
            (6, {"label": GLib.Variant("s", "Quit"), "enabled": GLib.Variant("b", True)}),
        ]

    def _menu_get_prop(self, _conn, _sender, _path, _iface, prop_name: str):
        props = {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", [ICON_DIR]),
        }
        return props.get(prop_name)

    def _menu_method_call(self, _conn, _sender, _path, _iface, method: str, params, inv: Gio.DBusMethodInvocation) -> None:
        items = self._menu_items()
        item_map = dict(items)
        if method == "GetLayout":
            children = [GLib.Variant("(ia{sv}av)", (iid, props, [])) for iid, props in items]
            root = (0, {"children-display": GLib.Variant("s", "submenu")}, children)
            inv.return_value(GLib.Variant("(u(ia{sv}av))", (self._rev, root)))
        elif method == "GetGroupProperties":
            ids, _prop_names = params.unpack()
            want = set(ids) if ids else set(item_map.keys())
            out = [(iid, props) for iid, props in items if iid in want]
            inv.return_value(GLib.Variant("(a(ia{sv}))", (out,)))
        elif method == "GetProperty":
            iid, name = params.unpack()
            val = item_map.get(iid, {}).get(name, GLib.Variant("s", ""))
            inv.return_value(GLib.Variant("(v)", (val,)))
        elif method == "Event":
            iid, ev_id, _data, _ts = params.unpack()
            if ev_id == "clicked":
                self._dispatch_menu_click(iid)
            inv.return_value(None)
        elif method == "EventGroup":
            events = params.unpack()[0]
            for iid, ev_id, _data, _ts in events:
                if ev_id == "clicked":
                    self._dispatch_menu_click(iid)
            inv.return_value(GLib.Variant("(ai)", ([],)))
        elif method == "AboutToShow":
            inv.return_value(GLib.Variant("(b)", (False,)))
        elif method == "AboutToShowGroup":
            inv.return_value(GLib.Variant("(aiai)", ([], [])))
        else:
            inv.return_value(None)

    def _dispatch_menu_click(self, iid: int) -> None:
        actions = {
            1: self._on_check,
            2: self._on_toggle_poe,
            3: self._on_toggle_deadlock,
            11: self._on_launch_poe,
            12: self._on_launch_deadlock,
            5: self._on_activate,
            6: self._on_quit,
        }
        fn = actions.get(iid)
        if fn is not None:
            GLib.idle_add(fn)
