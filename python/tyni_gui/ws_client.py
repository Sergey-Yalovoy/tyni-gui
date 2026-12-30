from __future__ import annotations

import json
import logging
from typing import Any, Callable

import gi

gi.require_version("Soup", "3.0")
from gi.repository import Gio, GLib, Soup

log = logging.getLogger(__name__)


def parse_stream_event(raw: str) -> dict[str, Any] | None:
    try:
        data = json.loads(raw)
    except Exception:
        return None
    if not isinstance(data, dict) or "type" not in data:
        return None
    return data


class DaemonWsClient:
    """Async WebSocket client for tynid `/ws/stream` using libsoup 3 on GLib MainLoop."""

    def __init__(
        self,
        url: str,
        api_key: str | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        on_closed: Callable[[], None] | None = None,
    ) -> None:
        self._url = url
        self._api_key = api_key
        self._on_event = on_event
        self._on_error = on_error
        self._on_closed = on_closed

        self._session = Soup.Session()
        self._conn: Soup.WebsocketConnection | None = None
        self._cancellable: Gio.Cancellable | None = None
        self._connect_gen: int = 0
        self._connecting = False
        self._closed_notified = False
        self._pending_start: dict[str, Any] | None = None
        self._pending_audio: list[bytes] = []
        self._finish_pending = False

    @property
    def is_connected(self) -> bool:
        return self._conn is not None and self._conn.get_state() == Soup.WebsocketState.OPEN

    def update_connection(self, url: str, api_key: str | None) -> None:
        self._url = url
        self._api_key = api_key

    def start(
        self,
        lang: str = "ru",
        beam: int = 4,
        low_cpu: bool = False,
        exclude_langs: list[str] | None = None,
        prompt: str | None = None,
    ) -> None:
        # Always start on a fresh socket so rapid restarts never reuse a closing connection.
        self.close()
        self._closed_notified = False
        self._finish_pending = False
        self._pending_audio.clear()
        self._pending_start = {
            "type": "start",
            "lang": lang,
            "beam": int(beam),
            "low_cpu": bool(low_cpu),
        }
        if exclude_langs is not None:
            self._pending_start["exclude_langs"] = list(exclude_langs)
        if prompt and prompt.strip():
            self._pending_start["prompt"] = prompt.strip()
        self._connecting = True
        self._connect_gen += 1
        gen = self._connect_gen
        cancellable = Gio.Cancellable()
        self._cancellable = cancellable
        msg = Soup.Message.new("GET", self._url)
        if self._api_key:
            msg.get_request_headers().append("Authorization", f"Bearer {self._api_key}")
        self._session.websocket_connect_async(
            msg,
            None,
            None,
            GLib.PRIORITY_DEFAULT,
            cancellable,
            lambda session, result, g=gen: self._on_connect_done(session, result, g),
        )

    def _on_connect_done(self, session: Soup.Session, result: Any, gen: int) -> None:
        if gen != self._connect_gen:
            try:
                stale_conn = session.websocket_connect_finish(result)
                stale_conn.close(Soup.WebsocketCloseCode.NORMAL, None)
            except Exception:
                pass
            return

        self._connecting = False
        self._cancellable = None
        try:
            conn = session.websocket_connect_finish(result)
        except GLib.Error as exc:
            if exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                return
            err = f"WebSocket connect failed ({self._url}): {exc.message}"
            log.warning("%s", err)
            if self._on_error:
                self._on_error(err)
            self._notify_closed()
            return
        except Exception as exc:
            err = f"WebSocket connect failed ({self._url}): {exc}"
            log.warning("%s", err)
            if self._on_error:
                self._on_error(err)
            self._notify_closed()
            return

        self._conn = conn
        conn.connect("message", self._on_message)
        conn.connect("error", self._on_ws_error)
        conn.connect("closed", self._on_ws_closed)

        if self._pending_start is not None:
            self._send_text(json.dumps(self._pending_start))
            self._pending_start = None

        if self._pending_audio:
            queued = self._pending_audio
            self._pending_audio = []
            for chunk in queued:
                self._send_binary(chunk)

        if self._finish_pending:
            self._finish_pending = False
            self._send_text(json.dumps({"type": "finish"}))

    def _on_message(self, conn: Soup.WebsocketConnection, msg_type: Soup.WebsocketDataType, message: GLib.Bytes) -> None:
        if conn is not self._conn:
            return
        if msg_type != Soup.WebsocketDataType.TEXT:
            return
        raw = message.get_data()
        if not raw:
            return
        ev = parse_stream_event(raw.decode("utf-8", errors="replace"))
        if ev is not None and self._on_event:
            self._on_event(ev)

    def _on_ws_error(self, conn: Soup.WebsocketConnection, err: Any) -> None:
        if conn is not self._conn:
            return
        if self._on_error:
            self._on_error(f"WebSocket error: {err}")

    def _on_ws_closed(self, conn: Soup.WebsocketConnection) -> None:
        if conn is not self._conn:
            return
        self._conn = None
        self._notify_closed()

    def _notify_closed(self) -> None:
        if not self._closed_notified:
            self._closed_notified = True
            if self._on_closed:
                self._on_closed()

    def send_pcm(self, chunk: bytes) -> None:
        if not chunk:
            return
        if self.is_connected:
            self._send_binary(chunk)
        elif self._connecting:
            # Cap queue at ~5s of 16 kHz f32 audio to avoid unbounded memory use.
            if len(self._pending_audio) < 50:
                self._pending_audio.append(chunk)

    def finish(self) -> None:
        if self.is_connected:
            self._send_text(json.dumps({"type": "finish"}))
        elif self._connecting:
            self._finish_pending = True

    def close(self) -> None:
        self._connect_gen += 1
        self._connecting = False
        cancellable = self._cancellable
        self._cancellable = None
        if cancellable is not None:
            cancellable.cancel()
        self._pending_audio.clear()
        self._pending_start = None
        self._finish_pending = False
        conn = self._conn
        self._conn = None
        if conn is not None and conn.get_state() == Soup.WebsocketState.OPEN:
            try:
                conn.close(Soup.WebsocketCloseCode.NORMAL, None)
            except Exception:
                pass

    def _send_text(self, text: str) -> None:
        if self._conn is not None:
            try:
                self._conn.send_text(text)
            except Exception as exc:
                if self._on_error:
                    self._on_error(f"WebSocket send_text error: {exc}")

    def _send_binary(self, data: bytes) -> None:
        if self._conn is not None:
            try:
                self._conn.send_binary(data)
            except Exception as exc:
                if self._on_error:
                    self._on_error(f"WebSocket send_binary error: {exc}")
