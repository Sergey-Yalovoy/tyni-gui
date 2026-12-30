from __future__ import annotations

import logging
import time

import gi

gi.require_version("IBus", "1.0")
from gi.repository import GLib, Gio, IBus

from .base import InsertionBackend
from .ibus_constants import BRIDGE_BUS_NAME, BRIDGE_OBJ_PATH, IBUS_ENGINE_NAME

log = logging.getLogger(__name__)


class IBusBackend(InsertionBackend):
    name = "ibus"
    supports_preedit = True

    def __init__(self) -> None:
        self._bus: IBus.Bus | None = None
        self._proxy: Gio.DBusProxy | None = None
        self._prev_engine: str | None = None
        self._active = False
        self._cooldown_until: float = 0.0

    def reset_backoff(self) -> None:
        self._cooldown_until = 0.0

    def _ensure_handles(self) -> bool:
        if self._bus is None or not self._bus.is_connected():
            try:
                IBus.init()
                self._bus = IBus.Bus()
            except Exception as exc:
                log.warning("IBus.Bus init failed: %s", exc)
                return False
        if not self._bus.is_connected():
            return False
        if self._proxy is None:
            try:
                self._proxy = Gio.DBusProxy.new_for_bus_sync(
                    Gio.BusType.SESSION,
                    Gio.DBusProxyFlags.NONE,
                    None,
                    BRIDGE_BUS_NAME,
                    BRIDGE_OBJ_PATH,
                    BRIDGE_BUS_NAME,
                    None,
                )
            except Exception as exc:
                log.warning("IBusBridge D-Bus proxy failed: %s", exc)
                return False
        return True

    def _call(self, method: str, params: GLib.Variant | None = None, timeout_ms: int = 400):
        if self._proxy is None:
            return None
        return self._proxy.call_sync(
            method,
            params,
            Gio.DBusCallFlags.NONE,
            timeout_ms,
            None,
        )

    def ping(self) -> bool:
        if not self._ensure_handles():
            return False
        try:
            res = self._call("Ping")
            return bool(res and res.unpack()[0])
        except Exception:
            return False

    def begin_session(self) -> bool:
        if time.monotonic() < self._cooldown_until:
            return False
        if not self.ping() or self._bus is None:
            return False

        try:
            current = self._bus.get_global_engine()
            curr_name = current.get_name() if current is not None else None
        except Exception:
            curr_name = None

        if curr_name and curr_name != IBUS_ENGINE_NAME:
            self._prev_engine = curr_name

        try:
            if curr_name != IBUS_ENGINE_NAME:
                ok = self._bus.set_global_engine(IBUS_ENGINE_NAME)
                if not ok:
                    log.info("IBus set_global_engine(%s) returned False", IBUS_ENGINE_NAME)
                    return False
        except Exception as exc:
            log.info("IBus set_global_engine(%s) failed: %s", IBUS_ENGINE_NAME, exc)
            return False

        # Wait briefly for GNOME/IBus to activate our engine.
        deadline = time.monotonic() + 0.15
        while time.monotonic() < deadline:
            try:
                res = self._call("IsEnabled", timeout_ms=200)
                if res and res.unpack()[0]:
                    self._active = True
                    self._cooldown_until = 0.0
                    return True
            except Exception:
                break
            time.sleep(0.03)

        log.info("IBus engine %s did not activate within 150ms; cooling down 60s and restoring previous layout", IBUS_ENGINE_NAME)
        self._cooldown_until = time.monotonic() + 60.0
        self._restore_engine()
        return False

    def update_preedit(self, text: str) -> None:
        if not self._active:
            return
        try:
            self._call("SetPreedit", GLib.Variant("(s)", (text,)))
        except Exception as exc:
            log.warning("IBus SetPreedit failed: %s", exc)

    def commit_text(self, text: str) -> bool:
        if not self._active:
            return False
        try:
            self._call("CommitText", GLib.Variant("(s)", (text,)))
            return True
        except Exception as exc:
            log.warning("IBus CommitText failed: %s", exc)
            return False

    def end_session(self) -> None:
        if self._proxy is not None:
            try:
                self._call("ClearPreedit", timeout_ms=200)
            except Exception:
                pass
        self._active = False
        self._restore_engine()

    def _restore_engine(self) -> None:
        prev = self._prev_engine
        self._prev_engine = None
        if prev and self._bus is not None and self._bus.is_connected():
            try:
                self._bus.set_global_engine(prev)
            except Exception as exc:
                log.warning("failed to restore IBus engine %s: %s", prev, exc)
