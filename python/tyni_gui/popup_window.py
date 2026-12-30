from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from .audio import PipeWireRecorder
from .buffer_controller import BufferState
from .config import AppConfig, HistoryStore
from .dictionary import PersonalDictionary
from .insertion import InsertionManager
from .insertion.clipboard import send_notification
from .llm_polish import LlmPolishClient
from .sherpa_asr import SherpaAsrClient
from .ws_client import DaemonWsClient

log = logging.getLogger(__name__)

_MAX_REFINE_PCM_BYTES = 120 * 16_000 * 4  # cap at 120 s of 16 kHz mono f32 (~7.7 MB)


class PopupDictationWindow(Adw.Window):
    """Two-step 'macOS-style' popup dictation window with live streaming and safe editing."""

    def __init__(
        self,
        app: Adw.Application,
        cfg: AppConfig,
        history: HistoryStore,
        insertion: InsertionManager,
        on_state_change: Callable[[], None] | None = None,
        dictionary: PersonalDictionary | None = None,
        sherpa_asr: SherpaAsrClient | None = None,
        llm_polisher: LlmPolishClient | None = None,
    ) -> None:
        super().__init__(application=app, title="tyni-gui Диктовка")
        self._cfg = cfg
        self._history = history
        self._insertion = insertion
        self._on_state_change = on_state_change
        self._dictionary = dictionary
        self._sherpa_asr = sherpa_asr
        self._llm_polisher = llm_polisher
        self._run_pcm = bytearray()
        self._refine_gen = 0
        self._polish_gen = 0

        self.set_default_size(560, 230)
        self.set_resizable(True)
        self.set_hide_on_close(True)

        self._state = BufferState()
        self._syncing_buffer = False
        self._syncing = False
        self._recording = False
        self._finishing = False
        self._detected_lang: str | None = None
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

        self._build_ui()
        self.connect("close-request", self._on_close_request)

    def _build_ui(self) -> None:
        toolbar_view = Adw.ToolbarView()
        self.set_content(toolbar_view)

        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        toolbar_view.add_top_bar(header)

        # Language selector
        self._lang_model = Gtk.StringList.new(["RU", "EN", "UK", "Auto"])
        self._lang_codes = ["ru", "en", "uk", "auto"]
        self._lang_dropdown = Gtk.DropDown(model=self._lang_model)
        self._sync_lang_dropdown()
        self._lang_dropdown.connect("notify::selected", self._on_lang_changed)
        header.pack_start(self._lang_dropdown)

        # Record / Stop toggle button
        self._rec_btn = Gtk.Button(label="Запись")
        self._rec_btn.set_icon_name("audio-input-microphone-symbolic")
        self._rec_btn.add_css_class("suggested-action")
        self._rec_btn.connect("clicked", lambda _b: self.toggle_recording())
        header.pack_start(self._rec_btn)

        # Insert button
        self._insert_btn = Gtk.Button(label="Вставить")
        self._insert_btn.add_css_class("suggested-action")
        self._insert_btn.connect("clicked", lambda _b: self.commit_and_close())
        header.pack_end(self._insert_btn)

        self._polish_btn = Gtk.Button(label="✨")
        self._polish_btn.set_tooltip_text("Причесать текст через LLM (vLLM / Ollama)")
        self._polish_btn.add_css_class("flat")
        self._polish_btn.set_visible(self._cfg.llm.provider != "off")
        self._polish_btn.connect("clicked", lambda _b: self._trigger_llm_polish(manual=True))
        header.pack_end(self._polish_btn)

        # Main text area
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        body.set_margin_top(10)
        body.set_margin_bottom(10)
        body.set_margin_start(12)
        body.set_margin_end(12)
        toolbar_view.set_content(body)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        body.append(scrolled)

        self._text_view = Gtk.TextView()
        self._text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self._text_view.set_left_margin(10)
        self._text_view.set_right_margin(10)
        self._text_view.set_top_margin(8)
        self._text_view.set_bottom_margin(8)
        self._buffer = self._text_view.get_buffer()
        self._buffer.connect("changed", self._on_buffer_changed)
        scrolled.set_child(self._text_view)

        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self._text_view.add_controller(key_ctrl)

        win_key_ctrl = Gtk.EventControllerKey()
        win_key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(win_key_ctrl)

        # Footer: level meter + status hint
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        body.append(footer)

        self._level = Gtk.LevelBar()
        self._level.set_min_value(0.0)
        self._level.set_max_value(1.0)
        self._level.set_size_request(110, -1)
        self._level.set_hexpand(False)
        footer.append(self._level)

        self._status_label = Gtk.Label(label="Enter — вставить · Shift+Enter — перенос · Esc — отмена")
        self._status_label.add_css_class("dim-label")
        self._status_label.set_hexpand(True)
        self._status_label.set_xalign(1.0)
        self._status_label.set_ellipsize(Pango.EllipsizeMode.END)
        footer.append(self._status_label)

    def _sync_lang_dropdown(self) -> None:
        self._syncing = True
        try:
            lang = self._cfg.dictation.default_lang
            idx = self._lang_codes.index(lang) if lang in self._lang_codes else 0
            self._lang_dropdown.set_selected(idx)
        finally:
            self._syncing = False

    def sync_config(self) -> None:
        self._sync_lang_dropdown()
        self._recorder.set_noise_filter(self._cfg.dictation.mic_noise_filter)
        self._polish_btn.set_visible(self._cfg.llm.provider != "off")
        self._ws.update_connection(
            self._cfg.server.ws_url,
            self._cfg.server.normalized_api_key(),
        )

    @property
    def is_recording(self) -> bool:
        return self._recording

    def open_and_start(self, clear: bool = True) -> None:
        self._sync_lang_dropdown()
        if clear:
            self._set_buffer_text("", cursor=0)
            self._state = BufferState()
        self.present()
        self._text_view.grab_focus()
        if not self._recording:
            self.start_recording()

    def toggle_recording(self) -> None:
        if self._recording:
            self.stop_recording()
        else:
            self.start_recording()

    def start_recording(self) -> None:
        if self._recording:
            return
        self._refine_gen += 1
        self._polish_gen += 1
        self._polish_btn.set_sensitive(True)
        self._run_pcm.clear()
        self._recording = True
        self._finishing = False
        self._detected_lang = None
        self._last_speech_ts = time.monotonic()

        cursor = self._get_cursor_offset()
        self._state.begin_run(cursor_pos=cursor)

        lang = self._cfg.dictation.default_lang
        prompt = self._dictionary.prompt_string() if self._dictionary is not None else None
        self._ws.start(
            lang=lang,
            beam=self._cfg.models.beam,
            low_cpu=self._cfg.models.low_cpu,
            exclude_langs=self._cfg.dictation.exclude_langs,
            prompt=prompt,
        )
        self._recorder.start()

        self._rec_btn.set_label("Стоп")
        self._rec_btn.set_icon_name("media-playback-stop-symbolic")
        self._rec_btn.remove_css_class("suggested-action")
        self._rec_btn.add_css_class("destructive-action")
        self._status_label.set_label(f"Слушаю ({lang})…")

        self._start_vad_timer()
        if self._on_state_change:
            self._on_state_change()

    def stop_recording(self) -> None:
        if not self._recording:
            return
        self._recording = False
        self._finishing = True
        self._stop_vad_timer()
        self._recorder.stop()
        self._level.set_value(0.0)
        self._ws.finish()

        self._rec_btn.set_label("Запись")
        self._rec_btn.set_icon_name("audio-input-microphone-symbolic")
        self._rec_btn.remove_css_class("destructive-action")
        self._rec_btn.add_css_class("suggested-action")
        self._status_label.set_label("Финализация…")

        if self._on_state_change:
            self._on_state_change()

    def cancel_and_close(self) -> None:
        self._refine_gen += 1
        self._polish_gen += 1
        self._polish_btn.set_sensitive(True)
        self._run_pcm.clear()
        self._recording = False
        self._finishing = False
        self._stop_vad_timer()
        self._recorder.stop()
        self._ws.close()
        self._state.end_run()
        self._level.set_value(0.0)
        self.set_visible(False)
        if self._on_state_change:
            self._on_state_change()

    def commit_and_close(self) -> None:
        self._refine_gen += 1
        self._polish_gen += 1
        self._polish_btn.set_sensitive(True)
        self._run_pcm.clear()
        if self._recording:
            self.stop_recording()
        text = self._get_buffer_text().strip()
        lang = self._detected_lang or self._cfg.dictation.default_lang
        if (
            text
            and self._dictionary is not None
            and self._cfg.dictation.auto_learn_dictionary
            and self._state.run_dirty
        ):
            try:
                learned, promoted = self._dictionary.record_corrections_with_rules(
                    self._state.raw_baseline_text,
                    text,
                    promote_threshold=max(1, int(self._cfg.dictation.auto_replace_threshold)),
                )
                if promoted:
                    w, r = promoted[0]
                    log.info("auto-promoted replacement rules: %s", promoted)
                    send_notification("Автозамена добавлена", f"{w} => {r}")
                elif learned:
                    log.info("auto-learned dictionary terms: %s", learned)
                    send_notification("Словарь пополнен", ", ".join(learned[:5]))
            except Exception as exc:
                log.warning("failed to update dictionary from edits: %s", exc)
        self._state.end_run()
        self._ws.close()
        self._level.set_value(0.0)
        self.set_visible(False)
        if self._on_state_change:
            self._on_state_change()

        if text:
            self._history.add(text, lang=lang, mode="popup")
            # Give GNOME Wayland ~120 ms to return focus to the previous window.
            GLib.timeout_add(120, self._deferred_insert, text)

    def _deferred_insert(self, text: str) -> bool:
        self._insertion.insert_once(text)
        return GLib.SOURCE_REMOVE

    def _on_audio_chunk(self, chunk: bytes, rms: float) -> None:
        if not self._recording:
            return
        self._level.set_value(min(1.0, rms * 6.0))
        if rms > 0.015:
            self._last_speech_ts = time.monotonic()
        if self._cfg.asr_refine.popup_second_pass != "off":
            if len(self._run_pcm) + len(chunk) <= _MAX_REFINE_PCM_BYTES:
                self._run_pcm.extend(chunk)
        self._ws.send_pcm(chunk)

    def _apply_dict_rules(self, text: str) -> str:
        if self._dictionary is not None and text:
            return self._dictionary.apply_replacements(text)
        return text

    def _on_ws_event(self, ev: dict[str, Any]) -> None:
        etype = ev.get("type")
        if etype == "lang":
            lang = ev.get("lang")
            if lang:
                self._detected_lang = str(lang)
                self._status_label.set_label(f"Язык: {lang}")
            return
        if etype == "partial":
            text = str(ev.get("text", ""))
            if text.strip():
                self._last_speech_ts = time.monotonic()
            self._state.on_partial(text)
            self._set_buffer_text(self._state.text, cursor=self._state.cursor)
            return
        if etype == "commit":
            text = self._apply_dict_rules(str(ev.get("text", "")))
            self._last_speech_ts = time.monotonic()
            self._state.on_commit(text)
            self._set_buffer_text(self._state.text, cursor=self._state.cursor)
            return
        if etype == "replace":
            text = self._apply_dict_rules(str(ev.get("text", "")))
            if self._state.on_replace(text) is not None:
                self._set_buffer_text(self._state.text, cursor=self._state.cursor)
            return
        if etype == "eou":
            p = float(ev.get("p", 0.0))
            vad_ms = int(self._cfg.dictation.vad_auto_stop_ms)
            if (
                self._cfg.dictation.activation == "toggle"
                and vad_ms > 0
                and p >= 0.75
                and self._recording
                and self._state.has_committed_in_run
            ):
                if (time.monotonic() - self._last_speech_ts) * 1000.0 >= max(1500, int(vad_ms * 0.75)):
                    self.stop_recording()
            return
        if etype == "final":
            self._finishing = False
            engine = self._cfg.asr_refine.popup_second_pass
            if (
                engine != "off"
                and self._sherpa_asr is not None
                and len(self._run_pcm) >= 6400
                and not self._state.run_dirty
            ):
                self._run_second_pass_refine(engine, bytes(self._run_pcm))
                return
            if (
                self._cfg.llm.auto_polish_popup
                and self._cfg.llm.provider != "off"
                and self._llm_polisher is not None
                and not self._state.run_dirty
            ):
                self._trigger_llm_polish(manual=False)
                return
            self._state.end_run()
            self._status_label.set_label("Enter — вставить · Shift+Enter — перенос · Esc — отмена")
            return
        if etype == "error":
            self._on_error(str(ev.get("message", "Unknown daemon error")))

    def _run_second_pass_refine(self, engine: str, pcm_bytes: bytes) -> None:
        assert self._sherpa_asr is not None
        self._refine_gen += 1
        gen = self._refine_gen
        sherpa = self._sherpa_asr
        label = "GigaAM v3" if engine == "gigaam_v3" else "Parakeet v3"
        t0 = time.monotonic()
        log.info("popup second-pass start: engine=%s bytes=%d", engine, len(pcm_bytes))
        self._status_label.set_label(f"Чистовой проход ({label})…")

        def _work() -> None:
            refined: str | None = None
            err: str | None = None
            try:
                resp = sherpa.transcribe_pcm(engine, pcm_bytes)
                refined = str(resp.get("text", "")).strip()
            except Exception as exc:
                err = str(exc)

            elapsed_ms = (time.monotonic() - t0) * 1000.0

            def _done() -> bool:
                if gen != self._refine_gen:
                    return GLib.SOURCE_REMOVE
                if err is not None:
                    log.warning("popup second-pass refine failed (%.0fms): %s", elapsed_ms, err)
                    self._state.end_run()
                    self._status_label.set_label(f"2-й проход: {err[:48]}")
                    if self.is_visible():
                        self.queue_draw()
                    return GLib.SOURCE_REMOVE
                log.info(
                    "popup second-pass done: engine=%s elapsed=%.0fms chars=%d dirty=%s",
                    engine,
                    elapsed_ms,
                    len(refined or ""),
                    self._state.run_dirty,
                )
                if refined and not self._state.run_dirty:
                    final_txt = self._apply_dict_rules(refined)
                    if self._state.on_replace(final_txt) is not None:
                        self._set_buffer_text(self._state.text, cursor=self._state.cursor)
                if (
                    self._cfg.llm.auto_polish_popup
                    and self._cfg.llm.provider != "off"
                    and self._llm_polisher is not None
                    and not self._state.run_dirty
                ):
                    self._trigger_llm_polish(manual=False)
                    if self.is_visible():
                        self.queue_draw()
                    return GLib.SOURCE_REMOVE
                self._state.end_run()
                self._status_label.set_label("Enter — вставить · Shift+Enter — перенос · Esc — отмена")
                if self.is_visible():
                    self.queue_draw()
                return GLib.SOURCE_REMOVE

            GLib.idle_add(_done)

        threading.Thread(target=_work, daemon=True).start()

    def _trigger_llm_polish(self, manual: bool = True) -> None:
        if self._llm_polisher is None or self._cfg.llm.provider == "off":
            return
        text = self._get_buffer_text().strip() if manual else self._state.current_run_text
        if not text:
            if not manual:
                self._state.end_run()
            return
        if manual:
            self._refine_gen += 1
        self._polish_gen += 1
        gen = self._polish_gen
        polisher = self._llm_polisher
        llm_cfg = self._cfg.llm
        t0 = time.monotonic()
        log.info("popup llm polish start: provider=%s manual=%s chars=%d", llm_cfg.provider, manual, len(text))
        self._polish_btn.set_sensitive(False)
        self._status_label.set_label("Очистка текста (LLM)…")

        def _work() -> None:
            polished: str | None = None
            err: str | None = None
            try:
                polished = polisher.polish(text, llm_cfg)
            except Exception as exc:
                err = str(exc)

            elapsed_ms = (time.monotonic() - t0) * 1000.0

            def _done() -> bool:
                if gen != self._polish_gen:
                    return GLib.SOURCE_REMOVE
                self._polish_btn.set_sensitive(True)
                if err is not None:
                    log.warning("LLM polish failed (%.0fms): %s", elapsed_ms, err)
                    if not manual:
                        self._state.end_run()
                    self._status_label.set_label(f"LLM: {err[:52]}")
                    if self.is_visible():
                        self.queue_draw()
                    return GLib.SOURCE_REMOVE
                log.info(
                    "popup llm polish done: provider=%s elapsed=%.0fms chars=%d manual=%s",
                    llm_cfg.provider,
                    elapsed_ms,
                    len(polished or ""),
                    manual,
                )
                if polished and (manual or not self._state.run_dirty):
                    final_txt = self._apply_dict_rules(polished)
                    if manual:
                        self._set_buffer_text(final_txt, cursor=len(final_txt))
                        self._state.set_programmatic_text(final_txt, len(final_txt))
                    elif self._state.on_replace(final_txt) is not None:
                        self._set_buffer_text(self._state.text, cursor=self._state.cursor)
                if not manual:
                    self._state.end_run()
                self._status_label.set_label("Enter — вставить · Shift+Enter — перенос · Esc — отмена")
                if self.is_visible():
                    self.queue_draw()
                return GLib.SOURCE_REMOVE

            GLib.idle_add(_done)

        threading.Thread(target=_work, daemon=True).start()

    def _on_ws_closed(self) -> None:
        if self._recording:
            self._recording = False
            self._stop_vad_timer()
            self._recorder.stop()
            self._rec_btn.set_label("Запись")
            self._rec_btn.set_icon_name("audio-input-microphone-symbolic")
            self._rec_btn.remove_css_class("destructive-action")
            self._rec_btn.add_css_class("suggested-action")
            if self._on_state_change:
                self._on_state_change()
        if self._finishing:
            self._finishing = False
            self._state.end_run()
            self._status_label.set_label("Enter — вставить · Shift+Enter — перенос · Esc — отмена")

    def _on_error(self, message: str) -> None:
        log.warning("popup error: %s", message)
        self._status_label.set_label(f"Ошибка: {message[:60]}")

    def _on_lang_changed(self, _dropdown: Gtk.DropDown, _pspec: Any) -> None:
        if self._syncing:
            return
        idx = self._lang_dropdown.get_selected()
        if 0 <= idx < len(self._lang_codes):
            self._cfg.dictation.default_lang = self._lang_codes[idx]
            try:
                self._cfg.save()
            except Exception:
                pass
            if self._on_state_change:
                self._on_state_change()

    def _on_key_pressed(self, _ctrl: Gtk.EventControllerKey, keyval: int, _keycode: int, state: Gdk.ModifierType) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.cancel_and_close()
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            shift_held = bool(state & Gdk.ModifierType.SHIFT_MASK)
            if shift_held:
                return False
            self.commit_and_close()
            return True
        return False

    def _on_close_request(self, _win: Gtk.Window) -> bool:
        self.cancel_and_close()
        return True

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
        if idle_ms >= self._cfg.dictation.vad_auto_stop_ms and self._state.has_committed_in_run:
            self.stop_recording()
            self._vad_timer_id = None
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _get_buffer_text(self) -> str:
        start, end = self._buffer.get_bounds()
        return self._buffer.get_text(start, end, False)

    def _get_cursor_offset(self) -> int:
        mark = self._buffer.get_insert()
        return self._buffer.get_iter_at_mark(mark).get_offset()

    def _set_buffer_text(self, text: str, cursor: int | None = None) -> None:
        self._syncing_buffer = True
        try:
            self._buffer.set_text(text)
            if cursor is not None:
                it = self._buffer.get_iter_at_offset(max(0, min(len(text), cursor)))
                self._buffer.place_cursor(it)
        finally:
            self._syncing_buffer = False

    def _on_buffer_changed(self, _buf: Gtk.TextBuffer) -> None:
        if self._syncing_buffer:
            return
        self._state.apply_user_edit(self._get_buffer_text(), self._get_cursor_offset())
