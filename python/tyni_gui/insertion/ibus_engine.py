"""Standalone IBus engine + D-Bus bridge for inline preedit & commit on Wayland.

Run with: `python3 -m tyni_gui.insertion.ibus_engine`
"""

from __future__ import annotations

import logging
import signal
import sys

import gi

gi.require_version("IBus", "1.0")
from gi.repository import GLib, Gio, IBus

from ..hotkeys import add_unix_signal
from .ibus_constants import (
    BRIDGE_BUS_NAME,
    BRIDGE_OBJ_PATH,
    IBUS_COMPONENT_NAME,
    IBUS_ENGINE_NAME,
)

log = logging.getLogger("tyni_ibus")

BRIDGE_XML = f"""
<node>
  <interface name="{BRIDGE_BUS_NAME}">
    <method name="SetPreedit">
      <arg type="s" name="text" direction="in"/>
    </method>
    <method name="ClearPreedit"/>
    <method name="CommitText">
      <arg type="s" name="text" direction="in"/>
    </method>
    <method name="IsEnabled">
      <arg type="b" name="enabled" direction="out"/>
    </method>
    <method name="Ping">
      <arg type="b" name="alive" direction="out"/>
    </method>
  </interface>
</node>
"""


class TyniIBusEngine(IBus.Engine):
    __gtype_name__ = "TyniIBusEngine"

    active_instance: "TyniIBusEngine | None" = None

    def __init__(self) -> None:
        super().__init__()
        self._enabled = False
        self._focused = False
        TyniIBusEngine.active_instance = self

    def do_enable(self) -> None:
        self._enabled = True
        TyniIBusEngine.active_instance = self
        log.debug("engine enabled")

    def do_disable(self) -> None:
        self._enabled = False
        self.clear_preedit()
        log.debug("engine disabled")

    def do_focus_in(self) -> None:
        self._focused = True
        TyniIBusEngine.active_instance = self

    def do_focus_out(self) -> None:
        self._focused = False
        self.clear_preedit()

    def do_process_key_event(self, _keyval: int, _keycode: int, _state: int) -> bool:
        # Pass all hardware key events straight through.
        return False

    def set_preedit(self, text: str) -> None:
        if not text:
            self.clear_preedit()
            return
        ibus_text = IBus.Text.new_from_string(text)
        attr_list = IBus.AttrList()
        attr_list.append(IBus.Attribute.new(IBus.AttrType.UNDERLINE, IBus.AttrUnderline.SINGLE, 0, len(text)))
        ibus_text.set_attributes(attr_list)
        self.update_preedit_text(ibus_text, len(text), True)

    def clear_preedit(self) -> None:
        empty = IBus.Text.new_from_string("")
        self.update_preedit_text(empty, 0, False)

    def commit(self, text: str) -> None:
        self.clear_preedit()
        if text:
            self.commit_text(IBus.Text.new_from_string(text))

    @property
    def is_ready(self) -> bool:
        return self._enabled


class BridgeService:
    def __init__(self, loop: GLib.MainLoop) -> None:
        self._loop = loop
        self._node_info = Gio.DBusNodeInfo.new_for_xml(BRIDGE_XML)
        self._reg_id = 0
        self._owner_id = Gio.bus_own_name(
            Gio.BusType.SESSION,
            BRIDGE_BUS_NAME,
            Gio.BusNameOwnerFlags.REPLACE,
            self._on_bus_acquired,
            None,
            self._on_name_lost,
        )

    def _on_bus_acquired(self, conn: Gio.DBusConnection, _name: str) -> None:
        iface_info = self._node_info.lookup_interface(BRIDGE_BUS_NAME)
        self._reg_id = conn.register_object(
            BRIDGE_OBJ_PATH,
            iface_info,
            self._on_method_call,
            None,
            None,
        )
        log.info("exported D-Bus bridge %s at %s", BRIDGE_BUS_NAME, BRIDGE_OBJ_PATH)

    def _on_name_lost(self, _conn: Gio.DBusConnection | None, name: str) -> None:
        log.warning("lost D-Bus name %s", name)

    def _on_method_call(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        _interface_name: str,
        method_name: str,
        params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        eng = TyniIBusEngine.active_instance
        if method_name == "Ping":
            invocation.return_value(GLib.Variant("(b)", (True,)))
            return
        if method_name == "IsEnabled":
            invocation.return_value(GLib.Variant("(b)", (bool(eng and eng.is_ready),)))
            return
        if method_name == "SetPreedit":
            text = params.unpack()[0]
            if eng is not None:
                eng.set_preedit(text)
            invocation.return_value(None)
            return
        if method_name == "ClearPreedit":
            if eng is not None:
                eng.clear_preedit()
            invocation.return_value(None)
            return
        if method_name == "CommitText":
            text = params.unpack()[0]
            if eng is not None:
                eng.commit(text)
            invocation.return_value(None)
            return
        invocation.return_dbus_error(
            "org.freedesktop.DBus.Error.UnknownMethod",
            f"Unknown method {method_name}",
        )

    def close(self) -> None:
        if self._owner_id:
            Gio.bus_unown_name(self._owner_id)
            self._owner_id = 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s: %(message)s")
    IBus.init()
    bus = IBus.Bus()
    if not bus.is_connected():
        log.error("IBus daemon is not connected")
        return 1

    factory = IBus.Factory.new(bus.get_connection())
    factory.add_engine(IBUS_ENGINE_NAME, TyniIBusEngine)

    component = IBus.Component.new(
        IBUS_COMPONENT_NAME,
        "tyni-gui Speech-to-Text Engine",
        "0.1.0",
        "GPL-3.0-or-later",
        "tyni-gui",
        "https://github.com/dkaraush/tinyasr",
        "",
        "tyni-gui",
    )
    engine_desc = IBus.EngineDesc.new(
        IBUS_ENGINE_NAME,
        "tyniASR Dictation",
        "Voice dictation engine powered by tinyasr",
        "other",
        "GPL-3.0-or-later",
        "tyni-gui",
        "audio-input-microphone-symbolic",
        "default",
    )
    component.add_engine(engine_desc)
    bus.register_component(component)
    bus.request_name(IBUS_COMPONENT_NAME, 0)
    log.info("registered IBus component %s with engine %s", IBUS_COMPONENT_NAME, IBUS_ENGINE_NAME)

    loop = GLib.MainLoop()
    bridge = BridgeService(loop)

    def _quit(*_args: object) -> bool:
        loop.quit()
        return GLib.SOURCE_REMOVE

    add_unix_signal(signal.SIGINT, _quit)
    add_unix_signal(signal.SIGTERM, _quit)
    bus.connect("disconnected", lambda _b: loop.quit())

    try:
        loop.run()
    finally:
        bridge.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
