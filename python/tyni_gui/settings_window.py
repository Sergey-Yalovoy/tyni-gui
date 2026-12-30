from __future__ import annotations

import logging
import subprocess
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk

from .audio import MIC_NOISE_FILTER_OPTIONS
from .audio_recorder import RECORD_FORMAT_OPTIONS
from .config import AppConfig, HistoryEntry, HistoryStore, format_display_path, format_lang_list, parse_lang_list
from .diarization import DiarizationClient
from .dictionary import PersonalDictionary
from .insertion.clipboard import copy_to_clipboard
from .installers import run_install_script
from .llm_polish import LLM_PRESET_OPTIONS, LLM_PROVIDER_OPTIONS, LlmPolishClient
from .sherpa_asr import SherpaAsrClient
from .translation import ArgosTranslationClient

log = logging.getLogger(__name__)

ASR_REFINE_CHOICES = [
    ("off", "Выключен"),
    ("parakeet_v3", "Parakeet TDT 0.6B v3 (RU+EN)"),
    ("gigaam_v3", "GigaAM v3 e2e (RU)"),
]

LANG_CHOICES = [("ru", "Русский (ru)"), ("en", "English (en)"), ("uk", "Українська (uk)"), ("auto", "Авто (tinylid)")]
ACTIVATION_CHOICES = [("toggle", "Toggle (нажал / нажал)"), ("push_to_talk", "Push-to-Talk (удержание)")]
BACKEND_CHOICES = [("auto", "Авто (IBus + буфер)"), ("ibus", "Только IBus"), ("clipboard", "Буфер обмена")]
SUB_SOURCE_CHOICES = [("system", "Система"), ("mic", "Микрофон"), ("both", "Оба (Система + Микрофон)")]
SUB_EXPORT_STYLE_CHOICES = [
    ("plain", "Сплошной текст"),
    ("formatted", "Оформленный текст"),
    ("cues", "Построчно (как сейчас)"),
]
TRANS_MODE_CHOICES = [
    ("off", "Выключен"),
    ("both", "Оригинал + перевод"),
    ("translated_only", "Только перевод"),
]
TRANS_TARGET_CHOICES = [("ru", "Русский (ru)"), ("en", "English (en)"), ("uk", "Українська (uk)")]
DIARIZE_LIVE_CHOICES = [
    ("off", "Выключено"),
    ("timbre", "Тембр / голос (numpy, без моделей)"),
    ("neural", "Нейросеть (CAM++ ONNX)"),
]


def _index_for_code(choices: list[tuple[str, str]], code: str) -> int:
    for idx, (c, _) in enumerate(choices):
        if c == code:
            return idx
    return 0


class SettingsWindow(Adw.PreferencesWindow):
    """Libadwaita Preferences window bound to `~/.config/tyni-gui/config.toml`."""

    def __init__(
        self,
        app: Adw.Application,
        cfg: AppConfig,
        on_config_changed: Callable[[], None],
        translator: ArgosTranslationClient | None = None,
        diarizer: DiarizationClient | None = None,
        dictionary: PersonalDictionary | None = None,
        sherpa_asr: SherpaAsrClient | None = None,
        llm_polisher: LlmPolishClient | None = None,
    ) -> None:
        super().__init__(application=app, title="Настройки tyni-gui")
        self._cfg = cfg
        self._on_config_changed = on_config_changed
        self._translator = translator
        self._diarizer = diarizer
        self._dictionary = dictionary
        self._sherpa_asr = sherpa_asr
        self._llm_polisher = llm_polisher
        self._loading = False
        self._installing_tx = False
        self._installing_diar = False
        self._installing_asr: set[str] = set()
        self._entry_debounce_id: int | None = None
        self._dict_debounce_id: int | None = None

        self.set_default_size(640, 580)
        self.set_hide_on_close(True)
        self.set_search_enabled(True)

        self._build_pages()
        self.sync_from_config()
        self.connect("close-request", self._on_close_request)

    def _build_pages(self) -> None:
        # Page 1: Dictation, History, Live Subtitles
        page_dict = Adw.PreferencesPage(
            title="Диктовка",
            icon_name="audio-input-microphone-symbolic",
        )
        self.add(page_dict)

        grp_dict = Adw.PreferencesGroup(title="Диктовка")
        page_dict.add(grp_dict)

        self._lang_row = Adw.ComboRow(title="Язык по умолчанию")
        self._lang_row.set_model(Gtk.StringList.new([lbl for _, lbl in LANG_CHOICES]))
        self._lang_row.connect("notify::selected", self._on_changed)
        grp_dict.add(self._lang_row)

        self._activation_row = Adw.ComboRow(title="Режим активации")
        self._activation_row.set_model(Gtk.StringList.new([lbl for _, lbl in ACTIVATION_CHOICES]))
        self._activation_row.connect("notify::selected", self._on_changed)
        grp_dict.add(self._activation_row)

        self._vad_row = Adw.SpinRow.new_with_range(0, 15000, 100)
        self._vad_row.set_title("Авто-стоп по тишине VAD (мс)")
        self._vad_row.set_subtitle("0 — отключить авто-остановку")
        self._vad_row.connect("notify::value", self._on_changed)
        grp_dict.add(self._vad_row)

        self._backend_row = Adw.ComboRow(title="Способ вставки текста")
        self._backend_row.set_model(Gtk.StringList.new([lbl for _, lbl in BACKEND_CHOICES]))
        self._backend_row.connect("notify::selected", self._on_changed)
        grp_dict.add(self._backend_row)

        self._mic_filter_row = Adw.ComboRow(title="Фильтр шума микрофона")
        self._mic_filter_row.set_subtitle("Только микрофон (системный звук не затрагивается)")
        self._mic_filter_row.set_model(Gtk.StringList.new([lbl for _, lbl in MIC_NOISE_FILTER_OPTIONS]))
        self._mic_filter_row.connect("notify::selected", self._on_changed)
        grp_dict.add(self._mic_filter_row)

        grp_user_dict = Adw.PreferencesGroup(
            title="Личный словарь подсказок (hotwords)",
            description="Термины и имена по одному на строку. Верхние строки приоритетны (активны первые 64). Можно копировать или переносить файл dictionary.txt.",
        )
        page_dict.add(grp_user_dict)

        self._auto_learn_row = Adw.SwitchRow(title="Автопополнение при правке в диктовке")
        self._auto_learn_row.set_subtitle("Добавляет исправления в # auto-learned; повторяющиеся — в # auto-replace")
        self._auto_learn_row.connect("notify::active", self._on_changed)
        grp_user_dict.add(self._auto_learn_row)

        self._auto_replace_thr_row = Adw.SpinRow.new_with_range(1, 10, 1)
        self._auto_replace_thr_row.set_title("Порог автозамены (одинаковых правок)")
        self._auto_replace_thr_row.set_subtitle("После стольких правок правило «неверно => верно» включается автоматически")
        self._auto_replace_thr_row.connect("notify::value", self._on_changed)
        grp_user_dict.add(self._auto_replace_thr_row)

        dict_path_disp = format_display_path(self._dictionary.path) if self._dictionary else "~/.config/tyni-gui/dictionary.txt"
        self._dict_file_row = Adw.ActionRow(title="Файл словаря", subtitle=dict_path_disp)
        dict_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        dict_actions.set_valign(Gtk.Align.CENTER)

        copy_dict_btn = Gtk.Button.new_from_icon_name("edit-copy-symbolic")
        copy_dict_btn.add_css_class("flat")
        copy_dict_btn.set_tooltip_text("Копировать словарь")
        copy_dict_btn.connect("clicked", lambda _b: self._copy_dictionary())
        dict_actions.append(copy_dict_btn)

        open_dict_btn = Gtk.Button.new_from_icon_name("folder-open-symbolic")
        open_dict_btn.add_css_class("flat")
        open_dict_btn.set_tooltip_text("Открыть файл словаря")
        open_dict_btn.connect("clicked", lambda _b: self._open_dictionary_file())
        dict_actions.append(open_dict_btn)

        import_dict_btn = Gtk.Button(label="Импорт")
        import_dict_btn.add_css_class("flat")
        import_dict_btn.connect("clicked", lambda _b: self._import_dictionary_dialog())
        dict_actions.append(import_dict_btn)

        export_dict_btn = Gtk.Button(label="Экспорт")
        export_dict_btn.add_css_class("flat")
        export_dict_btn.connect("clicked", lambda _b: self._export_dictionary_dialog())
        dict_actions.append(export_dict_btn)

        self._dict_file_row.add_suffix(dict_actions)
        grp_user_dict.add(self._dict_file_row)

        dict_scroll = Gtk.ScrolledWindow()
        dict_scroll.set_size_request(-1, 130)
        dict_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self._dict_text_view = Gtk.TextView()
        self._dict_text_view.set_wrap_mode(Gtk.WrapMode.NONE)
        self._dict_text_view.set_left_margin(8)
        self._dict_text_view.set_right_margin(8)
        self._dict_text_view.set_top_margin(6)
        self._dict_text_view.set_bottom_margin(6)
        self._dict_text_view.add_css_class("monospace")
        self._dict_buffer = self._dict_text_view.get_buffer()
        self._dict_buffer.connect("changed", self._on_dict_text_changed)
        dict_scroll.set_child(self._dict_text_view)
        grp_user_dict.add(dict_scroll)

        grp_excl = Adw.PreferencesGroup(
            title="Исключения автоопределения",
            description="Коды языков через запятую, которые не будут выбираться в режиме «Авто» (например: uk, be, bg).",
        )
        page_dict.add(grp_excl)

        self._exclude_langs_row = Adw.EntryRow(title="Исключить языки (через запятую, напр. uk, be)")
        self._exclude_langs_row.connect("changed", self._on_entry_changed)
        grp_excl.add(self._exclude_langs_row)

        grp_hist = Adw.PreferencesGroup(title="История")
        page_dict.add(grp_hist)

        self._hist_enabled_row = Adw.SwitchRow(title="Сохранять историю диктовок")
        self._hist_enabled_row.connect("notify::active", self._on_changed)
        grp_hist.add(self._hist_enabled_row)

        self._hist_limit_row = Adw.SpinRow.new_with_range(5, 200, 5)
        self._hist_limit_row.set_title("Лимит записей")
        self._hist_limit_row.connect("notify::value", self._on_changed)
        grp_hist.add(self._hist_limit_row)

        grp_sub = Adw.PreferencesGroup(title="Живые субтитры")
        page_dict.add(grp_sub)

        self._sub_source_row = Adw.ComboRow(title="Источник звука")
        self._sub_source_row.set_model(Gtk.StringList.new([lbl for _, lbl in SUB_SOURCE_CHOICES]))
        self._sub_source_row.connect("notify::selected", self._on_changed)
        grp_sub.add(self._sub_source_row)

        self._sub_font_row = Adw.SpinRow.new_with_range(12, 36, 1)
        self._sub_font_row.set_title("Размер шрифта (px)")
        self._sub_font_row.connect("notify::value", self._on_changed)
        grp_sub.add(self._sub_font_row)

        self._sub_opacity_row = Adw.SpinRow.new_with_range(25, 100, 5)
        self._sub_opacity_row.set_title("Непрозрачность фона (%)")
        self._sub_opacity_row.connect("notify::value", self._on_changed)
        grp_sub.add(self._sub_opacity_row)

        self._sub_speakers_row = Adw.SwitchRow(title="Подписи [Я] / [Система]")
        self._sub_speakers_row.connect("notify::active", self._on_changed)
        grp_sub.add(self._sub_speakers_row)

        self._sub_export_style_row = Adw.ComboRow(title="Формат выгрузки")
        self._sub_export_style_row.set_model(Gtk.StringList.new([lbl for _, lbl in SUB_EXPORT_STYLE_CHOICES]))
        self._sub_export_style_row.connect("notify::selected", self._on_changed)
        grp_sub.add(self._sub_export_style_row)

        self._sub_export_speakers_row = Adw.SwitchRow(title="Подписи спикеров в выгрузке")
        self._sub_export_speakers_row.connect("notify::active", self._on_changed)
        grp_sub.add(self._sub_export_speakers_row)

        self._sub_export_ts_row = Adw.SwitchRow(title="Таймкоды в выгрузке")
        self._sub_export_ts_row.connect("notify::active", self._on_changed)
        grp_sub.add(self._sub_export_ts_row)

        self._sub_export_trans_row = Adw.SwitchRow(title="Включать перевод в выгрузку")
        self._sub_export_trans_row.connect("notify::active", self._on_changed)
        grp_sub.add(self._sub_export_trans_row)

        self._sub_record_row = Adw.SwitchRow(title="Записывать аудио параллельно")
        self._sub_record_row.set_subtitle("Для последующего разбора в офлайн-транскрибации")
        self._sub_record_row.connect("notify::active", self._on_changed)
        grp_sub.add(self._sub_record_row)

        self._sub_record_fmt_row = Adw.ComboRow(title="Формат записи аудио")
        self._sub_record_fmt_row.set_model(Gtk.StringList.new([lbl for _, lbl in RECORD_FORMAT_OPTIONS]))
        self._sub_record_fmt_row.connect("notify::selected", self._on_changed)
        grp_sub.add(self._sub_record_fmt_row)

        self._sub_record_dir_row = Adw.EntryRow(title="Папка сохранения записей")
        self._sub_record_dir_row.connect("changed", self._on_entry_changed)
        pick_dir_btn = Gtk.Button.new_from_icon_name("folder-open-symbolic")
        pick_dir_btn.set_valign(Gtk.Align.CENTER)
        pick_dir_btn.set_tooltip_text("Выбрать папку")
        pick_dir_btn.add_css_class("flat")
        pick_dir_btn.connect("clicked", lambda _b: self._pick_record_dir())
        self._sub_record_dir_row.add_suffix(pick_dir_btn)
        grp_sub.add(self._sub_record_dir_row)

        grp_diar = Adw.PreferencesGroup(title="Диаризация спикеров")
        page_dict.add(grp_diar)

        self._diar_mode_row = Adw.ComboRow(title="Метод в живых субтитрах")
        self._diar_mode_row.set_model(Gtk.StringList.new([lbl for _, lbl in DIARIZE_LIVE_CHOICES]))
        self._diar_mode_row.connect("notify::selected", self._on_changed)
        grp_diar.add(self._diar_mode_row)

        self._diar_timbre_thr_row = Adw.SpinRow.new_with_range(0.50, 0.95, 0.02)
        self._diar_timbre_thr_row.set_digits(2)
        self._diar_timbre_thr_row.set_title("Порог сходства (тембр)")
        self._diar_timbre_thr_row.connect("notify::value", self._on_changed)
        grp_diar.add(self._diar_timbre_thr_row)

        self._diar_neural_thr_row = Adw.SpinRow.new_with_range(0.30, 0.85, 0.02)
        self._diar_neural_thr_row.set_digits(2)
        self._diar_neural_thr_row.set_title("Порог сходства (нейросеть)")
        self._diar_neural_thr_row.connect("notify::value", self._on_changed)
        grp_diar.add(self._diar_neural_thr_row)

        self._diar_max_spk_row = Adw.SpinRow.new_with_range(2, 16, 1)
        self._diar_max_spk_row.set_title("Максимум спикеров (live)")
        self._diar_max_spk_row.connect("notify::value", self._on_changed)
        grp_diar.add(self._diar_max_spk_row)

        self._diar_status_row = Adw.ActionRow(title="Модели диаризации (sherpa-onnx)")
        self._diar_status_row.set_subtitle("Проверка…")
        self._diar_install_btn = Gtk.Button(label="Установить модели")
        self._diar_install_btn.set_valign(Gtk.Align.CENTER)
        self._diar_install_btn.connect("clicked", lambda _b: self._install_diarize_models())
        self._diar_status_row.add_suffix(self._diar_install_btn)
        grp_diar.add(self._diar_status_row)

        grp_tx = Adw.PreferencesGroup(title="Автоперевод (Argos Translate, офлайн)")
        page_dict.add(grp_tx)

        self._tx_mode_row = Adw.ComboRow(title="Режим перевода субтитров")
        self._tx_mode_row.set_model(Gtk.StringList.new([lbl for _, lbl in TRANS_MODE_CHOICES]))
        self._tx_mode_row.connect("notify::selected", self._on_changed)
        grp_tx.add(self._tx_mode_row)

        self._tx_target_row = Adw.ComboRow(title="Целевой язык")
        self._tx_target_row.set_model(Gtk.StringList.new([lbl for _, lbl in TRANS_TARGET_CHOICES]))
        self._tx_target_row.connect("notify::selected", self._on_changed)
        grp_tx.add(self._tx_target_row)

        self._tx_status_row = Adw.ActionRow(title="Офлайн-модели перевода")
        self._tx_status_row.set_subtitle("Проверка…")
        self._tx_install_btn = Gtk.Button(label="Установить EN↔RU")
        self._tx_install_btn.set_valign(Gtk.Align.CENTER)
        self._tx_install_btn.connect("clicked", lambda _b: self._install_default_packs())
        self._tx_status_row.add_suffix(self._tx_install_btn)
        grp_tx.add(self._tx_status_row)

        # Page 2: Server and Models
        page_srv = Adw.PreferencesPage(
            title="Сервер и модели",
            icon_name="network-server-symbolic",
        )
        self.add(page_srv)

        grp_srv = Adw.PreferencesGroup(
            title="Сервер tynid",
            description="Изменения хоста, порта, ключа и параметров моделей применяются к tynid после перезапуска службы.",
        )
        page_srv.add(grp_srv)

        self._host_row = Adw.EntryRow(title="Хост")
        self._host_row.connect("changed", self._on_entry_changed)
        grp_srv.add(self._host_row)

        self._port_row = Adw.SpinRow.new_with_range(1024, 65535, 1)
        self._port_row.set_title("Порт")
        self._port_row.connect("notify::value", self._on_changed)
        grp_srv.add(self._port_row)

        self._api_key_row = Adw.PasswordEntryRow(title="Bearer API-ключ (необязательно)")
        self._api_key_row.connect("changed", self._on_entry_changed)
        grp_srv.add(self._api_key_row)

        grp_models = Adw.PreferencesGroup(title="Модели tinyasr")
        page_srv.add(grp_models)

        self._pack_row = Adw.EntryRow(title="Пакет моделей")
        self._pack_row.connect("changed", self._on_entry_changed)
        grp_models.add(self._pack_row)

        self._dir_row = Adw.EntryRow(title="Каталог моделей")
        self._dir_row.connect("changed", self._on_entry_changed)
        grp_models.add(self._dir_row)

        self._threads_row = Adw.SpinRow.new_with_range(1, 32, 1)
        self._threads_row.set_title("Потоки CPU")
        self._threads_row.connect("notify::value", self._on_changed)
        grp_models.add(self._threads_row)

        self._beam_row = Adw.SpinRow.new_with_range(1, 16, 1)
        self._beam_row.set_title("Ширина луча (beam)")
        self._beam_row.connect("notify::value", self._on_changed)
        grp_models.add(self._beam_row)

        self._low_cpu_row = Adw.SwitchRow(title="Экономичный режим CPU (low_cpu)")
        self._low_cpu_row.connect("notify::active", self._on_changed)
        grp_models.add(self._low_cpu_row)

        self._idle_unload_row = Adw.SpinRow.new_with_range(0, 86400, 60)
        self._idle_unload_row.set_title("Выгрузка при простое (сек)")
        self._idle_unload_row.set_subtitle("0 — держать модель в памяти")
        self._idle_unload_row.connect("notify::value", self._on_changed)
        grp_models.add(self._idle_unload_row)

        grp_refine = Adw.PreferencesGroup(
            title="Улучшенные CPU-модели (sherpa-onnx)",
            description="Быстрые INT8-модели для офлайн-транскрибации и чистового 2-го прохода в окне диктовки (используют среду diarize-venv).",
        )
        page_srv.add(grp_refine)

        self._asr_refine_row = Adw.ComboRow(title="Чистовой 2-й проход в Popup")
        self._asr_refine_row.set_model(Gtk.StringList.new([lbl for _, lbl in ASR_REFINE_CHOICES]))
        self._asr_refine_row.connect("notify::selected", self._on_changed)
        grp_refine.add(self._asr_refine_row)

        self._parakeet_status_row = Adw.ActionRow(title="Parakeet TDT 0.6B v3 (RU+EN, ~640 МБ)")
        self._parakeet_status_row.set_subtitle("Проверка…")
        self._parakeet_install_btn = Gtk.Button(label="Установить")
        self._parakeet_install_btn.set_valign(Gtk.Align.CENTER)
        self._parakeet_install_btn.connect("clicked", lambda _b: self._install_asr_model("parakeet"))
        self._parakeet_status_row.add_suffix(self._parakeet_install_btn)
        grp_refine.add(self._parakeet_status_row)

        self._gigaam_status_row = Adw.ActionRow(title="GigaAM v3 e2e (RU, ~230 МБ)")
        self._gigaam_status_row.set_subtitle("Проверка…")
        self._gigaam_install_btn = Gtk.Button(label="Установить")
        self._gigaam_install_btn.set_valign(Gtk.Align.CENTER)
        self._gigaam_install_btn.connect("clicked", lambda _b: self._install_asr_model("gigaam"))
        self._gigaam_status_row.add_suffix(self._gigaam_install_btn)
        grp_refine.add(self._gigaam_status_row)

        grp_llm = Adw.PreferencesGroup(
            title="Пост-очистка текста (vLLM / Ollama)",
            description="Убирает слова-паразиты, правит пунктуацию и согласование по кнопке ✨ в Popup или автоматически после остановки.",
        )
        page_srv.add(grp_llm)

        self._llm_provider_row = Adw.ComboRow(title="Провайдер LLM")
        self._llm_provider_row.set_model(Gtk.StringList.new([lbl for _, lbl in LLM_PROVIDER_OPTIONS]))
        self._llm_provider_row.connect("notify::selected", self._on_llm_provider_changed)
        grp_llm.add(self._llm_provider_row)

        self._llm_url_row = Adw.EntryRow(title="URL сервера (vLLM: .../v1, Ollama: ...:11434)")
        self._llm_url_row.connect("changed", self._on_entry_changed)
        grp_llm.add(self._llm_url_row)

        self._llm_key_row = Adw.PasswordEntryRow(title="API-ключ (для vLLM / OpenAI, необязательно)")
        self._llm_key_row.connect("changed", self._on_entry_changed)
        grp_llm.add(self._llm_key_row)

        self._llm_model_row = Adw.EntryRow(title="Модель")
        self._llm_model_row.connect("changed", self._on_entry_changed)
        self._llm_test_btn = Gtk.Button(label="Проверить")
        self._llm_test_btn.set_valign(Gtk.Align.CENTER)
        self._llm_test_btn.add_css_class("flat")
        self._llm_test_btn.connect("clicked", lambda _b: self._test_llm_connection())
        self._llm_model_row.add_suffix(self._llm_test_btn)
        grp_llm.add(self._llm_model_row)

        self._llm_preset_row = Adw.ComboRow(title="Стиль очистки")
        self._llm_preset_row.set_model(Gtk.StringList.new([lbl for _, lbl in LLM_PRESET_OPTIONS]))
        self._llm_preset_row.connect("notify::selected", self._on_changed)
        grp_llm.add(self._llm_preset_row)

        self._llm_prompt_row = Adw.EntryRow(title="Свой промпт (для режима «Свой промпт»)")
        self._llm_prompt_row.connect("changed", self._on_entry_changed)
        grp_llm.add(self._llm_prompt_row)

        self._llm_auto_row = Adw.SwitchRow(title="Авто-очистка после остановки диктовки")
        self._llm_auto_row.connect("notify::active", self._on_changed)
        grp_llm.add(self._llm_auto_row)

    def sync_from_config(self) -> None:
        self._loading = True
        try:
            self._lang_row.set_selected(_index_for_code(LANG_CHOICES, self._cfg.dictation.default_lang))
            self._activation_row.set_selected(_index_for_code(ACTIVATION_CHOICES, self._cfg.dictation.activation))
            self._vad_row.set_value(float(self._cfg.dictation.vad_auto_stop_ms))
            self._backend_row.set_selected(_index_for_code(BACKEND_CHOICES, self._cfg.dictation.insertion_backend))
            self._mic_filter_row.set_selected(
                _index_for_code(MIC_NOISE_FILTER_OPTIONS, self._cfg.dictation.mic_noise_filter)
            )
            self._auto_learn_row.set_active(bool(self._cfg.dictation.auto_learn_dictionary))
            self._auto_replace_thr_row.set_value(float(max(1, int(self._cfg.dictation.auto_replace_threshold))))
            if self._dictionary is not None:
                self._dict_buffer.set_text(self._dictionary.export_text())

            self._exclude_langs_row.set_text(format_lang_list(self._cfg.dictation.exclude_langs))

            self._hist_enabled_row.set_active(bool(self._cfg.dictation.history_enabled))
            self._hist_limit_row.set_value(float(self._cfg.dictation.history_limit))

            self._sub_source_row.set_selected(_index_for_code(SUB_SOURCE_CHOICES, self._cfg.subtitles.source))
            self._sub_font_row.set_value(float(self._cfg.subtitles.font_size))
            self._sub_opacity_row.set_value(round(float(self._cfg.subtitles.opacity) * 100.0))
            self._sub_speakers_row.set_active(bool(self._cfg.subtitles.show_speaker_labels))
            self._sub_export_style_row.set_selected(
                _index_for_code(SUB_EXPORT_STYLE_CHOICES, self._cfg.subtitles.export_style)
            )
            self._sub_export_speakers_row.set_active(bool(self._cfg.subtitles.export_include_speakers))
            self._sub_export_ts_row.set_active(bool(self._cfg.subtitles.export_include_timestamps))
            self._sub_export_trans_row.set_active(bool(self._cfg.subtitles.export_include_translation))
            self._sub_record_row.set_active(bool(self._cfg.subtitles.record_audio))
            self._sub_record_fmt_row.set_selected(
                _index_for_code(RECORD_FORMAT_OPTIONS, self._cfg.subtitles.record_format)
            )
            self._sub_record_dir_row.set_text(self._cfg.subtitles.record_dir)

            self._diar_mode_row.set_selected(
                _index_for_code(DIARIZE_LIVE_CHOICES, self._cfg.diarization.live_mode)
            )
            self._diar_timbre_thr_row.set_value(float(self._cfg.diarization.timbre_threshold))
            self._diar_neural_thr_row.set_value(float(self._cfg.diarization.neural_threshold))
            self._diar_max_spk_row.set_value(float(self._cfg.diarization.max_speakers))

            self._tx_mode_row.set_selected(_index_for_code(TRANS_MODE_CHOICES, self._cfg.translation.display_mode))
            self._tx_target_row.set_selected(_index_for_code(TRANS_TARGET_CHOICES, self._cfg.translation.target_lang))

            self._host_row.set_text(self._cfg.server.host)
            self._port_row.set_value(float(self._cfg.server.port))
            self._api_key_row.set_text(self._cfg.server.api_key or "")

            self._pack_row.set_text(self._cfg.models.default_pack)
            self._dir_row.set_text(self._cfg.models.dir)
            self._threads_row.set_value(float(self._cfg.models.threads))
            self._beam_row.set_value(float(self._cfg.models.beam))
            self._low_cpu_row.set_active(bool(self._cfg.models.low_cpu))
            self._idle_unload_row.set_value(float(self._cfg.models.idle_unload_secs))

            self._asr_refine_row.set_selected(
                _index_for_code(ASR_REFINE_CHOICES, self._cfg.asr_refine.popup_second_pass)
            )
            self._llm_provider_row.set_selected(
                _index_for_code(LLM_PROVIDER_OPTIONS, self._cfg.llm.provider)
            )
            self._llm_url_row.set_text(self._cfg.llm.base_url)
            self._llm_key_row.set_text(self._cfg.llm.api_key or "")
            self._llm_model_row.set_text(self._cfg.llm.model)
            self._llm_preset_row.set_selected(
                _index_for_code(LLM_PRESET_OPTIONS, self._cfg.llm.preset)
            )
            self._llm_prompt_row.set_text(self._cfg.llm.custom_prompt)
            self._llm_auto_row.set_active(bool(self._cfg.llm.auto_polish_popup))
        finally:
            self._loading = False
        self._refresh_translation_status()
        self._refresh_diarize_status()
        self._refresh_asr_models_status()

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
            self._sub_record_dir_row.set_text(path)
            self._flush_entry_changes()

    def _refresh_diarize_status(self) -> None:
        if self._diarizer is None:
            self._diar_status_row.set_subtitle("Модуль диаризации отключён")
            self._diar_install_btn.set_sensitive(False)
            return
        diarizer = self._diarizer

        def _probe() -> None:
            st = diarizer.status()
            GLib.idle_add(self._apply_diarize_status, st)

        threading.Thread(target=_probe, daemon=True).start()

    def _apply_diarize_status(self, st: dict[str, Any]) -> bool:
        if self._installing_diar:
            return GLib.SOURCE_REMOVE
        if not st.get("available"):
            self._diar_status_row.set_subtitle("Не установлено (CAM++ + Pyannote 3.0 + TitaNet-Large)")
            self._diar_install_btn.set_label("Установить модели")
            self._diar_install_btn.set_sensitive(True)
        elif st.get("live_ready") and st.get("offline_ready"):
            self._diar_status_row.set_subtitle("Готово: live CAM++ и офлайн Pyannote + TitaNet-Large")
            self._diar_install_btn.set_label("Проверить / обновить")
            self._diar_install_btn.set_sensitive(True)
        elif st.get("error"):
            self._diar_status_row.set_subtitle(f"Ошибка: {str(st['error'])[:60]}")
            self._diar_install_btn.set_sensitive(True)
        else:
            missing = []
            if not st.get("live_ready"):
                missing.append("CAM++")
            if not st.get("offline_ready"):
                missing.append("Pyannote/TitaNet")
            self._diar_status_row.set_subtitle(f"Не хватает моделей: {', '.join(missing)}")
            self._diar_install_btn.set_label("Установить модели")
            self._diar_install_btn.set_sensitive(True)
        return GLib.SOURCE_REMOVE

    def _install_diarize_models(self) -> None:
        if self._installing_diar:
            return
        self._installing_diar = True
        self._diar_install_btn.set_sensitive(False)
        self._diar_status_row.set_subtitle("Установка sherpa-onnx и моделей (~120 МБ)…")

        def _work() -> None:
            error: str | None = None
            try:
                run_install_script("install-diarize.sh", [], self._cfg, timeout=900)
            except Exception as exc:
                error = str(exc)

            def _finish() -> bool:
                self._installing_diar = False
                if error:
                    self._diar_status_row.set_subtitle(f"Ошибка установки: {error[:60]}")
                    self._diar_install_btn.set_sensitive(True)
                else:
                    self._refresh_diarize_status()
                return GLib.SOURCE_REMOVE

            GLib.idle_add(_finish)

        threading.Thread(target=_work, daemon=True).start()

    def _refresh_translation_status(self) -> None:
        if self._translator is None:
            self._tx_status_row.set_subtitle("Модуль перевода отключён")
            self._tx_install_btn.set_sensitive(False)
            return

        translator = self._translator

        def _probe() -> None:
            st = translator.status()
            GLib.idle_add(self._apply_translation_status, st)

        threading.Thread(target=_probe, daemon=True).start()

    def _apply_translation_status(self, st: dict[str, Any]) -> bool:
        if self._installing_tx:
            return GLib.SOURCE_REMOVE
        pairs = st.get("installed_pairs") or []
        if not st.get("available"):
            self._tx_status_row.set_subtitle("Не установлено (требуется EN↔RU)")
            self._tx_install_btn.set_label("Установить EN↔RU")
            self._tx_install_btn.set_sensitive(True)
        elif pairs:
            fmt_pairs = ", ".join(f"{a}→{b}" for a, b in pairs)
            self._tx_status_row.set_subtitle(f"Установлено: {fmt_pairs}")
            self._tx_install_btn.set_label("Обновить EN↔RU")
            self._tx_install_btn.set_sensitive(True)
        elif st.get("error"):
            self._tx_status_row.set_subtitle(f"Ошибка: {str(st['error'])[:60]}")
            self._tx_install_btn.set_sensitive(True)
        else:
            self._tx_status_row.set_subtitle("Среда готова, пакеты не загружены")
            self._tx_install_btn.set_label("Установить EN↔RU")
            self._tx_install_btn.set_sensitive(True)
        return GLib.SOURCE_REMOVE

    def _install_default_packs(self) -> None:
        if self._installing_tx or self._translator is None:
            return
        self._installing_tx = True
        self._tx_install_btn.set_sensitive(False)
        self._tx_status_row.set_subtitle("Установка EN↔RU (может занять 1–2 мин)…")
        translator = self._translator

        def _work() -> None:
            error: str | None = None
            try:
                if translator.is_available():
                    translator.install_pair("en", "ru")
                    translator.install_pair("ru", "en")
                else:
                    run_install_script("install-translate.sh", ["en:ru", "ru:en"], self._cfg, timeout=600)
            except Exception as exc:
                error = str(exc)

            def _finish() -> bool:
                self._installing_tx = False
                if error:
                    self._tx_status_row.set_subtitle(f"Ошибка установки: {error[:60]}")
                    self._tx_install_btn.set_sensitive(True)
                else:
                    self._refresh_translation_status()
                return GLib.SOURCE_REMOVE

            GLib.idle_add(_finish)

        threading.Thread(target=_work, daemon=True).start()

    def _on_entry_changed(self, *_args: Any) -> None:
        if self._loading:
            return
        if self._entry_debounce_id is not None:
            GLib.source_remove(self._entry_debounce_id)
        self._entry_debounce_id = GLib.timeout_add(500, self._flush_entry_changes)

    def _flush_entry_changes(self) -> bool:
        if self._entry_debounce_id is not None:
            GLib.source_remove(self._entry_debounce_id)
            self._entry_debounce_id = None
        self._on_changed()
        return GLib.SOURCE_REMOVE

    def _copy_dictionary(self) -> None:
        if self._dictionary is None:
            return
        self._flush_dict_changes()
        if copy_to_clipboard(self._dictionary.export_text()):
            self.add_toast(Adw.Toast.new("Словарь скопирован в буфер"))

    def _open_dictionary_file(self) -> None:
        if self._dictionary is None:
            return
        self._flush_dict_changes()
        if not self._dictionary.path.exists():
            self._dictionary.save()
        try:
            Gio.AppInfo.launch_default_for_uri(self._dictionary.path.as_uri(), None)
        except Exception:
            try:
                subprocess.Popen(
                    ["xdg-open", str(self._dictionary.path)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                pass

    def _import_dictionary_dialog(self) -> None:
        if self._dictionary is None:
            return
        dialog = Gtk.FileDialog()
        dialog.set_title("Импортировать словарь (dictionary.txt)")
        dialog.open(self, None, self._on_import_dict_finished)

    def _on_import_dict_finished(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        if self._dictionary is None:
            return
        try:
            gfile = dialog.open_finish(result)
        except GLib.Error:
            return
        path = gfile.get_path() if gfile else None
        if not path:
            return
        try:
            raw = Path(path).read_text(encoding="utf-8")
            added = self._dictionary.import_text(raw, replace=False)
            self._loading = True
            try:
                self._dict_buffer.set_text(self._dictionary.export_text())
            finally:
                self._loading = False
            self.add_toast(Adw.Toast.new(f"Импортировано терминов: {added}"))
        except OSError as exc:
            self.add_toast(Adw.Toast.new(f"Ошибка импорта: {exc}"))

    def _export_dictionary_dialog(self) -> None:
        if self._dictionary is None:
            return
        self._flush_dict_changes()
        dialog = Gtk.FileDialog()
        dialog.set_title("Экспортировать словарь")
        dialog.set_initial_name("dictionary.txt")
        dialog.save(self, None, self._on_export_dict_finished)

    def _on_export_dict_finished(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        if self._dictionary is None:
            return
        try:
            gfile = dialog.save_finish(result)
        except GLib.Error:
            return
        path = gfile.get_path() if gfile else None
        if not path:
            return
        try:
            dest = Path(path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(self._dictionary.export_text(), encoding="utf-8")
            self.add_toast(Adw.Toast.new(f"Сохранено: {format_display_path(dest)}"))
        except OSError as exc:
            self.add_toast(Adw.Toast.new(f"Ошибка экспорта: {exc}"))

    def _on_dict_text_changed(self, _buf: Gtk.TextBuffer) -> None:
        if self._loading or self._dictionary is None:
            return
        if self._dict_debounce_id is not None:
            GLib.source_remove(self._dict_debounce_id)
        self._dict_debounce_id = GLib.timeout_add(600, self._flush_dict_changes)

    def _flush_dict_changes(self) -> bool:
        if self._dict_debounce_id is not None:
            GLib.source_remove(self._dict_debounce_id)
            self._dict_debounce_id = None
        if self._dictionary is not None:
            start, end = self._dict_buffer.get_bounds()
            raw = self._dict_buffer.get_text(start, end, False)
            try:
                self._dictionary.set_from_text(raw)
            except Exception as exc:
                log.warning("failed to save dictionary: %s", exc)
        return GLib.SOURCE_REMOVE

    def _on_close_request(self, _win: Gtk.Window) -> bool:
        if self._entry_debounce_id is not None:
            self._flush_entry_changes()
        if self._dict_debounce_id is not None:
            self._flush_dict_changes()
        return False

    def _refresh_asr_models_status(self) -> None:
        if self._sherpa_asr is None:
            self._parakeet_status_row.set_subtitle("Модуль отключён")
            self._gigaam_status_row.set_subtitle("Модуль отключён")
            self._parakeet_install_btn.set_sensitive(False)
            self._gigaam_install_btn.set_sensitive(False)
            return
        client = self._sherpa_asr

        def _probe() -> None:
            st = client.status()
            GLib.idle_add(self._apply_asr_models_status, st)

        threading.Thread(target=_probe, daemon=True).start()

    def _apply_asr_models_status(self, st: dict[str, Any]) -> bool:
        if "parakeet" not in self._installing_asr:
            if st.get("parakeet_v3_ready"):
                self._parakeet_status_row.set_subtitle("Установлено")
                self._parakeet_install_btn.set_label("Готово")
            else:
                self._parakeet_status_row.set_subtitle("Не установлено")
                self._parakeet_install_btn.set_label("Установить")
            self._parakeet_install_btn.set_sensitive(True)
        if "gigaam" not in self._installing_asr:
            if st.get("gigaam_v3_ready"):
                self._gigaam_status_row.set_subtitle("Установлено")
                self._gigaam_install_btn.set_label("Готово")
            else:
                self._gigaam_status_row.set_subtitle("Не установлено")
                self._gigaam_install_btn.set_label("Установить")
            self._gigaam_install_btn.set_sensitive(True)
        return GLib.SOURCE_REMOVE

    def _install_asr_model(self, target: str) -> None:
        if target in self._installing_asr:
            return
        self._installing_asr.add(target)
        row = self._parakeet_status_row if target == "parakeet" else self._gigaam_status_row
        btn = self._parakeet_install_btn if target == "parakeet" else self._gigaam_install_btn
        btn.set_sensitive(False)
        row.set_subtitle("Скачивание и проверка модели…")

        def _work() -> None:
            error: str | None = None
            try:
                run_install_script("install-asr-models.sh", [target], self._cfg, timeout=1800)
            except Exception as exc:
                error = str(exc)

            def _finish() -> bool:
                self._installing_asr.discard(target)
                if error:
                    row.set_subtitle(f"Ошибка: {error[:60]}")
                    btn.set_sensitive(True)
                else:
                    self._refresh_asr_models_status()
                return GLib.SOURCE_REMOVE

            GLib.idle_add(_finish)

        threading.Thread(target=_work, daemon=True).start()

    def _on_llm_provider_changed(self, *_args: Any) -> None:
        if self._loading:
            return
        provider = LLM_PROVIDER_OPTIONS[self._llm_provider_row.get_selected()][0]
        cur_url = self._llm_url_row.get_text().strip()
        if provider == "openai" and cur_url in ("", "http://127.0.0.1:11434"):
            self._loading = True
            self._llm_url_row.set_text("http://127.0.0.1:8000/v1")
            self._loading = False
        elif provider == "ollama" and cur_url in ("", "http://127.0.0.1:8000/v1"):
            self._loading = True
            self._llm_url_row.set_text("http://127.0.0.1:11434")
            self._loading = False
        self._on_changed()

    def _test_llm_connection(self) -> None:
        if self._llm_polisher is None:
            return
        self._flush_entry_changes()
        polisher = self._llm_polisher
        llm_cfg = self._cfg.llm
        self._llm_test_btn.set_sensitive(False)

        def _work() -> None:
            ok, msg, models = polisher.test_connection(llm_cfg)

            def _done() -> bool:
                self._llm_test_btn.set_sensitive(True)
                if ok and models and not self._llm_model_row.get_text().strip():
                    self._llm_model_row.set_text(models[0])
                    self._flush_entry_changes()
                self.add_toast(Adw.Toast.new(msg))
                return GLib.SOURCE_REMOVE

            GLib.idle_add(_done)

        threading.Thread(target=_work, daemon=True).start()

    def _on_changed(self, *_args: Any) -> None:
        if self._loading:
            return
        if self._entry_debounce_id is not None:
            GLib.source_remove(self._entry_debounce_id)
            self._entry_debounce_id = None
        self._cfg.dictation.default_lang = LANG_CHOICES[self._lang_row.get_selected()][0]
        self._cfg.dictation.activation = ACTIVATION_CHOICES[self._activation_row.get_selected()][0]
        self._cfg.dictation.vad_auto_stop_ms = int(self._vad_row.get_value())
        self._cfg.dictation.insertion_backend = BACKEND_CHOICES[self._backend_row.get_selected()][0]
        self._cfg.dictation.mic_noise_filter = MIC_NOISE_FILTER_OPTIONS[
            self._mic_filter_row.get_selected()
        ][0]
        self._cfg.dictation.auto_learn_dictionary = bool(self._auto_learn_row.get_active())
        self._cfg.dictation.auto_replace_threshold = int(self._auto_replace_thr_row.get_value())

        self._cfg.dictation.exclude_langs = parse_lang_list(self._exclude_langs_row.get_text())

        self._cfg.dictation.history_enabled = bool(self._hist_enabled_row.get_active())
        self._cfg.dictation.history_limit = int(self._hist_limit_row.get_value())

        self._cfg.subtitles.source = SUB_SOURCE_CHOICES[self._sub_source_row.get_selected()][0]
        self._cfg.subtitles.font_size = int(self._sub_font_row.get_value())
        self._cfg.subtitles.opacity = round(float(self._sub_opacity_row.get_value()) / 100.0, 2)
        self._cfg.subtitles.show_speaker_labels = bool(self._sub_speakers_row.get_active())
        self._cfg.subtitles.export_style = SUB_EXPORT_STYLE_CHOICES[
            self._sub_export_style_row.get_selected()
        ][0]
        self._cfg.subtitles.export_include_speakers = bool(self._sub_export_speakers_row.get_active())
        self._cfg.subtitles.export_include_timestamps = bool(self._sub_export_ts_row.get_active())
        self._cfg.subtitles.export_include_translation = bool(self._sub_export_trans_row.get_active())
        self._cfg.subtitles.record_audio = bool(self._sub_record_row.get_active())
        self._cfg.subtitles.record_format = RECORD_FORMAT_OPTIONS[
            self._sub_record_fmt_row.get_selected()
        ][0]
        rec_dir = self._sub_record_dir_row.get_text().strip()
        if rec_dir:
            self._cfg.subtitles.record_dir = rec_dir

        self._cfg.diarization.live_mode = DIARIZE_LIVE_CHOICES[
            self._diar_mode_row.get_selected()
        ][0]
        self._cfg.diarization.timbre_threshold = round(float(self._diar_timbre_thr_row.get_value()), 2)
        self._cfg.diarization.neural_threshold = round(float(self._diar_neural_thr_row.get_value()), 2)
        self._cfg.diarization.max_speakers = int(self._diar_max_spk_row.get_value())

        self._cfg.translation.display_mode = TRANS_MODE_CHOICES[self._tx_mode_row.get_selected()][0]
        self._cfg.translation.target_lang = TRANS_TARGET_CHOICES[self._tx_target_row.get_selected()][0]

        host = self._host_row.get_text().strip()
        if host:
            self._cfg.server.host = host
        self._cfg.server.port = int(self._port_row.get_value())
        api_key = self._api_key_row.get_text().strip()
        self._cfg.server.api_key = api_key or None

        pack = self._pack_row.get_text().strip()
        if pack:
            self._cfg.models.default_pack = pack
        mdir = self._dir_row.get_text().strip()
        if mdir:
            self._cfg.models.dir = mdir
        self._cfg.models.threads = int(self._threads_row.get_value())
        self._cfg.models.beam = int(self._beam_row.get_value())
        self._cfg.models.low_cpu = bool(self._low_cpu_row.get_active())
        self._cfg.models.idle_unload_secs = int(self._idle_unload_row.get_value())

        self._cfg.asr_refine.popup_second_pass = ASR_REFINE_CHOICES[
            self._asr_refine_row.get_selected()
        ][0]
        self._cfg.llm.provider = LLM_PROVIDER_OPTIONS[self._llm_provider_row.get_selected()][0]
        llm_url = self._llm_url_row.get_text().strip()
        if llm_url:
            self._cfg.llm.base_url = llm_url
        llm_key = self._llm_key_row.get_text().strip()
        self._cfg.llm.api_key = llm_key or None
        self._cfg.llm.model = self._llm_model_row.get_text().strip()
        self._cfg.llm.preset = LLM_PRESET_OPTIONS[self._llm_preset_row.get_selected()][0]
        self._cfg.llm.custom_prompt = self._llm_prompt_row.get_text().strip()
        self._cfg.llm.auto_polish_popup = bool(self._llm_auto_row.get_active())

        try:
            self._cfg.save()
        except Exception as exc:
            log.warning("failed to save config: %s", exc)
        self._on_config_changed()


class HistoryWindow(Adw.Window):
    """Full dictation history viewer with search, copy, delete, and clear actions."""

    def __init__(
        self,
        app: Adw.Application,
        history: HistoryStore,
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(application=app, title="История диктовок — tyni-gui")
        self._history = history
        self._on_changed = on_changed

        self.set_default_size(620, 500)
        self.set_hide_on_close(True)

        self._build_ui()
        self.refresh()

    def _build_ui(self) -> None:
        self._toast_overlay = Adw.ToastOverlay()
        self.set_content(self._toast_overlay)

        toolbar_view = Adw.ToolbarView()
        self._toast_overlay.set_child(toolbar_view)

        header = Adw.HeaderBar()
        toolbar_view.add_top_bar(header)

        clear_btn = Gtk.Button(label="Очистить всё")
        clear_btn.add_css_class("destructive-action")
        clear_btn.connect("clicked", lambda _b: self._clear_all())
        header.pack_end(clear_btn)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        body.set_margin_top(10)
        body.set_margin_bottom(10)
        body.set_margin_start(12)
        body.set_margin_end(12)
        toolbar_view.set_content(body)

        self._search_entry = Gtk.SearchEntry()
        self._search_entry.set_placeholder_text("Поиск по тексту, языку или режиму…")
        self._search_entry.connect("search-changed", lambda _e: self.refresh())
        body.append(self._search_entry)

        self._stack = Gtk.Stack()
        self._stack.set_vexpand(True)
        body.append(self._stack)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._listbox = Gtk.ListBox()
        self._listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        self._listbox.add_css_class("boxed-list")
        scroll.set_child(self._listbox)
        self._stack.add_named(scroll, "list")

        empty = Adw.StatusPage(
            icon_name="edit-find-symbolic",
            title="История пуста",
            description="Нет записей, соответствующих фильтру.",
        )
        self._stack.add_named(empty, "empty")

    def refresh(self) -> None:
        while (child := self._listbox.get_first_child()) is not None:
            self._listbox.remove(child)

        query = self._search_entry.get_text()
        entries = self._history.search(query)
        if not entries:
            self._stack.set_visible_child_name("empty")
            return

        self._stack.set_visible_child_name("list")
        for entry in entries:
            self._listbox.append(self._make_row(entry))

    def _make_row(self, entry: HistoryEntry) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        outer.set_margin_top(8)
        outer.set_margin_bottom(8)
        outer.set_margin_start(10)
        outer.set_margin_end(8)
        row.set_child(outer)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        text_box.set_hexpand(True)
        outer.append(text_box)

        ts_str = datetime.fromtimestamp(entry.ts).strftime("%Y-%m-%d %H:%M:%S") if entry.ts else ""
        meta = Gtk.Label(label=f"{ts_str}  [{entry.lang} · {entry.mode}]".strip())
        meta.set_xalign(0.0)
        meta.add_css_class("dim-label")
        text_box.append(meta)

        content = Gtk.Label(label=entry.text)
        content.set_xalign(0.0)
        content.set_wrap(True)
        content.set_selectable(True)
        text_box.append(content)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        actions.set_valign(Gtk.Align.START)
        outer.append(actions)

        copy_btn = Gtk.Button.new_from_icon_name("edit-copy-symbolic")
        copy_btn.add_css_class("flat")
        copy_btn.set_tooltip_text("Копировать")
        copy_btn.connect("clicked", lambda _b, t=entry.text: self._copy(t))
        actions.append(copy_btn)

        del_btn = Gtk.Button.new_from_icon_name("user-trash-symbolic")
        del_btn.add_css_class("flat")
        del_btn.set_tooltip_text("Удалить")
        del_btn.connect("clicked", lambda _b, e=entry: self._delete(e))
        actions.append(del_btn)

        return row

    def _copy(self, text: str) -> None:
        if copy_to_clipboard(text):
            self._toast_overlay.add_toast(Adw.Toast.new("Скопировано в буфер обмена"))

    def _delete(self, entry: HistoryEntry) -> None:
        if self._history.remove_entry(entry.ts, entry.text):
            self.refresh()
            if self._on_changed:
                self._on_changed()

    def _clear_all(self) -> None:
        self._history.clear()
        self.refresh()
        self._toast_overlay.add_toast(Adw.Toast.new("История очищена"))
        if self._on_changed:
            self._on_changed()
