from __future__ import annotations

import logging
import os
from typing import Callable

import gi
from gi.repository import GLib, Gio

try:
    gi.require_version("GLibUnix", "2.0")
    from gi.repository import GLibUnix
except (ValueError, ImportError):
    GLibUnix = None

log = logging.getLogger(__name__)


def add_unix_signal(signum: int, handler: Callable[..., bool]) -> int:
    if GLibUnix is not None:
        return GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, signum, handler)
    return GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signum, handler)

APP_BUS_NAME = "io.github.tyni_gui.App"
APP_OBJ_PATH = "/io/github/tyni_gui/App"

APP_DBUS_XML = f"""
<node>
  <interface name="{APP_BUS_NAME}">
    <method name="Trigger">
      <arg type="s" name="action" direction="in"/>
    </method>
    <method name="Ping">
      <arg type="b" name="alive" direction="out"/>
    </method>
  </interface>
</node>
"""

SHORTCUT_SPECS = [
    ("dictate-popup", "Popup Dictation (tyni-gui)", "<Super><Alt>d"),
    ("dictate-instant", "Instant Dictation (tyni-gui)", "<Super><Alt>space"),
    ("live-subtitles", "Live Subtitles (tyni-gui)", "<Super><Alt>s"),
]


class DbusTriggerService:
    """Exports `io.github.tyni_gui.App.Trigger(action)` for CLI / GNOME Custom Shortcuts."""

    def __init__(self, on_trigger: Callable[[str], None]) -> None:
        self._on_trigger = on_trigger
        self._node_info = Gio.DBusNodeInfo.new_for_xml(APP_DBUS_XML)
        self._owner_id = Gio.bus_own_name(
            Gio.BusType.SESSION,
            APP_BUS_NAME,
            Gio.BusNameOwnerFlags.REPLACE,
            self._on_bus_acquired,
            None,
            None,
        )

    def _on_bus_acquired(self, conn: Gio.DBusConnection, _name: str) -> None:
        iface = self._node_info.lookup_interface(APP_BUS_NAME)
        conn.register_object(APP_OBJ_PATH, iface, self._on_method_call, None, None)
        log.info("exported D-Bus trigger service %s at %s", APP_BUS_NAME, APP_OBJ_PATH)

    def _on_method_call(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        method_name: str,
        params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        if method_name == "Ping":
            invocation.return_value(GLib.Variant("(b)", (True,)))
            return
        if method_name == "Trigger":
            action = str(params.unpack()[0]).strip().lower()
            GLib.idle_add(self._dispatch, action)
            invocation.return_value(None)
            return
        invocation.return_dbus_error(
            "org.freedesktop.DBus.Error.UnknownMethod",
            f"Unknown method {method_name}",
        )

    def _dispatch(self, action: str) -> bool:
        self._on_trigger(action)
        return GLib.SOURCE_REMOVE

    def close(self) -> None:
        if self._owner_id:
            Gio.bus_unown_name(self._owner_id)
            self._owner_id = 0


class PortalGlobalShortcuts:
    """Integrates with `org.freedesktop.portal.GlobalShortcuts` on Wayland."""

    APP_ID = "io.github.tyni_gui"
    PORTAL_NAME = "org.freedesktop.portal.Desktop"
    PORTAL_PATH = "/org/freedesktop/portal/desktop"
    REGISTRY_IFACE = "org.freedesktop.host.portal.Registry"
    PORTAL_IFACE = "org.freedesktop.portal.GlobalShortcuts"
    REQ_IFACE = "org.freedesktop.portal.Request"

    def __init__(
        self,
        on_activated: Callable[[str], None],
        on_deactivated: Callable[[str], None],
    ) -> None:
        self._on_activated = on_activated
        self._on_deactivated = on_deactivated
        self._conn: Gio.DBusConnection | None = None
        self._private_conn = False
        self._proxy: Gio.DBusProxy | None = None
        self._session_handle: str | None = None
        self._subs: list[int] = []
        self._token_seq = 0

    def _next_token(self, prefix: str) -> str:
        self._token_seq += 1
        return f"tyni_{prefix}_{os.getpid()}_{self._token_seq}"

    def _open_bus_connection(self) -> tuple[Gio.DBusConnection, bool]:
        try:
            addr = Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION, None)
            conn = Gio.DBusConnection.new_for_address_sync(
                addr,
                Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
                | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
                None,
                None,
            )
            return conn, True
        except Exception as exc:
            log.debug("private session D-Bus connection unavailable, falling back to shared: %s", exc)
            return Gio.bus_get_sync(Gio.BusType.SESSION, None), False

    def start(self) -> None:
        try:
            self._conn, self._private_conn = self._open_bus_connection()
            self._register_host_app()
            self._proxy = Gio.DBusProxy.new_sync(
                self._conn,
                Gio.DBusProxyFlags.NONE,
                None,
                self.PORTAL_NAME,
                self.PORTAL_PATH,
                self.PORTAL_IFACE,
                None,
            )
            self._subs.append(
                self._conn.signal_subscribe(
                    self.PORTAL_NAME,
                    self.PORTAL_IFACE,
                    "Activated",
                    self.PORTAL_PATH,
                    None,
                    Gio.DBusSignalFlags.NONE,
                    self._handle_activated,
                )
            )
            self._subs.append(
                self._conn.signal_subscribe(
                    self.PORTAL_NAME,
                    self.PORTAL_IFACE,
                    "Deactivated",
                    self.PORTAL_PATH,
                    None,
                    Gio.DBusSignalFlags.NONE,
                    self._handle_deactivated,
                )
            )
            self._create_session()
        except Exception as exc:
            log.warning("GlobalShortcuts portal unavailable (CLI `tyni trigger` still works): %s", exc)

    def _register_host_app(self) -> None:
        if self._conn is None:
            return
        try:
            self._conn.call_sync(
                self.PORTAL_NAME,
                self.PORTAL_PATH,
                self.REGISTRY_IFACE,
                "Register",
                GLib.Variant("(sa{sv})", (self.APP_ID, {})),
                None,
                Gio.DBusCallFlags.NONE,
                2000,
                None,
            )
            log.debug("registered host app id %s with portal registry", self.APP_ID)
        except Exception as exc:
            log.debug("portal Registry.Register skipped/failed for %s: %s", self.APP_ID, exc)

    def _expected_request_path(self, handle_token: str) -> str | None:
        if self._conn is None:
            return None
        get_unique_name = getattr(self._conn, "get_unique_name", None)
        if not callable(get_unique_name):
            return None
        unique = get_unique_name()
        if not unique:
            return None
        sender = str(unique).lstrip(":").replace(".", "_")
        return f"/org/freedesktop/portal/desktop/request/{sender}/{handle_token}"

    def _unsubscribe_id(self, sub_id: int) -> None:
        if not sub_id or self._conn is None:
            return
        try:
            self._conn.signal_unsubscribe(sub_id)
        except Exception:
            pass
        if sub_id in self._subs:
            self._subs.remove(sub_id)

    def _subscribe_request(self, req_path: str, callback: Callable[[int, dict], None]) -> int:
        if self._conn is None:
            return 0
        sub_holder: list[int] = []

        def _on_response(_conn, _sender, _path, _iface, _signal, params) -> None:
            if sub_holder:
                self._unsubscribe_id(sub_holder[0])
            code, results = params.unpack()
            callback(int(code), dict(results))

        sub_id = self._conn.signal_subscribe(
            self.PORTAL_NAME,
            self.REQ_IFACE,
            "Response",
            req_path,
            None,
            Gio.DBusSignalFlags.NONE,
            _on_response,
        )
        sub_holder.append(sub_id)
        self._subs.append(sub_id)
        return sub_id

    def _create_session(self) -> None:
        if self._proxy is None:
            return
        handle_token = self._next_token("req")
        session_token = self._next_token("sess")
        opts = {
            "handle_token": GLib.Variant("s", handle_token),
            "session_handle_token": GLib.Variant("s", session_token),
        }
        expected_path = self._expected_request_path(handle_token)
        pre_sub = self._subscribe_request(expected_path, self._on_session_created) if expected_path else 0
        try:
            res = self._proxy.call_sync(
                "CreateSession",
                GLib.Variant("(a{sv})", (opts,)),
                Gio.DBusCallFlags.NONE,
                3000,
                None,
            )
            req_path = res.unpack()[0]
            if not expected_path:
                self._subscribe_request(req_path, self._on_session_created)
            elif req_path != expected_path:
                self._unsubscribe_id(pre_sub)
                self._subscribe_request(req_path, self._on_session_created)
        except Exception as exc:
            self._unsubscribe_id(pre_sub)
            log.warning("GlobalShortcuts CreateSession failed: %s", exc)

    def _on_session_created(self, code: int, results: dict) -> None:
        if code != 0:
            log.info("GlobalShortcuts CreateSession declined/failed (code=%s)", code)
            return
        self._session_handle = results.get("session_handle")
        if not self._session_handle:
            log.warning("GlobalShortcuts CreateSession returned no session_handle")
            return
        log.info("GlobalShortcuts session created: %s", self._session_handle)
        self._bind_shortcuts()

    def _bind_shortcuts(self) -> None:
        if self._proxy is None or not self._session_handle:
            return
        shortcuts = [
            (
                sid,
                {
                    "description": GLib.Variant("s", desc),
                    "preferred_trigger": GLib.Variant("s", trig),
                },
            )
            for sid, desc, trig in SHORTCUT_SPECS
        ]
        handle_token = self._next_token("bind")
        opts = {"handle_token": GLib.Variant("s", handle_token)}
        expected_path = self._expected_request_path(handle_token)
        pre_sub = self._subscribe_request(expected_path, self._on_shortcuts_bound) if expected_path else 0
        try:
            res = self._proxy.call_sync(
                "BindShortcuts",
                GLib.Variant("(oa(sa{sv})sa{sv})", (self._session_handle, shortcuts, "", opts)),
                Gio.DBusCallFlags.NONE,
                3000,
                None,
            )
            req_path = res.unpack()[0]
            if not expected_path:
                self._subscribe_request(req_path, self._on_shortcuts_bound)
            elif req_path != expected_path:
                self._unsubscribe_id(pre_sub)
                self._subscribe_request(req_path, self._on_shortcuts_bound)
        except Exception as exc:
            self._unsubscribe_id(pre_sub)
            log.warning("GlobalShortcuts BindShortcuts failed: %s", exc)

    def _on_shortcuts_bound(self, code: int, results: dict) -> None:
        if code != 0:
            log.info("GlobalShortcuts BindShortcuts returned code=%s", code)
            return
        log.info("GlobalShortcuts bound: %s", results.get("shortcuts", []))

    def _handle_activated(self, _conn, _sender, _path, _iface, _signal, params) -> None:
        session_handle, shortcut_id, _ts, _opts = params.unpack()
        if self._session_handle and session_handle != self._session_handle:
            return
        GLib.idle_add(self._emit_activated, str(shortcut_id))

    def _handle_deactivated(self, _conn, _sender, _path, _iface, _signal, params) -> None:
        session_handle, shortcut_id, _ts, _opts = params.unpack()
        if self._session_handle and session_handle != self._session_handle:
            return
        GLib.idle_add(self._emit_deactivated, str(shortcut_id))

    def _emit_activated(self, shortcut_id: str) -> bool:
        self._on_activated(shortcut_id)
        return GLib.SOURCE_REMOVE

    def _emit_deactivated(self, shortcut_id: str) -> bool:
        self._on_deactivated(shortcut_id)
        return GLib.SOURCE_REMOVE

    def close(self) -> None:
        if self._conn is not None:
            for sub_id in self._subs:
                try:
                    self._conn.signal_unsubscribe(sub_id)
                except Exception:
                    pass
            if self._private_conn:
                try:
                    self._conn.close_sync(None)
                except Exception:
                    pass
        self._subs.clear()
        self._conn = None
        self._private_conn = False
        self._session_handle = None
