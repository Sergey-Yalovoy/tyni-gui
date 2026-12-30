from __future__ import annotations

import logging
import os
from typing import Any, Callable

from gi.repository import GLib, Gio

from .config import HistoryEntry

log = logging.getLogger(__name__)

SNI_PATH = "/StatusNotifierItem"
SNI_IFACE = "org.kde.StatusNotifierItem"
MENU_PATH = "/MenuBar"
MENU_IFACE = "com.canonical.dbusmenu"

SNI_XML = f"""
<node>
  <interface name="{SNI_IFACE}">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconName" type="s" access="read"/>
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
    <signal name="NewIcon"/>
    <signal name="NewStatus">
      <arg type="s" name="status"/>
    </signal>
    <signal name="NewToolTip"/>
  </interface>
</node>
"""

MENU_XML = f"""
<node>
  <interface name="{MENU_IFACE}">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <method name="GetLayout">
      <arg type="i" name="parentId" direction="in"/>
      <arg type="i" name="recursionDepth" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="u" name="revision" direction="out"/>
      <arg type="(ia{{sv}}av)" name="layout" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="a(ia{{sv}})" name="properties" direction="out"/>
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
    <method name="AboutToShow">
      <arg type="i" name="id" direction="in"/>
      <arg type="b" name="needUpdate" direction="out"/>
    </method>
    <signal name="LayoutUpdated">
      <arg type="u" name="revision"/>
      <arg type="i" name="parent"/>
    </signal>
  </interface>
</node>
"""


class StatusNotifierTray:
    """Native D-Bus StatusNotifierItem + dbusmenu tray icon for Ubuntu GNOME AppIndicator."""

    def __init__(
        self,
        on_popup: Callable[[], None],
        on_instant: Callable[[], None],
        on_stop: Callable[[], None],
        on_transcribe: Callable[[], None] = lambda: None,
        on_subtitles: Callable[[], None] = lambda: None,
        on_history: Callable[[], None] = lambda: None,
        on_settings: Callable[[], None] = lambda: None,
        on_set_lang: Callable[[str], None] = lambda _l: None,
        on_toggle_activation: Callable[[], None] = lambda: None,
        on_copy_history: Callable[[str], None] = lambda _t: None,
        on_clear_history: Callable[[], None] = lambda: None,
        on_quit: Callable[[], None] = lambda: None,
        get_state: Callable[[], dict[str, Any]] = lambda: {},
        get_history: Callable[[], list[HistoryEntry]] = lambda: [],
    ) -> None:
        self._on_popup = on_popup
        self._on_instant = on_instant
        self._on_stop = on_stop
        self._on_transcribe = on_transcribe
        self._on_subtitles = on_subtitles
        self._on_history = on_history
        self._on_settings = on_settings
        self._on_set_lang = on_set_lang
        self._on_toggle_activation = on_toggle_activation
        self._on_copy_history = on_copy_history
        self._on_clear_history = on_clear_history
        self._on_quit = on_quit
        self._get_state = get_state
        self._get_history = get_history

        self._bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        self._conn: Gio.DBusConnection | None = None
        self._owner_id = 0
        self._revision = 1
        self._icon_name = "audio-input-microphone-symbolic"
        self._tooltip = "tyni-gui (tinyasr)"
        self._history_map: dict[int, str] = {}

        self._sni_info = Gio.DBusNodeInfo.new_for_xml(SNI_XML)
        self._menu_info = Gio.DBusNodeInfo.new_for_xml(MENU_XML)

    def start(self) -> None:
        self._owner_id = Gio.bus_own_name(
            Gio.BusType.SESSION,
            self._bus_name,
            Gio.BusNameOwnerFlags.NONE,
            self._on_bus_acquired,
            self._on_name_acquired,
            None,
        )

    def _on_bus_acquired(self, conn: Gio.DBusConnection, _name: str) -> None:
        self._conn = conn
        conn.register_object(
            SNI_PATH,
            self._sni_info.lookup_interface(SNI_IFACE),
            self._on_sni_method,
            self._on_sni_get_prop,
            None,
        )
        conn.register_object(
            MENU_PATH,
            self._menu_info.lookup_interface(MENU_IFACE),
            self._on_menu_method,
            self._on_menu_get_prop,
            None,
        )

    def _on_name_acquired(self, conn: Gio.DBusConnection, name: str) -> None:
        try:
            conn.call_sync(
                "org.kde.StatusNotifierWatcher",
                "/StatusNotifierWatcher",
                "org.kde.StatusNotifierWatcher",
                "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (name,)),
                None,
                Gio.DBusCallFlags.NONE,
                2000,
                None,
            )
            log.info("registered StatusNotifierItem %s", name)
        except Exception as exc:
            log.warning("StatusNotifierWatcher registration skipped/failed: %s", exc)

    def update(self, icon_name: str | None = None, tooltip: str | None = None) -> None:
        if icon_name is not None:
            self._icon_name = icon_name
        if tooltip is not None:
            self._tooltip = tooltip
        self._revision += 1
        if self._conn is not None:
            try:
                self._conn.emit_signal(None, SNI_PATH, SNI_IFACE, "NewIcon", None)
                self._conn.emit_signal(None, SNI_PATH, SNI_IFACE, "NewToolTip", None)
                self._conn.emit_signal(
                    None,
                    MENU_PATH,
                    MENU_IFACE,
                    "LayoutUpdated",
                    GLib.Variant("(ui)", (self._revision, 0)),
                )
            except Exception:
                pass

    def _on_sni_get_prop(self, _conn, _sender, _path, _iface, prop_name: str):
        if prop_name == "Category":
            return GLib.Variant("s", "ApplicationStatus")
        if prop_name == "Id":
            return GLib.Variant("s", "tyni-gui")
        if prop_name == "Title":
            return GLib.Variant("s", "tyni-gui")
        if prop_name == "Status":
            return GLib.Variant("s", "Active")
        if prop_name == "IconName":
            return GLib.Variant("s", self._icon_name)
        if prop_name == "ToolTip":
            return GLib.Variant("(sa(iiay)ss)", ("", [], "tyni-gui", self._tooltip))
        if prop_name == "ItemIsMenu":
            return GLib.Variant("b", False)
        if prop_name == "Menu":
            return GLib.Variant("o", MENU_PATH)
        return None

    def _on_sni_method(self, _conn, _sender, _path, _iface, method_name: str, _params, invocation) -> None:
        if method_name == "Activate":
            GLib.idle_add(lambda: (self._on_popup(), GLib.SOURCE_REMOVE)[1])
            invocation.return_value(None)
            return
        if method_name == "SecondaryActivate":
            GLib.idle_add(lambda: (self._on_instant(), GLib.SOURCE_REMOVE)[1])
            invocation.return_value(None)
            return
        if method_name == "ContextMenu":
            invocation.return_value(None)
            return
        invocation.return_value(None)

    def _on_menu_get_prop(self, _conn, _sender, _path, _iface, prop_name: str):
        if prop_name == "Version":
            return GLib.Variant("u", 3)
        if prop_name == "TextDirection":
            return GLib.Variant("s", "ltr")
        if prop_name == "Status":
            return GLib.Variant("s", "normal")
        return None

    def _build_menu_items(self) -> list[tuple[int, dict[str, GLib.Variant], list[Any]]]:
        st = self._get_state()
        lang = st.get("lang", "ru")
        recording = bool(st.get("recording", False))
        activation = st.get("activation", "toggle")
        online = bool(st.get("daemon_online", False))
        status_label = "tynid: онлайн" if online else "tynid: офлайн"
        act_label = "Режим: Toggle (нажмите для PTT)" if activation == "toggle" else "Режим: Push-to-Talk (нажмите для Toggle)"

        def radio(item_id: int, label: str, active: bool):
            return (
                item_id,
                {
                    "label": GLib.Variant("s", label),
                    "toggle-type": GLib.Variant("s", "radio"),
                    "toggle-state": GLib.Variant("i", 1 if active else 0),
                },
                [],
            )

        def sep(item_id: int):
            return (item_id, {"type": GLib.Variant("s", "separator")}, [])

        def item(item_id: int, label: str, enabled: bool = True, visible: bool = True):
            return (
                item_id,
                {
                    "label": GLib.Variant("s", label),
                    "enabled": GLib.Variant("b", enabled),
                    "visible": GLib.Variant("b", visible),
                },
                [],
            )

        self._history_map.clear()
        hist_children = []
        entries = self._get_history()
        if not entries:
            hist_children.append(item(201, "(пусто)", enabled=False))
        else:
            for idx, entry in enumerate(entries[:10]):
                hid = 300 + idx
                self._history_map[hid] = entry.text
                preview = entry.text.replace("\n", " ")
                if len(preview) > 48:
                    preview = preview[:45] + "..."
                hist_children.append(item(hid, f"[{entry.lang}] {preview}"))
            hist_children.append(sep(298))
            hist_children.append(item(297, "Вся история…"))
            hist_children.append(item(299, "Очистить историю"))

        return [
            item(1, status_label, enabled=False),
            sep(2),
            item(10, "Диктовка (popup)"),
            item(11, "Мгновенная диктовка"),
            item(12, "Остановить запись", enabled=recording, visible=recording),
            item(13, "Транскрибация файлов…"),
            item(14, "Живые субтитры"),
            sep(20),
            radio(30, "Язык: Русский (ru)", lang == "ru"),
            radio(31, "Язык: English (en)", lang == "en"),
            radio(33, "Язык: Українська (uk)", lang == "uk"),
            radio(32, "Язык: Авто (tinylid)", lang == "auto"),
            sep(40),
            item(41, act_label),
            (
                50,
                {
                    "label": GLib.Variant("s", "Последние диктовки"),
                    "children-display": GLib.Variant("s", "submenu"),
                },
                hist_children,
            ),
            item(60, "Настройки…"),
            sep(90),
            item(99, "Выход"),
        ]

    def _to_variant_node(self, node: tuple[int, dict[str, GLib.Variant], list[Any]]) -> GLib.Variant:
        nid, props, children = node
        v_children = [self._to_variant_node(c) for c in children]
        return GLib.Variant("(ia{sv}av)", (nid, props, v_children))

    def _collect_menu_props(
        self,
        node: tuple[int, dict[str, GLib.Variant], list[Any]],
        out: dict[int, dict[str, GLib.Variant]],
    ) -> None:
        nid, props, children = node
        out[nid] = props
        for child in children:
            self._collect_menu_props(child, out)

    def _find_menu_node(
        self,
        node: tuple[int, dict[str, GLib.Variant], list[Any]],
        target_id: int,
    ) -> tuple[int, dict[str, GLib.Variant], list[Any]] | None:
        nid, _props, children = node
        if nid == target_id:
            return node
        for child in children:
            found = self._find_menu_node(child, target_id)
            if found is not None:
                return found
        return None

    def _on_menu_method(self, _conn, _sender, _path, _iface, method_name: str, params, invocation) -> None:
        if method_name == "GetLayout":
            parent_id = 0
            if params is not None:
                unpacked = params.unpack()
                if unpacked:
                    parent_id = int(unpacked[0])
            root = (0, {"children-display": GLib.Variant("s", "submenu")}, self._build_menu_items())
            target = root if parent_id == 0 else (self._find_menu_node(root, parent_id) or root)
            layout = self._to_variant_node(target)
            invocation.return_value(
                GLib.Variant.new_tuple(GLib.Variant.new_uint32(self._revision), layout)
            )
            return
        if method_name == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
            return
        if method_name == "GetGroupProperties":
            ids, prop_names = params.unpack()
            root = (0, {"children-display": GLib.Variant("s", "submenu")}, self._build_menu_items())
            props_map: dict[int, dict[str, GLib.Variant]] = {}
            self._collect_menu_props(root, props_map)
            wanted = set(prop_names) if prop_names else None
            result: list[tuple[int, dict[str, GLib.Variant]]] = []
            for raw_id in ids:
                iid = int(raw_id)
                if iid not in props_map:
                    continue
                item_props = props_map[iid]
                if wanted is not None:
                    item_props = {k: v for k, v in item_props.items() if k in wanted}
                result.append((iid, item_props))
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (result,)))
            return
        if method_name == "GetProperty":
            item_id, prop_name = params.unpack()
            root = (0, {"children-display": GLib.Variant("s", "submenu")}, self._build_menu_items())
            props_map = {}
            self._collect_menu_props(root, props_map)
            val = props_map.get(int(item_id), {}).get(str(prop_name), GLib.Variant("s", ""))
            invocation.return_value(GLib.Variant("(v)", (val,)))
            return
        if method_name == "Event":
            item_id, event_id, _data, _ts = params.unpack()
            if event_id == "clicked":
                GLib.idle_add(self._handle_click, int(item_id))
            invocation.return_value(None)
            return
        invocation.return_value(None)

    def _handle_click(self, item_id: int) -> bool:
        if item_id == 10:
            self._on_popup()
        elif item_id == 11:
            self._on_instant()
        elif item_id == 12:
            self._on_stop()
        elif item_id == 13:
            self._on_transcribe()
        elif item_id == 14:
            self._on_subtitles()
        elif item_id == 30:
            self._on_set_lang("ru")
        elif item_id == 31:
            self._on_set_lang("en")
        elif item_id == 33:
            self._on_set_lang("uk")
        elif item_id == 32:
            self._on_set_lang("auto")
        elif item_id == 41:
            self._on_toggle_activation()
        elif item_id == 60:
            self._on_settings()
        elif item_id == 297:
            self._on_history()
        elif item_id == 299:
            self._on_clear_history()
        elif item_id in self._history_map:
            self._on_copy_history(self._history_map[item_id])
        elif item_id == 99:
            self._on_quit()
        return GLib.SOURCE_REMOVE

    def close(self) -> None:
        if self._owner_id:
            Gio.bus_unown_name(self._owner_id)
            self._owner_id = 0
