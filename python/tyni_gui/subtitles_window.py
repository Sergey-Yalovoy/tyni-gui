from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk

from .audio import AudioDevice, list_pipewire_devices
from .audio_recorder import RECORD_FORMAT_OPTIONS
from .config import AppConfig, format_display_path, format_lang_list, parse_lang_list
from .dictionary import PersonalDictionary
from .diarization import DiarizationClient
from .insertion.clipboard import copy_to_clipboard
from .subtitles_controller import SOURCE_OPTIONS, SubtitlesSessionController, format_subtitles_status
from .subtitles_model import SubtitlesTranscript
from .translation import ArgosTranslationClient

log = logging.getLogger(__name__)

LANG_OPTIONS = [("auto", "Авто"), ("ru", "RU"), ("en", "EN"), ("uk", "UK")]
DIARIZE_LIVE_OPTIONS = [
    ("off", "Спикеры: Выкл"),
    ("timbre", "Спикеры: Тембр"),
    ("neural", "Спикеры: Нейросеть"),
]
TRANS_MODE_OPTIONS = [
    ("off", "Перевод: Выкл"),
    ("both", "Оригинал + перевод"),
    ("translated_only", "Только перевод"),
]
TRANS_TARGET_OPTIONS = [("ru", "→ RU"), ("en", "→ EN"), ("uk", "→ UK")]
EXPORT_STYLE_OPTIONS = [
    ("plain", "Сплошной текст"),
    ("formatted", "Оформленный текст"),
    ("cues", "Построчно (как сейчас)"),
]

__all__ = ["SubtitlesWindow", "format_subtitles_status"]


class SubtitlesWindow(Gtk.Window):
    """Compact translucent floating live subtitles window for GNOME Wayland."""

    def __init__(
        self,
        app: Gtk.Application,
        cfg: AppConfig,
        on_state_change: Callable[[], None] | None = None,
        translator: ArgosTranslationClient | None = None,
        diarizer: DiarizationClient | None = None,
        on_open_in_transcribe: Callable[[Path], None] | None = None,
        dictionary: PersonalDictionary | None = None,
    ) -> None:
        super().__init__(application=app, title="tyni-gui — Живые субтитры")
        self._cfg = cfg
        self._translator = translator
        self._on_open_in_transcribe = on_open_in_transcribe
        self._transcript = SubtitlesTranscript()
        self._session = SubtitlesSessionController(
            cfg=cfg,
            transcript=self._transcript,
            translator=translator,
            diarizer=diarizer,
            dictionary=dictionary,
            on_captions_changed=self._render_captions,
            on_status=self._set_status_text,
            on_recording_saved=self._on_recording_saved,
            on_state_change=on_state_change,
        )
        self._last_recording_path: Path | None = None
        self._syncing = False
        self._selected_sink_id: str | None = None
        self._selected_source_id: str | None = None
        self._sink_devices: list[AudioDevice] = []
        self._source_devices: list[AudioDevice] = []
        self._size_save_timer_id: int | None = None
        self._config_save_timer_id: int | None = None
        self._pending_scroll_bottom = False

        # Incremental Gtk.TextBuffer rendering state.
        self._partial_mark: Gtk.TextMark | None = None
        self._rendered_cue_count: int = 0
        self._rendered_key: tuple[bool, str] | None = None
        self._showing_placeholder: bool = True

        self._css_provider = Gtk.CssProvider()
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display,
                self._css_provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )

        self.set_decorated(True)
        self.set_resizable(True)
        self.set_size_request(480, 130)
        init_w = max(480, min(2400, int(self._cfg.subtitles.window_width)))
        init_h = max(130, min(1400, int(self._cfg.subtitles.window_height)))
        self.set_default_size(init_w, init_h)
        self.set_hide_on_close(True)
        self.add_css_class("tyni-subtitles-window")

        self._build_ui()
        self._apply_css()
        self._refresh_devices()
        self._render_captions(full=True)
        self.connect("notify::default-width", self._on_window_size_changed)
        self.connect("notify::default-height", self._on_window_size_changed)
        self.connect("close-request", self._on_close_request)

    def _build_ui(self) -> None:
        title_handle = Gtk.WindowHandle()
        title_handle.add_css_class("tyni-subtitles-titlebar")
        self.set_titlebar(title_handle)

        # Compact control bar inside native draggable titlebar (preserves 8-edge Wayland resize)
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        bar.add_css_class("tyni-subtitles-bar")
        title_handle.set_child(bar)

        self._toggle_btn = Gtk.Button()
        self._toggle_btn.set_icon_name("media-playback-start-symbolic")
        self._toggle_btn.set_tooltip_text("Запустить / остановить субтитры")
        self._toggle_btn.add_css_class("flat")
        self._toggle_btn.connect("clicked", lambda _b: self.start() if not self.is_running else self.stop())
        bar.append(self._toggle_btn)

        self._source_dropdown = Gtk.DropDown(
            model=Gtk.StringList.new([label for _, label in SOURCE_OPTIONS])
        )
        self._source_dropdown.set_tooltip_text("Источник звука")
        self._source_dropdown.connect("notify::selected", self._on_source_changed)
        bar.append(self._source_dropdown)

        self._lang_dropdown = Gtk.DropDown(
            model=Gtk.StringList.new([label for _, label in LANG_OPTIONS])
        )
        self._lang_dropdown.set_tooltip_text("Язык распознавания")
        self._lang_dropdown.connect("notify::selected", self._on_lang_changed)
        bar.append(self._lang_dropdown)

        self._trans_mode_dropdown = Gtk.DropDown(
            model=Gtk.StringList.new([label for _, label in TRANS_MODE_OPTIONS])
        )
        self._trans_mode_dropdown.set_tooltip_text("Офлайн-автоперевод субтитров")
        self._trans_mode_dropdown.connect("notify::selected", self._on_trans_mode_changed)
        bar.append(self._trans_mode_dropdown)

        self._trans_target_dropdown = Gtk.DropDown(
            model=Gtk.StringList.new([label for _, label in TRANS_TARGET_OPTIONS])
        )
        self._trans_target_dropdown.set_tooltip_text("Целевой язык перевода")
        self._trans_target_dropdown.connect("notify::selected", self._on_trans_target_changed)
        bar.append(self._trans_target_dropdown)

        self._status_label = Gtk.Label(label="Остановлено")
        self._status_label.set_hexpand(True)
        self._status_label.set_xalign(0.0)
        self._status_label.set_ellipsize(3)
        self._status_label.add_css_class("tyni-subtitles-meta")
        bar.append(self._status_label)

        prefs_btn = Gtk.MenuButton()
        prefs_btn.set_icon_name("emblem-system-symbolic")
        prefs_btn.set_tooltip_text("Внешний вид и устройства")
        prefs_btn.add_css_class("flat")
        prefs_btn.set_popover(self._build_settings_popover())
        bar.append(prefs_btn)

        self._to_transcribe_btn = Gtk.Button.new_from_icon_name("document-send-symbolic")
        self._to_transcribe_btn.set_tooltip_text("Открыть последнюю запись в транскрибации файлов")
        self._to_transcribe_btn.add_css_class("flat")
        self._to_transcribe_btn.set_visible(False)
        self._to_transcribe_btn.connect("clicked", lambda _b: self._open_last_recording_in_transcribe())
        bar.append(self._to_transcribe_btn)

        self._open_rec_dir_btn = Gtk.Button.new_from_icon_name("folder-open-symbolic")
        self._open_rec_dir_btn.set_tooltip_text("Открыть папку с записью")
        self._open_rec_dir_btn.add_css_class("flat")
        self._open_rec_dir_btn.set_visible(False)
        self._open_rec_dir_btn.connect("clicked", lambda _b: self._open_last_recording_folder())
        bar.append(self._open_rec_dir_btn)

        copy_btn = Gtk.Button.new_from_icon_name("edit-copy-symbolic")
        copy_btn.set_tooltip_text("Копировать транскрипт")
        copy_btn.add_css_class("flat")
        copy_btn.connect("clicked", lambda _b: self._copy_transcript())
        bar.append(copy_btn)

        save_btn = Gtk.Button.new_from_icon_name("document-save-symbolic")
        save_btn.set_tooltip_text("Сохранить (.srt / .txt)")
        save_btn.add_css_class("flat")
        save_btn.connect("clicked", lambda _b: self._open_save_dialog())
        bar.append(save_btn)

        clear_btn = Gtk.Button.new_from_icon_name("edit-clear-symbolic")
        clear_btn.set_tooltip_text("Очистить субтитры")
        clear_btn.add_css_class("flat")
        clear_btn.connect("clicked", lambda _b: self._clear_transcript())
        bar.append(clear_btn)

        close_btn = Gtk.Button.new_from_icon_name("window-close-symbolic")
        close_btn.set_tooltip_text("Закрыть")
        close_btn.add_css_class("flat")
        close_btn.connect("clicked", lambda _b: self.hide_and_stop())
        bar.append(close_btn)

        # Scrollable full-session transcript with smart sticky auto-scroll
        overlay = Gtk.Overlay()
        self.set_child(overlay)

        self._scrolled = Gtk.ScrolledWindow()
        self._scrolled.set_hexpand(True)
        self._scrolled.set_vexpand(True)
        self._scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._scrolled.add_css_class("tyni-subtitles-scroll")
        overlay.set_child(self._scrolled)

        self._text_view = Gtk.TextView()
        self._text_view.set_editable(False)
        self._text_view.set_cursor_visible(False)
        self._text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self._text_view.set_left_margin(12)
        self._text_view.set_right_margin(12)
        self._text_view.set_top_margin(6)
        self._text_view.set_bottom_margin(10)
        self._text_view.add_css_class("tyni-subtitles-text")
        self._text_buffer = self._text_view.get_buffer()
        self._partial_mark = self._text_buffer.create_mark(
            "partial-start",
            self._text_buffer.get_end_iter(),
            True,
        )
        self._scrolled.set_child(self._text_view)

        self._jump_bottom_btn = Gtk.Button(label="↓ Вниз")
        self._jump_bottom_btn.set_halign(Gtk.Align.END)
        self._jump_bottom_btn.set_valign(Gtk.Align.END)
        self._jump_bottom_btn.set_margin_end(12)
        self._jump_bottom_btn.set_margin_bottom(10)
        self._jump_bottom_btn.add_css_class("pill")
        self._jump_bottom_btn.add_css_class("osd")
        self._jump_bottom_btn.set_visible(False)
        self._jump_bottom_btn.connect("clicked", lambda _b: self._scroll_to_bottom())
        overlay.add_overlay(self._jump_bottom_btn)

        vadj = self._scrolled.get_vadjustment()
        if vadj is not None:
            vadj.connect("value-changed", self._on_scroll_changed)

        self._sync_controls_from_config()

    def _build_settings_popover(self) -> Gtk.Popover:
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_size_request(290, -1)
        pop.set_child(box)

        # Font size
        font_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        font_lbl = Gtk.Label(label="Шрифт (px)")
        font_lbl.set_xalign(0.0)
        font_lbl.set_hexpand(True)
        font_row.append(font_lbl)
        self._font_spin = Gtk.SpinButton.new_with_range(12, 36, 1)
        self._font_spin.connect("value-changed", self._on_font_changed)
        font_row.append(self._font_spin)
        box.append(font_row)

        # Opacity
        op_lbl = Gtk.Label(label="Непрозрачность фона")
        op_lbl.set_xalign(0.0)
        box.append(op_lbl)
        self._opacity_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.25, 1.0, 0.05)
        self._opacity_scale.set_draw_value(True)
        self._opacity_scale.connect("value-changed", self._on_opacity_changed)
        box.append(self._opacity_scale)

        # Speaker labels
        self._speaker_check = Gtk.CheckButton(label="Подписи [Я] / [Система] / [Спикер N]")
        self._speaker_check.connect("toggled", self._on_speakers_toggled)
        box.append(self._speaker_check)

        # Live speaker diarization mode
        diar_lbl = Gtk.Label(label="Разделение спикеров (live)")
        diar_lbl.set_xalign(0.0)
        box.append(diar_lbl)
        self._diarize_mode_dropdown = Gtk.DropDown(
            model=Gtk.StringList.new([lbl for _, lbl in DIARIZE_LIVE_OPTIONS])
        )
        self._diarize_mode_dropdown.connect("notify::selected", self._on_diarize_mode_changed)
        box.append(self._diarize_mode_dropdown)

        # Parallel audio recording
        self._record_audio_check = Gtk.CheckButton(label="Записывать аудио параллельно")
        self._record_audio_check.connect("toggled", self._on_record_audio_toggled)
        box.append(self._record_audio_check)

        self._record_fmt_dropdown = Gtk.DropDown(
            model=Gtk.StringList.new([lbl for _, lbl in RECORD_FORMAT_OPTIONS])
        )
        self._record_fmt_dropdown.connect("notify::selected", self._on_record_fmt_changed)
        box.append(self._record_fmt_dropdown)

        rec_dir_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._record_dir_label = Gtk.Label()
        self._record_dir_label.set_xalign(0.0)
        self._record_dir_label.set_hexpand(True)
        self._record_dir_label.set_ellipsize(2)  # Pango.EllipsizeMode.MIDDLE
        self._record_dir_label.add_css_class("dim-label")
        rec_dir_row.append(self._record_dir_label)

        rec_dir_btn = Gtk.Button(label="Папка…")
        rec_dir_btn.connect("clicked", lambda _b: self._pick_record_dir())
        rec_dir_row.append(rec_dir_btn)
        box.append(rec_dir_row)

        # Flexible comma-separated exclusion list for auto-detection
        excl_lbl = Gtk.Label(label="Исключить языки из авто")
        excl_lbl.set_xalign(0.0)
        box.append(excl_lbl)
        self._excl_langs_entry = Gtk.Entry()
        self._excl_langs_entry.set_placeholder_text("через запятую, напр. uk, be")
        self._excl_langs_entry.connect("changed", self._on_excl_langs_changed)
        self._excl_langs_entry.connect("activate", lambda _e: self._apply_excl_langs_if_needed())
        pop.connect("closed", lambda _p: self._apply_excl_langs_if_needed())
        box.append(self._excl_langs_entry)

        box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        # Export format & markers
        exp_lbl = Gtk.Label(label="Выгрузка (Копировать / Сохранить)")
        exp_lbl.set_xalign(0.0)
        box.append(exp_lbl)
        self._export_style_dropdown = Gtk.DropDown(
            model=Gtk.StringList.new([lbl for _, lbl in EXPORT_STYLE_OPTIONS])
        )
        self._export_style_dropdown.connect("notify::selected", self._on_export_style_changed)
        box.append(self._export_style_dropdown)

        self._export_speakers_check = Gtk.CheckButton(label="Подписи [Я] / [Система] в выгрузке")
        self._export_speakers_check.connect("toggled", self._on_export_option_toggled)
        box.append(self._export_speakers_check)

        self._export_ts_check = Gtk.CheckButton(label="Таймкоды [HH:MM:SS] в выгрузке")
        self._export_ts_check.connect("toggled", self._on_export_option_toggled)
        box.append(self._export_ts_check)

        self._export_trans_check = Gtk.CheckButton(label="Включать перевод в выгрузку")
        self._export_trans_check.connect("toggled", self._on_export_option_toggled)
        box.append(self._export_trans_check)

        box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        # Devices
        sink_lbl = Gtk.Label(label="Устройство вывода (Система)")
        sink_lbl.set_xalign(0.0)
        box.append(sink_lbl)
        self._sink_dropdown = Gtk.DropDown(model=Gtk.StringList.new(["По умолчанию"]))
        self._sink_dropdown.connect("notify::selected", self._on_sink_device_changed)
        box.append(self._sink_dropdown)

        src_lbl = Gtk.Label(label="Микрофон")
        src_lbl.set_xalign(0.0)
        box.append(src_lbl)
        self._mic_dropdown = Gtk.DropDown(model=Gtk.StringList.new(["По умолчанию"]))
        self._mic_dropdown.connect("notify::selected", self._on_mic_device_changed)
        box.append(self._mic_dropdown)

        refresh_btn = Gtk.Button(label="Обновить устройства")
        refresh_btn.connect("clicked", lambda _b: self._refresh_devices())
        box.append(refresh_btn)

        hint = Gtk.Label(label="GNOME Wayland: ПКМ / Alt+Space → Поверх всех окон")
        hint.set_wrap(True)
        hint.set_xalign(0.0)
        hint.add_css_class("dim-label")
        box.append(hint)

        return pop

    def _apply_css(self) -> None:
        opacity = max(0.25, min(1.0, float(self._cfg.subtitles.opacity)))
        font_size = max(12, min(36, int(self._cfg.subtitles.font_size)))
        css = f"""
        window.tyni-subtitles-window {{
            background-color: rgba(16, 18, 22, {opacity:.2f});
            border: 1px solid rgba(255, 255, 255, 0.14);
            border-radius: 12px;
        }}
        .tyni-subtitles-titlebar {{
            background: transparent;
            box-shadow: none;
            border: none;
            min-height: 0;
            padding: 6px 10px 4px 10px;
        }}
        scrolledwindow.tyni-subtitles-scroll {{
            background: transparent;
        }}
        textview.tyni-subtitles-text,
        textview.tyni-subtitles-text text {{
            background-color: transparent;
            color: #ffffff;
            font-size: {font_size}px;
            font-weight: 500;
        }}
        .tyni-subtitles-meta {{
            color: rgba(255, 255, 255, 0.72);
            font-size: 12px;
        }}
        .tyni-subtitles-bar button {{
            color: rgba(255, 255, 255, 0.90);
        }}
        """
        self._css_provider.load_from_string(css)

    def _sync_controls_from_config(self) -> None:
        self._syncing = True
        try:
            src_codes = [c for c, _ in SOURCE_OPTIONS]
            s_idx = src_codes.index(self._cfg.subtitles.source) if self._cfg.subtitles.source in src_codes else 0
            self._source_dropdown.set_selected(s_idx)

            lang_codes = [c for c, _ in LANG_OPTIONS]
            l_idx = lang_codes.index(self._cfg.subtitles.lang) if self._cfg.subtitles.lang in lang_codes else 0
            self._lang_dropdown.set_selected(l_idx)

            tm_codes = [c for c, _ in TRANS_MODE_OPTIONS]
            tm_idx = tm_codes.index(self._cfg.translation.display_mode) if self._cfg.translation.display_mode in tm_codes else 0
            self._trans_mode_dropdown.set_selected(tm_idx)

            tt_codes = [c for c, _ in TRANS_TARGET_OPTIONS]
            tt_idx = tt_codes.index(self._cfg.translation.target_lang) if self._cfg.translation.target_lang in tt_codes else 0
            self._trans_target_dropdown.set_selected(tt_idx)
            self._trans_target_dropdown.set_visible(self._cfg.translation.is_enabled)

            self._font_spin.set_value(max(12, min(36, int(self._cfg.subtitles.font_size))))
            self._opacity_scale.set_value(max(0.25, min(1.0, float(self._cfg.subtitles.opacity))))
            self._speaker_check.set_active(bool(self._cfg.subtitles.show_speaker_labels))

            dm_codes = [c for c, _ in DIARIZE_LIVE_OPTIONS]
            dm_idx = dm_codes.index(self._cfg.diarization.live_mode) if self._cfg.diarization.live_mode in dm_codes else 0
            self._diarize_mode_dropdown.set_selected(dm_idx)

            self._record_audio_check.set_active(bool(self._cfg.subtitles.record_audio))
            rf_codes = [c for c, _ in RECORD_FORMAT_OPTIONS]
            rf_idx = rf_codes.index(self._cfg.subtitles.record_format) if self._cfg.subtitles.record_format in rf_codes else 0
            self._record_fmt_dropdown.set_selected(rf_idx)
            self._record_fmt_dropdown.set_sensitive(bool(self._cfg.subtitles.record_audio))
            self._record_dir_label.set_label(format_display_path(self._cfg.subtitles.record_dir))
            self._record_dir_label.set_tooltip_text(str(Path(self._cfg.subtitles.record_dir).expanduser()))

            self._excl_langs_entry.set_text(format_lang_list(self._cfg.dictation.exclude_langs))

            exp_codes = [c for c, _ in EXPORT_STYLE_OPTIONS]
            e_idx = exp_codes.index(self._cfg.subtitles.export_style) if self._cfg.subtitles.export_style in exp_codes else 2
            self._export_style_dropdown.set_selected(e_idx)
            self._export_speakers_check.set_active(bool(self._cfg.subtitles.export_include_speakers))
            self._export_ts_check.set_active(bool(self._cfg.subtitles.export_include_timestamps))
            self._export_trans_check.set_active(bool(self._cfg.subtitles.export_include_translation))
            self._sync_export_marker_sensitivity()
        finally:
            self._syncing = False

    def sync_config(self) -> None:
        self._sync_controls_from_config()
        self._apply_css()
        self._session.sync_config()
        self._render_captions(full=True)
        self._apply_excl_langs_if_needed()
        if self.is_running:
            self._set_status_text(self._session.compose_running_status())

    def _set_status_text(self, text: str) -> None:
        self._status_label.set_label(text)

    def _on_recording_saved(self, saved_path: Path | None) -> None:
        if saved_path is not None:
            self._last_recording_path = saved_path
            self._to_transcribe_btn.set_visible(True)
            self._to_transcribe_btn.set_tooltip_text(f"Открыть в транскрибации: {saved_path}")
            self._open_rec_dir_btn.set_visible(True)
            self._open_rec_dir_btn.set_tooltip_text(f"Открыть папку: {saved_path.parent}")
            if not self.is_running:
                self._status_label.set_label(f"Сохранено: {format_display_path(saved_path)}")
                self._status_label.set_tooltip_text(str(saved_path))
        elif not self.is_running:
            self._status_label.set_label("Остановлено")
            self._status_label.set_tooltip_text(None)

    def _refresh_devices(self) -> None:
        sinks, sources = list_pipewire_devices()
        self._sink_devices = sinks
        self._source_devices = sources

        self._syncing = True
        try:
            sink_labels = ["По умолчанию"] + [
                f"{d.name} ({d.node_id})" + (" ★" if d.is_default else "") for d in sinks
            ]
            self._sink_dropdown.set_model(Gtk.StringList.new(sink_labels))
            sink_idx = 0
            if self._selected_sink_id is not None:
                for i, d in enumerate(sinks, start=1):
                    if d.node_id == self._selected_sink_id:
                        sink_idx = i
                        break
            self._sink_dropdown.set_selected(sink_idx)

            mic_labels = ["По умолчанию"] + [
                f"{d.name} ({d.node_id})" + (" ★" if d.is_default else "") for d in sources
            ]
            self._mic_dropdown.set_model(Gtk.StringList.new(mic_labels))
            mic_idx = 0
            if self._selected_source_id is not None:
                for i, d in enumerate(sources, start=1):
                    if d.node_id == self._selected_source_id:
                        mic_idx = i
                        break
            self._mic_dropdown.set_selected(mic_idx)
        finally:
            self._syncing = False

    def _save_config(self) -> None:
        try:
            self._cfg.save()
        except Exception as exc:
            log.debug("failed to save subtitles config: %s", exc)

    def _schedule_save_config(self, delay_ms: int = 350) -> None:
        if self._config_save_timer_id is not None:
            GLib.source_remove(self._config_save_timer_id)
        self._config_save_timer_id = GLib.timeout_add(delay_ms, self._flush_pending_config_save)

    def _flush_pending_config_save(self) -> bool:
        if self._config_save_timer_id is not None:
            GLib.source_remove(self._config_save_timer_id)
            self._config_save_timer_id = None
        self._save_config()
        return GLib.SOURCE_REMOVE

    def _on_source_changed(self, _dd: Gtk.DropDown, _pspec: Any) -> None:
        if self._syncing:
            return
        idx = self._source_dropdown.get_selected()
        if 0 <= idx < len(SOURCE_OPTIONS):
            self._cfg.subtitles.source = SOURCE_OPTIONS[idx][0]
            self._save_config()
            if self.is_running:
                self.stop()
                self.start()

    def _on_lang_changed(self, _dd: Gtk.DropDown, _pspec: Any) -> None:
        if self._syncing:
            return
        idx = self._lang_dropdown.get_selected()
        if 0 <= idx < len(LANG_OPTIONS):
            self._cfg.subtitles.lang = LANG_OPTIONS[idx][0]
            self._save_config()
            if self.is_running:
                self.stop()
                self.start()

    def _on_trans_mode_changed(self, _dd: Gtk.DropDown, _pspec: Any) -> None:
        if self._syncing:
            return
        idx = self._trans_mode_dropdown.get_selected()
        if 0 <= idx < len(TRANS_MODE_OPTIONS):
            self._cfg.translation.display_mode = TRANS_MODE_OPTIONS[idx][0]
            self._trans_target_dropdown.set_visible(self._cfg.translation.is_enabled)
            self._session.reset_translation_error()
            self._save_config()
            self._render_captions(full=True)

    def _on_trans_target_changed(self, _dd: Gtk.DropDown, _pspec: Any) -> None:
        if self._syncing:
            return
        idx = self._trans_target_dropdown.get_selected()
        if 0 <= idx < len(TRANS_TARGET_OPTIONS):
            self._cfg.translation.target_lang = TRANS_TARGET_OPTIONS[idx][0]
            self._session.reset_translation_error()
            self._save_config()
            self._render_captions(full=True)

    def _on_font_changed(self, spin: Gtk.SpinButton) -> None:
        if self._syncing:
            return
        self._cfg.subtitles.font_size = int(spin.get_value())
        self._apply_css()
        self._save_config()

    def _on_opacity_changed(self, scale: Gtk.Scale) -> None:
        if self._syncing:
            return
        self._cfg.subtitles.opacity = round(float(scale.get_value()), 2)
        self._apply_css()
        self._schedule_save_config()

    def _on_speakers_toggled(self, check: Gtk.CheckButton) -> None:
        if self._syncing:
            return
        self._cfg.subtitles.show_speaker_labels = bool(check.get_active())
        self._render_captions(full=True)
        self._save_config()

    def _on_diarize_mode_changed(self, dd: Gtk.DropDown, _pspec: Any) -> None:
        if self._syncing:
            return
        idx = dd.get_selected()
        if 0 <= idx < len(DIARIZE_LIVE_OPTIONS):
            self._cfg.diarization.live_mode = DIARIZE_LIVE_OPTIONS[idx][0]
            self._session.reset_diarization()
            if self.is_running:
                self._set_status_text(self._session.compose_running_status())
            self._render_captions(full=True)
            self._save_config()

    def _on_record_audio_toggled(self, check: Gtk.CheckButton) -> None:
        if self._syncing:
            return
        enabled = bool(check.get_active())
        self._cfg.subtitles.record_audio = enabled
        self._record_fmt_dropdown.set_sensitive(enabled)
        self._save_config()

    def _on_record_fmt_changed(self, dd: Gtk.DropDown, _pspec: Any) -> None:
        if self._syncing:
            return
        idx = dd.get_selected()
        if 0 <= idx < len(RECORD_FORMAT_OPTIONS):
            self._cfg.subtitles.record_format = RECORD_FORMAT_OPTIONS[idx][0]
            self._save_config()

    def _open_last_recording_in_transcribe(self) -> None:
        if self._last_recording_path is None or not self._last_recording_path.exists():
            return
        if self._on_open_in_transcribe is not None:
            self._on_open_in_transcribe(self._last_recording_path)

    def _open_last_recording_folder(self) -> None:
        folder = (
            self._last_recording_path.parent
            if self._last_recording_path is not None and self._last_recording_path.exists()
            else Path(self._cfg.subtitles.record_dir).expanduser()
        )
        if not folder.exists():
            return
        try:
            Gio.AppInfo.launch_default_for_uri(folder.as_uri(), None)
        except Exception:
            try:
                subprocess.Popen(["xdg-open", str(folder)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass

    def _pick_record_dir(self) -> None:
        dialog = Gtk.FileDialog()
        dialog.set_title("Выберите папку для записей субтитров")
        dialog.select_folder(self, None, self._on_record_dir_picked)

    def _on_record_dir_picked(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        path = folder.get_path() if folder else None
        if path:
            self._cfg.subtitles.record_dir = path
            self._record_dir_label.set_label(format_display_path(path))
            self._record_dir_label.set_tooltip_text(path)
            self._save_config()

    def _on_excl_langs_changed(self, entry: Gtk.Entry) -> None:
        if self._syncing:
            return
        excl = parse_lang_list(entry.get_text())
        self._cfg.dictation.exclude_langs = excl
        if self._translator is not None:
            self._translator.update_config(
                packages_dir=self._cfg.translation.packages_dir,
                venv_dir=self._cfg.translation.venv_dir,
                compute_type=self._cfg.translation.compute_type,
                exclude_langs=excl,
            )
        self._schedule_save_config()

    def _sync_export_marker_sensitivity(self) -> None:
        is_plain = self._cfg.subtitles.export_style == "plain"
        self._export_speakers_check.set_sensitive(not is_plain)
        self._export_ts_check.set_sensitive(not is_plain)

    def _on_export_style_changed(self, dd: Gtk.DropDown, _pspec: Any) -> None:
        if self._syncing:
            return
        idx = dd.get_selected()
        if 0 <= idx < len(EXPORT_STYLE_OPTIONS):
            self._cfg.subtitles.export_style = EXPORT_STYLE_OPTIONS[idx][0]
            self._sync_export_marker_sensitivity()
            self._save_config()

    def _on_export_option_toggled(self, _check: Gtk.CheckButton) -> None:
        if self._syncing:
            return
        self._cfg.subtitles.export_include_speakers = bool(self._export_speakers_check.get_active())
        self._cfg.subtitles.export_include_timestamps = bool(self._export_ts_check.get_active())
        self._cfg.subtitles.export_include_translation = bool(self._export_trans_check.get_active())
        self._save_config()

    def _on_window_size_changed(self, *_args: Any) -> None:
        if self._size_save_timer_id is not None:
            GLib.source_remove(self._size_save_timer_id)
        self._size_save_timer_id = GLib.timeout_add(400, self._flush_window_size)

    def _flush_window_size(self) -> bool:
        self._size_save_timer_id = None
        self._persist_window_size()
        return GLib.SOURCE_REMOVE

    def _persist_window_size(self) -> None:
        w = self.get_width()
        h = self.get_height()
        if w >= 480 and h >= 130:
            if w != self._cfg.subtitles.window_width or h != self._cfg.subtitles.window_height:
                self._cfg.subtitles.window_width = int(w)
                self._cfg.subtitles.window_height = int(h)
                self._save_config()

    def _is_near_bottom(self) -> bool:
        adj = self._scrolled.get_vadjustment()
        if adj is None:
            return True
        upper = adj.get_upper()
        page = adj.get_page_size()
        if upper <= page + 4.0:
            return True
        return (adj.get_value() + page) >= (upper - 36.0)

    def _on_scroll_changed(self, _adj: Gtk.Adjustment) -> None:
        show_jump = not self._is_near_bottom() and self._transcript.has_content()
        self._jump_bottom_btn.set_visible(show_jump)

    def _scroll_to_bottom(self) -> bool:
        self._pending_scroll_bottom = False
        adj = self._scrolled.get_vadjustment()
        if adj is not None:
            target = max(0.0, adj.get_upper() - adj.get_page_size())
            adj.set_value(target)
        self._jump_bottom_btn.set_visible(False)
        return GLib.SOURCE_REMOVE

    def _apply_excl_langs_if_needed(self) -> None:
        if (
            self.is_running
            and self._cfg.subtitles.lang == "auto"
            and list(self._cfg.dictation.exclude_langs) != self._session.active_exclude_langs
        ):
            self.stop()
            self.start()

    def _on_sink_device_changed(self, dd: Gtk.DropDown, _pspec: Any) -> None:
        if self._syncing:
            return
        idx = dd.get_selected()
        self._selected_sink_id = self._sink_devices[idx - 1].node_id if idx >= 1 and idx - 1 < len(self._sink_devices) else None
        if self.is_running and self._cfg.subtitles.source in ("system", "both"):
            self.stop()
            self.start()

    def _on_mic_device_changed(self, dd: Gtk.DropDown, _pspec: Any) -> None:
        if self._syncing:
            return
        idx = dd.get_selected()
        self._selected_source_id = self._source_devices[idx - 1].node_id if idx >= 1 and idx - 1 < len(self._source_devices) else None
        if self.is_running and self._cfg.subtitles.source in ("mic", "both"):
            self.stop()
            self.start()

    @property
    def is_running(self) -> bool:
        return self._session.is_running

    def toggle(self) -> None:
        if self.is_visible() and self.is_running:
            self.hide_and_stop()
        else:
            self.present()
            self.start()

    def start(self) -> None:
        if self.is_running:
            return
        self._status_label.set_tooltip_text(None)
        self._toggle_btn.set_icon_name("media-playback-stop-symbolic")
        self._session.start(sink_id=self._selected_sink_id, source_id=self._selected_source_id)

    def stop(self) -> None:
        self._toggle_btn.set_icon_name("media-playback-start-symbolic")
        self._session.stop(blocking=False)

    def hide_and_stop(self) -> None:
        if self._config_save_timer_id is not None:
            self._flush_pending_config_save()
        self._persist_window_size()
        self.stop()
        self.set_visible(False)

    def _on_close_request(self, _win: Gtk.Window) -> bool:
        self.hide_and_stop()
        return True

    def _render_captions(self, full: bool = False) -> None:
        was_near_bottom = self._is_near_bottom()
        show_speakers = bool(self._cfg.subtitles.show_speaker_labels) and (
            self._cfg.subtitles.source == "both" or self._cfg.diarization.live_mode != "off"
        )
        display_mode = self._cfg.translation.display_mode
        render_key = (show_speakers, display_mode)
        buf = self._text_buffer
        has_content = self._transcript.has_content()

        if not has_content:
            placeholder = (
                "Ожидание речи…"
                if self.is_running
                else "Нажмите ▶ для запуска живых субтитров"
            )
            buf.set_text(placeholder)
            if self._partial_mark is not None:
                buf.move_mark(self._partial_mark, buf.get_end_iter())
            self._rendered_cue_count = 0
            self._rendered_key = render_key
            self._showing_placeholder = True
        else:
            cues = self._transcript.cues()
            partial_text = self._transcript.render_partial_lines(show_speakers=show_speakers)
            can_incremental = (
                not full
                and self._partial_mark is not None
                and not self._showing_placeholder
                and self._rendered_key == render_key
                and len(cues) >= self._rendered_cue_count
            )
            if not can_incremental:
                committed_lines = [
                    self._transcript.render_cue_text(c, show_speakers, display_mode)
                    for c in cues
                ]
                committed_text = "\n".join(committed_lines)
                buf.set_text(committed_text)
                end_it = buf.get_end_iter()
                if self._partial_mark is not None:
                    buf.move_mark(self._partial_mark, end_it)
                if partial_text:
                    prefix = "\n" if committed_text else ""
                    buf.insert(end_it, prefix + partial_text)
                self._rendered_cue_count = len(cues)
                self._rendered_key = render_key
                self._showing_placeholder = False
            else:
                assert self._partial_mark is not None
                start_it = buf.get_iter_at_mark(self._partial_mark)
                end_it = buf.get_end_iter()
                buf.delete(start_it, end_it)

                if len(cues) > self._rendered_cue_count:
                    new_lines = [
                        self._transcript.render_cue_text(c, show_speakers, display_mode)
                        for c in cues[self._rendered_cue_count :]
                    ]
                    insert_it = buf.get_iter_at_mark(self._partial_mark)
                    prefix = "\n" if self._rendered_cue_count > 0 else ""
                    buf.insert(insert_it, prefix + "\n".join(new_lines))
                    buf.move_mark(self._partial_mark, insert_it)
                    self._rendered_cue_count = len(cues)

                if partial_text:
                    tail_it = buf.get_iter_at_mark(self._partial_mark)
                    prefix = "\n" if self._rendered_cue_count > 0 else ""
                    buf.insert(tail_it, prefix + partial_text)

        if was_near_bottom:
            if not self._pending_scroll_bottom:
                self._pending_scroll_bottom = True
                GLib.idle_add(self._scroll_to_bottom)
        else:
            self._jump_bottom_btn.set_visible(has_content)

    def _copy_transcript(self) -> None:
        text = self._transcript.format_export(
            style=self._cfg.subtitles.export_style,
            display_mode=self._cfg.translation.display_mode,
            include_speakers=bool(self._cfg.subtitles.export_include_speakers),
            include_timestamps=bool(self._cfg.subtitles.export_include_timestamps),
            include_translation=bool(self._cfg.subtitles.export_include_translation),
        )
        if text and copy_to_clipboard(text):
            self._status_label.set_label("Скопировано")

    def _clear_transcript(self) -> None:
        self._transcript.reset()
        self._session.reset_diarization()
        if self.is_running:
            self._set_status_text(self._session.compose_running_status())
        self._jump_bottom_btn.set_visible(False)
        self._render_captions(full=True)

    def _open_save_dialog(self) -> None:
        if not self._transcript.cues():
            self._status_label.set_label("Нет текста для сохранения")
            return
        dialog = Gtk.FileDialog()
        dialog.set_title("Сохранить субтитры")
        prefer_txt = self._cfg.subtitles.export_style in ("plain", "formatted")
        dialog.set_initial_name("subtitles.txt" if prefer_txt else "subtitles.srt")

        srt_filter = Gtk.FileFilter()
        srt_filter.set_name("Субтитры (.srt)")
        srt_filter.add_pattern("*.srt")

        txt_filter = Gtk.FileFilter()
        txt_filter.set_name("Текст (.txt)")
        txt_filter.add_pattern("*.txt")

        filters = Gio.ListStore.new(Gtk.FileFilter)
        if prefer_txt:
            filters.append(txt_filter)
            filters.append(srt_filter)
            dialog.set_filters(filters)
            dialog.set_default_filter(txt_filter)
        else:
            filters.append(srt_filter)
            filters.append(txt_filter)
            dialog.set_filters(filters)
            dialog.set_default_filter(srt_filter)

        dialog.save(self, None, self._on_save_finished)

    def _on_save_finished(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            gfile = dialog.save_finish(result)
        except GLib.Error as err:
            if not err.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED):
                self._status_label.set_label(f"Ошибка сохранения: {err.message[:40]}")
            return
        path_str = gfile.get_path() if gfile else None
        if not path_str:
            return
        dest = Path(path_str)
        mode = self._cfg.translation.display_mode
        include_trans = bool(self._cfg.subtitles.export_include_translation)
        if dest.suffix.lower() == ".srt":
            content = self._transcript.format_srt(
                show_speakers=bool(self._cfg.subtitles.export_include_speakers),
                display_mode=mode,
                include_translation=include_trans,
            )
        else:
            content = self._transcript.format_export(
                style=self._cfg.subtitles.export_style,
                display_mode=mode,
                include_speakers=bool(self._cfg.subtitles.export_include_speakers),
                include_timestamps=bool(self._cfg.subtitles.export_include_timestamps),
                include_translation=include_trans,
            )
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
            self._status_label.set_label(f"Сохранено: {format_display_path(dest)}")
            self._status_label.set_tooltip_text(str(dest))
        except OSError as exc:
            self._status_label.set_label(f"Ошибка записи: {str(exc)[:40]}")

    def shutdown(self) -> None:
        if self._size_save_timer_id is not None:
            GLib.source_remove(self._size_save_timer_id)
            self._size_save_timer_id = None
        if self._config_save_timer_id is not None:
            self._flush_pending_config_save()
        self._persist_window_size()
        self._toggle_btn.set_icon_name("media-playback-start-symbolic")
        self._session.shutdown()
