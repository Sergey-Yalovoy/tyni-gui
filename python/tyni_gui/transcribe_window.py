from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from .config import AppConfig, format_display_path
from .diarization import DiarizationClient
from .insertion.clipboard import copy_to_clipboard
from .sherpa_asr import SherpaAsrClient
from .transcription_pipeline import run_transcription_job
from .transcription_queue import (
    SUPPORTED_EXTENSIONS,
    TranscriptionItem,
    TranscriptionQueue,
    default_export_filename,
    export_batch,
    export_item,
)
from .translation import ArgosTranslationClient

log = logging.getLogger(__name__)

LANG_OPTIONS = [("auto", "Авто"), ("ru", "Русский (ru)"), ("en", "English (en)"), ("uk", "Українська (uk)")]
FORMAT_OPTIONS = [
    ("txt", "Текст (.txt)"),
    ("srt", "Субтитры (.srt)"),
    ("vtt", "WebVTT (.vtt)"),
    ("json", "JSON (.json)"),
]
TRANS_MODE_OPTIONS = [
    ("off", "Без перевода"),
    ("both", "Оригинал + перевод"),
    ("translated_only", "Только перевод"),
]
TRANS_TARGET_OPTIONS = [("ru", "→ RU"), ("en", "→ EN"), ("uk", "→ UK")]
DIARIZE_FILE_OPTIONS = [
    (-1, "Спикеры: Выкл"),
    (0, "Спикеры: Авто"),
    (2, "2 спикера"),
    (3, "3 спикера"),
    (4, "4 спикера"),
    (5, "5 спикеров"),
    (6, "6 спикеров"),
    (8, "8 спикеров"),
]
ASR_ENGINE_OPTIONS = [
    ("tinyasr", "Модель: tinyasr"),
    ("parakeet_v3", "Модель: Parakeet v3 (RU+EN)"),
    ("gigaam_v3", "Модель: GigaAM v3 (RU)"),
]

STATUS_LABELS = {
    "pending": "В очереди",
    "decoding": "Декодирование…",
    "running": "Транскрибация…",
    "diarizing": "Разбор спикеров…",
    "translating": "Перевод…",
    "done": "Готово",
    "error": "Ошибка",
    "cancelled": "Отменено",
}


class TranscribeWindow(Adw.Window):
    """Offline audio/video transcription queue window with drag-and-drop and SSE progress."""

    def __init__(
        self,
        app: Adw.Application,
        cfg: AppConfig,
        translator: ArgosTranslationClient | None = None,
        diarizer: DiarizationClient | None = None,
        sherpa_asr: SherpaAsrClient | None = None,
    ) -> None:
        super().__init__(application=app, title="tyni-gui — Транскрибация файлов")
        self._cfg = cfg
        self._translator = translator
        self._diarizer = diarizer
        self._sherpa_asr = sherpa_asr
        self._queue = TranscriptionQueue()
        self._selected_id: str | None = None
        self._running = False
        self._active_item_id: str | None = None
        self._active_cancel = threading.Event()
        self._stop_queue = threading.Event()
        self._worker: threading.Thread | None = None
        self._row_widgets: dict[str, dict[str, Any]] = {}
        self._syncing_preview = False

        self.set_default_size(860, 580)
        self.set_resizable(True)
        self.set_hide_on_close(True)

        self._build_ui()
        self._setup_drop_target()
        self._refresh_list()
        self._refresh_preview()

    def _build_ui(self) -> None:
        self._toast_overlay = Adw.ToastOverlay()
        self.set_content(self._toast_overlay)

        toolbar_view = Adw.ToolbarView()
        self._toast_overlay.set_child(toolbar_view)

        header = Adw.HeaderBar()
        toolbar_view.add_top_bar(header)

        add_btn = Gtk.Button(label="Добавить…")
        add_btn.set_icon_name("document-open-symbolic")
        add_btn.connect("clicked", lambda _b: self._open_file_dialog())
        header.pack_start(add_btn)

        self._run_btn = Gtk.Button(label="Старт")
        self._run_btn.set_icon_name("media-playback-start-symbolic")
        self._run_btn.add_css_class("suggested-action")
        self._run_btn.connect("clicked", lambda _b: self._on_run_clicked())
        header.pack_start(self._run_btn)

        self._export_all_btn = Gtk.Button(label="Экспорт всех…")
        self._export_all_btn.set_icon_name("document-save-as-symbolic")
        self._export_all_btn.set_sensitive(False)
        self._export_all_btn.connect("clicked", lambda _b: self._open_batch_export_dialog())
        header.pack_end(self._export_all_btn)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        toolbar_view.set_content(root)

        # Settings strip
        settings_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        settings_bar.set_margin_top(10)
        settings_bar.set_margin_bottom(10)
        settings_bar.set_margin_start(12)
        settings_bar.set_margin_end(12)
        root.append(settings_bar)

        self._lang_dropdown = Gtk.DropDown(model=Gtk.StringList.new([label for _, label in LANG_OPTIONS]))
        self._lang_dropdown.set_selected(0)
        self._lang_dropdown.set_tooltip_text("Язык распознавания")
        settings_bar.append(self._lang_dropdown)

        self._engine_dropdown = Gtk.DropDown(
            model=Gtk.StringList.new([label for _, label in ASR_ENGINE_OPTIONS])
        )
        self._engine_dropdown.set_selected(0)
        self._engine_dropdown.set_tooltip_text("Модель распознавания (tinyasr или sherpa-onnx)")
        settings_bar.append(self._engine_dropdown)

        self._fmt_dropdown = Gtk.DropDown(model=Gtk.StringList.new([label for _, label in FORMAT_OPTIONS]))
        self._fmt_dropdown.set_selected(0)
        self._fmt_dropdown.set_tooltip_text("Формат результата")
        settings_bar.append(self._fmt_dropdown)

        self._prompt_entry = Gtk.Entry()
        self._prompt_entry.set_hexpand(True)
        self._prompt_entry.set_placeholder_text("Контекст / термины через запятую (необязательно)")
        settings_bar.append(self._prompt_entry)

        self._diarize_dropdown = Gtk.DropDown(
            model=Gtk.StringList.new([label for _, label in DIARIZE_FILE_OPTIONS])
        )
        self._diarize_dropdown.set_selected(0)
        self._diarize_dropdown.set_tooltip_text("Тяжёлая офлайн-диаризация спикеров (sherpa-onnx)")
        settings_bar.append(self._diarize_dropdown)

        self._trans_mode_dropdown = Gtk.DropDown(
            model=Gtk.StringList.new([label for _, label in TRANS_MODE_OPTIONS])
        )
        self._trans_mode_dropdown.set_selected(0)
        self._trans_mode_dropdown.set_tooltip_text("Автоперевод результата (Argos Translate)")
        self._trans_mode_dropdown.connect("notify::selected", self._on_trans_mode_changed)
        settings_bar.append(self._trans_mode_dropdown)

        self._trans_target_dropdown = Gtk.DropDown(
            model=Gtk.StringList.new([label for _, label in TRANS_TARGET_OPTIONS])
        )
        self._trans_target_dropdown.set_selected(0)
        self._trans_target_dropdown.set_sensitive(False)
        self._trans_target_dropdown.set_tooltip_text("Целевой язык перевода")
        settings_bar.append(self._trans_target_dropdown)

        root.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        # Main paned area
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        paned.set_vexpand(True)
        paned.set_position(350)
        root.append(paned)

        # Left pane: drop hint + queue list + footer buttons
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        left.set_margin_top(8)
        left.set_margin_bottom(8)
        left.set_margin_start(10)
        left.set_margin_end(6)
        paned.set_start_child(left)

        drop_banner = Gtk.Label(
            label="Перетащите аудио/видео файлы сюда\nили нажмите «Добавить…»"
        )
        drop_banner.set_justify(Gtk.Justification.CENTER)
        drop_banner.add_css_class("dim-label")
        drop_banner.set_margin_top(6)
        drop_banner.set_margin_bottom(6)
        left.append(drop_banner)

        list_scroll = Gtk.ScrolledWindow()
        list_scroll.set_vexpand(True)
        list_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        left.append(list_scroll)

        self._listbox = Gtk.ListBox()
        self._listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._listbox.add_css_class("boxed-list")
        self._listbox.connect("row-selected", self._on_row_selected)
        list_scroll.set_child(self._listbox)

        left_footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        left.append(left_footer)

        self._clear_done_btn = Gtk.Button(label="Очистить готовые")
        self._clear_done_btn.set_hexpand(True)
        self._clear_done_btn.connect("clicked", lambda _b: self._clear_completed())
        left_footer.append(self._clear_done_btn)

        self._clear_all_btn = Gtk.Button(label="Очистить всё")
        self._clear_all_btn.set_hexpand(True)
        self._clear_all_btn.connect("clicked", lambda _b: self._clear_all())
        left_footer.append(self._clear_all_btn)

        # Right pane: preview header + text view
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        right.set_margin_top(8)
        right.set_margin_bottom(8)
        right.set_margin_start(6)
        right.set_margin_end(10)
        paned.set_end_child(right)

        preview_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        right.append(preview_hdr)

        self._preview_title = Gtk.Label(label="Нет выбранного файла")
        self._preview_title.set_xalign(0.0)
        self._preview_title.set_hexpand(True)
        self._preview_title.set_ellipsize(3)  # Pango.EllipsizeMode.END
        self._preview_title.add_css_class("heading")
        preview_hdr.append(self._preview_title)

        self._copy_btn = Gtk.Button(label="Копировать")
        self._copy_btn.set_icon_name("edit-copy-symbolic")
        self._copy_btn.set_sensitive(False)
        self._copy_btn.connect("clicked", lambda _b: self._copy_selected())
        preview_hdr.append(self._copy_btn)

        self._save_btn = Gtk.Button(label="Сохранить…")
        self._save_btn.set_icon_name("document-save-symbolic")
        self._save_btn.set_sensitive(False)
        self._save_btn.connect("clicked", lambda _b: self._open_save_single_dialog())
        preview_hdr.append(self._save_btn)

        self._preview_meta = Gtk.Label(label="")
        self._preview_meta.set_xalign(0.0)
        self._preview_meta.add_css_class("dim-label")
        right.append(self._preview_meta)

        text_scroll = Gtk.ScrolledWindow()
        text_scroll.set_vexpand(True)
        text_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        right.append(text_scroll)

        self._text_view = Gtk.TextView()
        self._text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self._text_view.set_left_margin(10)
        self._text_view.set_right_margin(10)
        self._text_view.set_top_margin(8)
        self._text_view.set_bottom_margin(8)
        self._text_buffer = self._text_view.get_buffer()
        self._text_buffer.connect("changed", self._on_preview_changed)
        text_scroll.set_child(self._text_view)

    def _setup_drop_target(self) -> None:
        drop_target = Gtk.DropTarget(actions=Gdk.DragAction.COPY)
        drop_target.set_gtypes([Gdk.FileList, Gio.File])
        drop_target.connect("drop", self._on_drop)
        self._toast_overlay.add_controller(drop_target)

    def _on_drop(self, _target: Gtk.DropTarget, value: Any, _x: float, _y: float) -> bool:
        paths: list[Path] = []
        if isinstance(value, Gdk.FileList):
            for gfile in value.get_files():
                p = gfile.get_path()
                if p:
                    paths.append(Path(p))
        elif isinstance(value, Gio.File):
            p = value.get_path()
            if p:
                paths.append(Path(p))
        if not paths:
            return False
        self.add_paths(paths)
        return True

    def add_paths(self, paths: list[Path | str]) -> int:
        added = self._queue.add_files(paths)
        if added:
            if self._selected_id is None:
                self._selected_id = added[0].item_id
            self._refresh_list()
            self._refresh_preview()
            self._show_toast(f"Добавлено файлов: {len(added)}")
        return len(added)

    def open_with_file(self, path: Path, enable_diarization: bool = True) -> None:
        added = self._queue.add_files([path])
        if added:
            self._selected_id = added[0].item_id
        else:
            resolved = path.expanduser().resolve()
            for item in self._queue.items():
                if item.path == resolved:
                    self._selected_id = item.item_id
                    break
        if enable_diarization and self._selected_diarize_speakers() < 0:
            self._diarize_dropdown.set_selected(1)  # Спикеры: Авто
        self._refresh_list()
        self._refresh_preview()
        self.present()

    def _selected_diarize_speakers(self) -> int:
        idx = self._diarize_dropdown.get_selected()
        if 0 <= idx < len(DIARIZE_FILE_OPTIONS):
            return DIARIZE_FILE_OPTIONS[idx][0]
        return -1

    def _selected_lang(self) -> str:
        idx = self._lang_dropdown.get_selected()
        if 0 <= idx < len(LANG_OPTIONS):
            return LANG_OPTIONS[idx][0]
        return "auto"

    def _selected_engine(self) -> str:
        idx = self._engine_dropdown.get_selected()
        if 0 <= idx < len(ASR_ENGINE_OPTIONS):
            return ASR_ENGINE_OPTIONS[idx][0]
        return "tinyasr"

    def _selected_format(self) -> str:
        idx = self._fmt_dropdown.get_selected()
        if 0 <= idx < len(FORMAT_OPTIONS):
            return FORMAT_OPTIONS[idx][0]
        return "txt"

    def _prompt_text(self) -> str | None:
        val = self._prompt_entry.get_text().strip()
        return val or None

    def _on_trans_mode_changed(self, _dd: Gtk.DropDown, _pspec: Any) -> None:
        self._trans_target_dropdown.set_sensitive(self._selected_trans_mode() != "off")

    def _selected_trans_mode(self) -> str:
        idx = self._trans_mode_dropdown.get_selected()
        if 0 <= idx < len(TRANS_MODE_OPTIONS):
            return TRANS_MODE_OPTIONS[idx][0]
        return "off"

    def _selected_trans_target(self) -> str:
        idx = self._trans_target_dropdown.get_selected()
        if 0 <= idx < len(TRANS_TARGET_OPTIONS):
            return TRANS_TARGET_OPTIONS[idx][0]
        return "ru"

    def _show_toast(self, message: str) -> None:
        self._toast_overlay.add_toast(Adw.Toast.new(message))

    def _open_file_dialog(self) -> None:
        dialog = Gtk.FileDialog()
        dialog.set_title("Выберите аудио или видео файлы")

        media_filter = Gtk.FileFilter()
        media_filter.set_name("Аудио и видео")
        for ext in sorted(SUPPORTED_EXTENSIONS):
            media_filter.add_pattern(f"*{ext}")
            media_filter.add_pattern(f"*{ext.upper()}")

        all_filter = Gtk.FileFilter()
        all_filter.set_name("Все файлы")
        all_filter.add_pattern("*")

        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(media_filter)
        filters.append(all_filter)
        dialog.set_filters(filters)
        dialog.set_default_filter(media_filter)

        dialog.open_multiple(self, None, self._on_files_chosen)

    def _on_files_chosen(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            files = dialog.open_multiple_finish(result)
        except GLib.Error as err:
            if not err.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED):
                self._show_toast(f"Ошибка открытия файлов: {err.message}")
            return
        paths: list[Path] = []
        for i in range(files.get_n_items()):
            gfile = files.get_item(i)
            if isinstance(gfile, Gio.File):
                p = gfile.get_path()
                if p:
                    paths.append(Path(p))
        if paths:
            self.add_paths(paths)

    def _open_save_single_dialog(self) -> None:
        item = self._queue.get(self._selected_id) if self._selected_id else None
        if item is None or item.status != "done":
            return
        dialog = Gtk.FileDialog()
        dialog.set_title("Сохранить транскрибацию")
        dialog.set_initial_name(default_export_filename(item.path, item.output_format))
        dialog.save(self, None, lambda d, res: self._on_save_single_finished(d, res, item))

    def _on_save_single_finished(
        self, dialog: Gtk.FileDialog, result: Gio.AsyncResult, item: TranscriptionItem
    ) -> None:
        try:
            gfile = dialog.save_finish(result)
        except GLib.Error as err:
            if not err.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED):
                self._show_toast(f"Ошибка сохранения: {err.message}")
            return
        path_str = gfile.get_path() if gfile else None
        if not path_str:
            return
        try:
            dest = export_item(item, Path(path_str))
            self._show_toast(f"Сохранено: {format_display_path(dest)}")
        except OSError as exc:
            self._show_toast(f"Не удалось сохранить файл: {exc}")

    def _open_batch_export_dialog(self) -> None:
        if not self._queue.completed_items():
            return
        dialog = Gtk.FileDialog()
        dialog.set_title("Выберите папку для экспорта всех результатов")
        dialog.select_folder(self, None, self._on_batch_folder_chosen)

    def _on_batch_folder_chosen(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error as err:
            if not err.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED):
                self._show_toast(f"Ошибка выбора папки: {err.message}")
            return
        folder_path = folder.get_path() if folder else None
        if not folder_path:
            return
        try:
            written = export_batch(self._queue.completed_items(), Path(folder_path))
            self._show_toast(f"Экспортировано ({len(written)}): {format_display_path(folder_path)}")
        except OSError as exc:
            self._show_toast(f"Ошибка экспорта: {exc}")

    def _copy_selected(self) -> None:
        item = self._queue.get(self._selected_id) if self._selected_id else None
        if item is None or item.status != "done":
            return
        start, end = self._text_buffer.get_bounds()
        text = self._text_buffer.get_text(start, end, False)
        if copy_to_clipboard(text):
            self._show_toast("Скопировано в буфер обмена")

    def _on_run_clicked(self) -> None:
        if self._running:
            self._stop_queue.set()
            self._active_cancel.set()
            self._show_toast("Остановка очереди…")
            return
        if not self._queue.pending_items():
            self._show_toast("В очереди нет ожидающих файлов")
            return
        self._start_worker()

    def _start_worker(self) -> None:
        if self._running:
            return
        self._running = True
        self._stop_queue.clear()
        self._sync_run_button()

        lang = self._selected_lang()
        engine = self._selected_engine()
        fmt = self._selected_format()
        prompt = self._prompt_text()
        diarize_speakers = self._selected_diarize_speakers()
        trans_mode = self._selected_trans_mode()
        trans_target = self._selected_trans_target()

        def _worker_loop() -> None:
            try:
                while not self._stop_queue.is_set():
                    item = self._queue.next_pending()
                    if item is None:
                        break
                    cancel_ev = threading.Event()
                    self._active_item_id = item.item_id
                    self._active_cancel = cancel_ev
                    if self._stop_queue.is_set():
                        self._active_item_id = None
                        break
                    try:
                        run_transcription_job(
                            item,
                            self._cfg,
                            self._queue,
                            lang=lang,
                            engine=engine,
                            fmt=fmt,
                            prompt=prompt,
                            diarize_speakers=diarize_speakers,
                            trans_mode=trans_mode,
                            trans_target=trans_target,
                            cancel_event=cancel_ev,
                            sherpa_asr=self._sherpa_asr,
                            diarizer=self._diarizer,
                            translator=self._translator,
                            on_update=lambda iid: GLib.idle_add(self._update_row, iid),
                            on_toast=lambda msg: GLib.idle_add(self._show_toast, msg),
                        )
                    finally:
                        self._active_item_id = None
                        GLib.idle_add(self._refresh_preview_if_selected, item.item_id)
            finally:
                GLib.idle_add(self._on_worker_finished)

        self._worker = threading.Thread(target=_worker_loop, daemon=True)
        self._worker.start()

    def _on_worker_finished(self) -> bool:
        self._running = False
        self._active_item_id = None
        self._sync_run_button()
        self._refresh_export_button()
        return GLib.SOURCE_REMOVE

    def _sync_run_button(self) -> None:
        if self._running:
            self._run_btn.set_label("Стоп")
            self._run_btn.set_icon_name("media-playback-stop-symbolic")
            self._run_btn.remove_css_class("suggested-action")
            self._run_btn.add_css_class("destructive-action")
        else:
            self._run_btn.set_label("Старт")
            self._run_btn.set_icon_name("media-playback-start-symbolic")
            self._run_btn.remove_css_class("destructive-action")
            self._run_btn.add_css_class("suggested-action")

    def _refresh_export_button(self) -> None:
        has_done = bool(self._queue.completed_items())
        self._export_all_btn.set_sensitive(has_done)

    def _remove_or_cancel_item(self, item_id: str) -> None:
        if self._active_item_id == item_id:
            self._active_cancel.set()
            return
        self._queue.remove(item_id)
        if self._selected_id == item_id:
            remaining = self._queue.items()
            self._selected_id = remaining[0].item_id if remaining else None
        self._refresh_list()
        self._refresh_preview()

    def _retry_item(self, item_id: str) -> None:
        if self._active_item_id == item_id:
            return
        if self._queue.reset_to_pending(item_id) is not None:
            self._update_row(item_id)
            self._refresh_preview_if_selected(item_id)
            if not self._running:
                self._start_worker()

    def _clear_completed(self) -> None:
        self._queue.clear_completed()
        if self._selected_id and self._queue.get(self._selected_id) is None:
            remaining = self._queue.items()
            self._selected_id = remaining[0].item_id if remaining else None
        self._refresh_list()
        self._refresh_preview()

    def _clear_all(self) -> None:
        self._queue.clear_all(include_running=False)
        if self._selected_id and self._queue.get(self._selected_id) is None:
            remaining = self._queue.items()
            self._selected_id = remaining[0].item_id if remaining else None
        self._refresh_list()
        self._refresh_preview()

    def _format_status_text(self, item: TranscriptionItem) -> str:
        base = STATUS_LABELS.get(item.status, item.status)
        if item.status == "running":
            pct = int(round(item.progress * 100.0))
            parts = [f"{pct}%"]
            if item.detected_lang:
                parts.append(item.detected_lang)
            return f"{base} {' · '.join(parts)}"
        if item.status == "done":
            parts = [base]
            if item.detected_lang:
                parts.append(item.detected_lang)
            if item.duration > 0.0:
                parts.append(f"{item.duration:.1f} с")
            parts.append(item.output_format.upper())
            return " · ".join(parts)
        if item.status == "error" and item.error:
            return f"{base}: {item.error[:48]}"
        return base

    def _refresh_list(self) -> None:
        while (child := self._listbox.get_first_child()) is not None:
            self._listbox.remove(child)
        self._row_widgets.clear()

        selected_row: Gtk.ListBoxRow | None = None
        for item in self._queue.items():
            row = Gtk.ListBoxRow()
            row.item_id = item.item_id  # type: ignore[attr-defined]

            vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            vbox.set_margin_top(6)
            vbox.set_margin_bottom(6)
            vbox.set_margin_start(8)
            vbox.set_margin_end(6)
            row.set_child(vbox)

            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            vbox.append(top)

            name_label = Gtk.Label(label=item.path.name)
            name_label.set_xalign(0.0)
            name_label.set_hexpand(True)
            name_label.set_ellipsize(3)
            top.append(name_label)

            retry_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
            retry_btn.add_css_class("flat")
            retry_btn.set_tooltip_text("Повторить")
            retry_btn.set_visible(item.status in {"error", "cancelled", "done"})
            retry_btn.connect("clicked", lambda _b, iid=item.item_id: self._retry_item(iid))
            top.append(retry_btn)

            close_btn = Gtk.Button.new_from_icon_name("window-close-symbolic")
            close_btn.add_css_class("flat")
            close_btn.set_tooltip_text("Отменить / удалить")
            close_btn.connect("clicked", lambda _b, iid=item.item_id: self._remove_or_cancel_item(iid))
            top.append(close_btn)

            status_label = Gtk.Label(label=self._format_status_text(item))
            status_label.set_xalign(0.0)
            status_label.set_ellipsize(3)
            status_label.add_css_class("dim-label")
            vbox.append(status_label)

            pbar = Gtk.ProgressBar()
            pbar.set_fraction(item.progress)
            pbar.set_visible(item.status in {"decoding", "running", "diarizing", "translating", "done"})
            vbox.append(pbar)

            self._row_widgets[item.item_id] = {
                "row": row,
                "status_label": status_label,
                "pbar": pbar,
                "retry_btn": retry_btn,
            }
            self._listbox.append(row)
            if item.item_id == self._selected_id:
                selected_row = row

        if selected_row is not None:
            self._listbox.select_row(selected_row)
        self._refresh_export_button()

    def _update_row(self, item_id: str) -> bool:
        item = self._queue.get(item_id)
        widgets = self._row_widgets.get(item_id)
        if item is None or widgets is None:
            return GLib.SOURCE_REMOVE
        widgets["status_label"].set_label(self._format_status_text(item))
        pbar: Gtk.ProgressBar = widgets["pbar"]
        pbar.set_visible(item.status in {"decoding", "running", "diarizing", "translating", "done"})
        if item.status in {"decoding", "translating"}:
            pbar.pulse()
        else:
            pbar.set_fraction(item.progress)
        widgets["retry_btn"].set_visible(item.status in {"error", "cancelled", "done"})
        self._refresh_export_button()
        return GLib.SOURCE_REMOVE

    def _on_row_selected(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        self._selected_id = getattr(row, "item_id", None) if row is not None else None
        self._refresh_preview()

    def _refresh_preview_if_selected(self, item_id: str) -> bool:
        if self._selected_id == item_id:
            self._refresh_preview()
        return GLib.SOURCE_REMOVE

    def _on_preview_changed(self, _buf: Gtk.TextBuffer) -> None:
        if self._syncing_preview or not self._selected_id:
            return
        start, end = self._text_buffer.get_bounds()
        text = self._text_buffer.get_text(start, end, False)
        self._queue.update_result_content(self._selected_id, text)

    def _set_preview_text(self, text: str) -> None:
        self._syncing_preview = True
        try:
            self._text_buffer.set_text(text)
        finally:
            self._syncing_preview = False

    def _refresh_preview(self) -> None:
        item = self._queue.get(self._selected_id) if self._selected_id else None
        if item is None:
            self._preview_title.set_label("Нет выбранного файла")
            self._preview_meta.set_label("")
            self._set_preview_text("")
            self._copy_btn.set_sensitive(False)
            self._save_btn.set_sensitive(False)
            self._text_view.remove_css_class("monospace")
            return

        self._preview_title.set_label(item.path.name)
        self._preview_title.set_tooltip_text(str(item.path))
        status_meta = self._format_status_text(item)
        parent_disp = format_display_path(item.path.parent)
        self._preview_meta.set_label(f"{status_meta} · {parent_disp}")
        self._preview_meta.set_tooltip_text(str(item.path))
        if item.status == "done":
            self._set_preview_text(item.result_content)
            self._copy_btn.set_sensitive(True)
            self._save_btn.set_sensitive(True)
            if item.output_format in {"srt", "vtt", "json"}:
                self._text_view.add_css_class("monospace")
            else:
                self._text_view.remove_css_class("monospace")
        elif item.status == "error":
            self._set_preview_text(item.error)
            self._copy_btn.set_sensitive(False)
            self._save_btn.set_sensitive(False)
            self._text_view.remove_css_class("monospace")
        else:
            self._set_preview_text("")
            self._copy_btn.set_sensitive(False)
            self._save_btn.set_sensitive(False)
            self._text_view.remove_css_class("monospace")

    def shutdown(self) -> None:
        self._stop_queue.set()
        self._active_cancel.set()
