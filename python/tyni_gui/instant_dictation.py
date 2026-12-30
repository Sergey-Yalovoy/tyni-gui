from __future__ import annotations

import logging
import time
from typing import Any, Callable

from gi.repository import GLib

from .audio import PipeWireRecorder
from .config import AppConfig, HistoryStore
from .dictionary import PersonalDictionary
from .insertion import InsertionManager
from .insertion.clipboard import send_notification
from .ws_client import DaemonWsClient

log = logging.getLogger(__name__)


class InstantDictationController:
    """Direct dictation into the active window using IBus preedit or clipboard fallback."""

    def __init__(
        self,
        cfg: AppConfig,
        history: HistoryStore,
        insertion: InsertionManager,
        on_state_change: Callable[[], None] | None = None,
        dictionary: PersonalDictionary | None = None,
    ) -> None:
        self._cfg = cfg
        self._history = history
        self._insertion = insertion
        self._on_state_change = on_state_change
        self._dictionary = dictionary

        self._recording = False
        self._supports_preedit = False
        self._detected_lang: str | None = None
        self._accumulated: list[str] = []
        self._last_partial = ""
        self._last_speech_ts = 0.0
        self._vad_timer_id: int | None = None

        self._recorder = PipeWireRecorder(
            on_chunk=self._on_audio_chunk,
            on_error=self._on_error,
            noise_filter=self._cfg.dictation.mic_noise_filter,
        )
        self._ws = DaemonWsClient(
            url=self._cfg.server.ws_url,
            api_key=self._cfg.server.normalized_api_key(),
            on_event=self._on_ws_event,
            on_error=self._on_error,
            on_closed=self._on_ws_closed,
        )

    @property
    def is_recording(self) -> bool:
        return self._recording

    def sync_config(self) -> None:
        self._recorder.set_noise_filter(self._cfg.dictation.mic_noise_filter)
        self._ws.update_connection(
            self._cfg.server.ws_url,
            self._cfg.server.normalized_api_key(),
        )

    def toggle(self) -> None:
        if self._recording:
            self.stop()
        else:
            self.start()

    def start(self) -> None:
        if self._recording:
            return
        self._recording = True
        self._supports_preedit = False
        self._detected_lang = None
        self._accumulated = []
        self._last_partial = ""
        self._last_speech_ts = time.monotonic()

        # Start audio + WebSocket before IBus activation so their startup overlaps.
        prompt = self._dictionary.prompt_string() if self._dictionary is not None else None
        self._ws.start(
            lang=self._cfg.dictation.default_lang,
            beam=self._cfg.models.beam,
            low_cpu=self._cfg.models.low_cpu,
            exclude_langs=self._cfg.dictation.exclude_langs,
            prompt=prompt,
        )
        self._recorder.start()

        backend = self._insertion.begin_session(prefer_preedit=True)
        self._supports_preedit = backend.supports_preedit
        if not self._supports_preedit:
            send_notification("Диктовка активна", "IBus недоступен — результат будет скопирован в буфер обмена")

        self._start_vad_timer()
        if self._on_state_change:
            self._on_state_change()

    def stop(self) -> None:
        if not self._recording:
            return
        self._recording = False
        self._stop_vad_timer()
        self._recorder.stop()
        self._ws.finish()
        if self._on_state_change:
            self._on_state_change()

    def cancel(self) -> None:
        self._recording = False
        self._stop_vad_timer()
        self._recorder.stop()
        self._ws.close()
        self._insertion.end_session()
        if self._on_state_change:
            self._on_state_change()

    def _on_audio_chunk(self, chunk: bytes, rms: float) -> None:
        if not self._recording:
            return
        if rms > 0.015:
            self._last_speech_ts = time.monotonic()
        self._ws.send_pcm(chunk)

    def _on_ws_event(self, ev: dict[str, Any]) -> None:
        etype = ev.get("type")
        if etype == "lang":
            lang = ev.get("lang")
            if lang:
                self._detected_lang = str(lang)
            return
        if etype == "partial":
            text = str(ev.get("text", "")).strip()
            if text and text != self._last_partial:
                self._last_speech_ts = time.monotonic()
            self._last_partial = text
            if self._supports_preedit:
                self._insertion.update_preedit(text)
            return
        if etype == "commit":
            text = str(ev.get("text", "")).strip()
            if self._dictionary is not None and text:
                text = self._dictionary.apply_replacements(text)
            self._last_partial = ""
            if text:
                self._last_speech_ts = time.monotonic()
                self._accumulated.append(text)
                if self._supports_preedit:
                    self._insertion.commit_text(text + " ")
            return
        if etype == "eou":
            p = float(ev.get("p", 0.0))
            vad_ms = int(self._cfg.dictation.vad_auto_stop_ms)
            if (
                self._cfg.dictation.activation == "toggle"
                and vad_ms > 0
                and p >= 0.75
                and self._recording
                and self._accumulated
            ):
                if (time.monotonic() - self._last_speech_ts) * 1000.0 >= max(1500, int(vad_ms * 0.75)):
                    self.stop()
            return
        if etype == "final":
            final_text = str(ev.get("text", "")).strip()
            if self._dictionary is not None and final_text:
                final_text = self._dictionary.apply_replacements(final_text)
            if not final_text:
                final_text = " ".join(self._accumulated).strip()
            if self._supports_preedit:
                if self._last_partial:
                    tail = self._last_partial
                    if self._dictionary is not None:
                        tail = self._dictionary.apply_replacements(tail)
                    self._insertion.commit_text(tail)
                    self._last_partial = ""
                else:
                    self._insertion.update_preedit("")
            elif final_text:
                self._insertion.commit_text(final_text)
            if final_text:
                lang = self._detected_lang or self._cfg.dictation.default_lang
                self._history.add(final_text, lang=lang, mode="instant")
            self._insertion.end_session()
            self._ws.close()
            if self._on_state_change:
                self._on_state_change()
            return
        if etype == "error":
            self._on_error(str(ev.get("message", "Unknown daemon error")))

    def _on_ws_closed(self) -> None:
        if self._recording:
            self.cancel()
        else:
            self._insertion.end_session()

    def _on_error(self, message: str) -> None:
        log.warning("instant dictation error: %s", message)
        send_notification("Ошибка диктовки", message[:100])

    def _start_vad_timer(self) -> None:
        self._stop_vad_timer()
        if self._cfg.dictation.activation != "toggle" or self._cfg.dictation.vad_auto_stop_ms <= 0:
            return
        self._vad_timer_id = GLib.timeout_add(300, self._check_vad_timeout)

    def _stop_vad_timer(self) -> None:
        if self._vad_timer_id is not None:
            GLib.source_remove(self._vad_timer_id)
            self._vad_timer_id = None

    def _check_vad_timeout(self) -> bool:
        if not self._recording:
            self._vad_timer_id = None
            return GLib.SOURCE_REMOVE
        idle_ms = (time.monotonic() - self._last_speech_ts) * 1000.0
        if idle_ms >= self._cfg.dictation.vad_auto_stop_ms and self._accumulated:
            self.stop()
            self._vad_timer_id = None
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE
