from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import urllib.request

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib

from .config import AppConfig, HistoryStore
from .diarization import DiarizationClient
from .dictionary import PersonalDictionary
from .hotkeys import DbusTriggerService, PortalGlobalShortcuts, add_unix_signal
from .insertion import InsertionManager
from .insertion.clipboard import copy_to_clipboard, send_notification
from .instant_dictation import InstantDictationController
from .llm_polish import LlmPolishClient
from .popup_window import PopupDictationWindow
from .settings_window import HistoryWindow, SettingsWindow
from .sherpa_asr import SherpaAsrClient
from .subtitles_window import SubtitlesWindow
from .transcribe_window import TranscribeWindow
from .translation import ArgosTranslationClient
from .tray import StatusNotifierTray

log = logging.getLogger("tyni_gui")


class TyniApp(Adw.Application):
    def __init__(self, self_check_secs: float | None = None) -> None:
        super().__init__(application_id="io.github.tyni_gui")
        self._self_check_secs = self_check_secs
        self._cfg = AppConfig.load()
        self._history = HistoryStore(
            enabled=self._cfg.dictation.history_enabled,
            limit=self._cfg.dictation.history_limit,
        )
        self._dictionary = PersonalDictionary()
        self._insertion = InsertionManager(mode=self._cfg.dictation.insertion_backend)
        self._translator = ArgosTranslationClient(
            packages_dir=self._cfg.translation.packages_dir,
            venv_dir=self._cfg.translation.venv_dir,
            compute_type=self._cfg.translation.compute_type,
            exclude_langs=self._cfg.dictation.exclude_langs,
        )
        self._diarizer = DiarizationClient(
            models_dir=self._cfg.diarization.models_dir,
            venv_dir=self._cfg.diarization.venv_dir,
            threads=self._cfg.diarization.threads,
        )
        self._sherpa_asr = SherpaAsrClient(
            models_dir=self._cfg.asr_refine.models_dir,
            venv_dir=self._cfg.diarization.venv_dir,
            threads=self._cfg.asr_refine.threads,
        )
        self._llm_polisher = LlmPolishClient()
        self._daemon_online = False
        self._ibus_proc: subprocess.Popen[bytes] | None = None

        self._tray: StatusNotifierTray | None = None
        self._popup: PopupDictationWindow | None = None
        self._transcribe_win: TranscribeWindow | None = None
        self._subtitles_win: SubtitlesWindow | None = None
        self._settings_win: SettingsWindow | None = None
        self._history_win: HistoryWindow | None = None
        self._instant: InstantDictationController | None = None
        self._dbus_trigger: DbusTriggerService | None = None
        self._portal: PortalGlobalShortcuts | None = None
        self._health_timer_id: int | None = None

    def do_activate(self) -> None:
        if self._tray is not None:
            self._open_popup()
            return

        # Keep running in tray with no visible windows.
        self.hold()

        self._start_ibus_engine()

        self._popup = PopupDictationWindow(
            app=self,
            cfg=self._cfg,
            history=self._history,
            insertion=self._insertion,
            on_state_change=self._refresh_tray,
            dictionary=self._dictionary,
            sherpa_asr=self._sherpa_asr,
            llm_polisher=self._llm_polisher,
        )
        self._instant = InstantDictationController(
            cfg=self._cfg,
            history=self._history,
            insertion=self._insertion,
            on_state_change=self._refresh_tray,
            dictionary=self._dictionary,
        )
        self._transcribe_win = TranscribeWindow(
            app=self,
            cfg=self._cfg,
            translator=self._translator,
            diarizer=self._diarizer,
            sherpa_asr=self._sherpa_asr,
        )
        self._subtitles_win = SubtitlesWindow(
            app=self,
            cfg=self._cfg,
            on_state_change=self._refresh_tray,
            translator=self._translator,
            diarizer=self._diarizer,
            on_open_in_transcribe=self._open_recording_in_transcribe,
            dictionary=self._dictionary,
        )
        self._settings_win = SettingsWindow(
            app=self,
            cfg=self._cfg,
            on_config_changed=self._on_config_changed,
            translator=self._translator,
            diarizer=self._diarizer,
            dictionary=self._dictionary,
            sherpa_asr=self._sherpa_asr,
            llm_polisher=self._llm_polisher,
        )
        self._history_win = HistoryWindow(
            app=self,
            history=self._history,
            on_changed=self._refresh_tray,
        )

        self._tray = StatusNotifierTray(
            on_popup=self._open_popup,
            on_instant=self._toggle_instant,
            on_stop=self._stop_all,
            on_transcribe=self._open_transcribe,
            on_subtitles=self._toggle_subtitles,
            on_history=self._open_history,
            on_settings=self._open_settings,
            on_set_lang=self._set_lang,
            on_toggle_activation=self._toggle_activation,
            on_copy_history=self._copy_history,
            on_clear_history=self._clear_history,
            on_quit=self._shutdown,
            get_state=self._tray_state,
            get_history=self._history.list,
        )
        self._tray.start()

        self._dbus_trigger = DbusTriggerService(self._handle_trigger)
        self._portal = PortalGlobalShortcuts(
            on_activated=self._on_shortcut_activated,
            on_deactivated=self._on_shortcut_deactivated,
        )
        self._portal.start()

        self._check_daemon_health()
        self._health_timer_id = GLib.timeout_add_seconds(5, self._check_daemon_health)

        add_unix_signal(signal.SIGINT, lambda: (self._shutdown(), GLib.SOURCE_REMOVE)[1])
        add_unix_signal(signal.SIGTERM, lambda: (self._shutdown(), GLib.SOURCE_REMOVE)[1])

        if self._self_check_secs is not None:
            GLib.timeout_add(int(self._self_check_secs * 1000), lambda: (self._shutdown(), GLib.SOURCE_REMOVE)[1])

    def _start_ibus_engine(self) -> None:
        if self._cfg.dictation.insertion_backend == "clipboard":
            return
        if self._ibus_proc is not None and self._ibus_proc.poll() is None:
            return
        python_root = str(Path(__file__).resolve().parents[1])
        env = os.environ.copy()
        existing_pp = env.get("PYTHONPATH", "")
        if python_root not in existing_pp.split(os.pathsep):
            env["PYTHONPATH"] = f"{python_root}{os.pathsep}{existing_pp}" if existing_pp else python_root
        try:
            self._ibus_proc = subprocess.Popen(
                [sys.executable, "-m", "tyni_gui.insertion.ibus_engine"],
                env=env,
                stdout=subprocess.DEVNULL,
            )
            log.info("spawned tyni-ibus-engine (pid=%d)", self._ibus_proc.pid)
        except Exception as exc:
            log.warning("failed to start tyni-ibus-engine: %s", exc)

    def _tray_state(self) -> dict:
        rec = bool(
            (self._popup and self._popup.is_recording)
            or (self._instant and self._instant.is_recording)
            or (self._subtitles_win and self._subtitles_win.is_running)
        )
        return {
            "lang": self._cfg.dictation.default_lang,
            "recording": rec,
            "activation": self._cfg.dictation.activation,
            "daemon_online": self._daemon_online,
        }

    def _refresh_tray(self) -> None:
        if self._tray is None:
            return
        st = self._tray_state()
        if st["recording"]:
            icon = "media-record-symbolic"
            tip = f"Запись ({st['lang']})"
        elif not st["daemon_online"]:
            icon = "dialog-warning-symbolic"
            tip = "tynid офлайн"
        else:
            icon = "audio-input-microphone-symbolic"
            tip = f"tyni-gui готов ({st['lang']})"
        self._tray.update(icon_name=icon, tooltip=tip)

    def _check_daemon_health(self) -> bool:
        url = self._cfg.server.health_url

        def _probe() -> None:
            online = False
            try:
                with urllib.request.urlopen(url, timeout=1.5) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        online = bool(data.get("status") == "ok")
            except Exception:
                online = False
            GLib.idle_add(self._set_daemon_online, online)

        threading.Thread(target=_probe, daemon=True).start()
        return GLib.SOURCE_CONTINUE

    def _set_daemon_online(self, online: bool) -> bool:
        if online != self._daemon_online:
            self._daemon_online = online
            self._refresh_tray()
        return GLib.SOURCE_REMOVE

    def _handle_trigger(self, action: str) -> None:
        if action == "popup":
            self._open_popup()
        elif action == "instant":
            self._toggle_instant()
        elif action == "stop":
            self._stop_all()
        elif action == "transcribe":
            self._open_transcribe()
        elif action == "subtitles":
            self._toggle_subtitles()
        else:
            log.warning("unknown trigger action: %s", action)

    def _on_shortcut_activated(self, shortcut_id: str) -> None:
        if self._cfg.dictation.activation == "push_to_talk":
            if shortcut_id == "dictate-popup" and self._popup:
                self._popup.open_and_start(clear=True)
            elif shortcut_id == "dictate-instant" and self._instant:
                self._instant.start()
            elif shortcut_id == "live-subtitles":
                self._handle_trigger("subtitles")
            return
        if shortcut_id == "dictate-popup":
            self._open_popup()
        elif shortcut_id == "dictate-instant":
            self._toggle_instant()
        elif shortcut_id == "live-subtitles":
            self._handle_trigger("subtitles")

    def _on_shortcut_deactivated(self, shortcut_id: str) -> None:
        if self._cfg.dictation.activation != "push_to_talk":
            return
        if shortcut_id == "dictate-popup" and self._popup and self._popup.is_recording:
            self._popup.stop_recording()
        elif shortcut_id == "dictate-instant" and self._instant and self._instant.is_recording:
            self._instant.stop()

    def _open_popup(self) -> None:
        if self._instant and self._instant.is_recording:
            self._instant.cancel()
        if self._popup is not None:
            if self._popup.is_visible() and self._popup.is_recording:
                self._popup.stop_recording()
            else:
                self._popup.open_and_start(clear=not self._popup.is_visible())

    def _toggle_instant(self) -> None:
        if self._popup and self._popup.is_recording:
            self._popup.cancel_and_close()
        if self._instant is not None:
            self._instant.toggle()

    def _stop_all(self) -> None:
        if self._popup and self._popup.is_recording:
            self._popup.stop_recording()
        if self._instant and self._instant.is_recording:
            self._instant.stop()
        if self._subtitles_win and self._subtitles_win.is_running:
            self._subtitles_win.stop()

    def _open_transcribe(self) -> None:
        if self._transcribe_win is not None:
            self._transcribe_win.present()

    def _open_recording_in_transcribe(self, path) -> None:
        if self._transcribe_win is not None:
            self._transcribe_win.open_with_file(path, enable_diarization=True)

    def _toggle_subtitles(self) -> None:
        if self._subtitles_win is not None:
            self._subtitles_win.toggle()

    def _open_history(self) -> None:
        if self._history_win is not None:
            self._history_win.refresh()
            self._history_win.present()

    def _open_settings(self) -> None:
        if self._settings_win is not None:
            self._dictionary.load()
            self._settings_win.sync_from_config()
            self._settings_win.present()

    def _on_config_changed(self) -> None:
        self._history.enabled = self._cfg.dictation.history_enabled
        self._history.limit = max(1, self._cfg.dictation.history_limit)
        self._insertion.mode = self._cfg.dictation.insertion_backend
        self._insertion.reset_backoff()
        if self._cfg.dictation.insertion_backend != "clipboard":
            self._start_ibus_engine()
        if self._popup is not None:
            self._popup.sync_config()
        if self._instant is not None:
            self._instant.sync_config()
        if self._subtitles_win is not None:
            self._subtitles_win.sync_config()
        self._translator.update_config(
            packages_dir=self._cfg.translation.packages_dir,
            venv_dir=self._cfg.translation.venv_dir,
            compute_type=self._cfg.translation.compute_type,
            exclude_langs=self._cfg.dictation.exclude_langs,
        )
        self._diarizer.update_config(
            models_dir=self._cfg.diarization.models_dir,
            venv_dir=self._cfg.diarization.venv_dir,
            threads=self._cfg.diarization.threads,
        )
        self._sherpa_asr.update_config(
            models_dir=self._cfg.asr_refine.models_dir,
            venv_dir=self._cfg.diarization.venv_dir,
            threads=self._cfg.asr_refine.threads,
        )
        self._refresh_tray()

    def _set_lang(self, lang: str) -> None:
        self._cfg.dictation.default_lang = lang
        try:
            self._cfg.save()
        except Exception:
            pass
        if self._popup is not None:
            self._popup.sync_config()
        self._refresh_tray()

    def _toggle_activation(self) -> None:
        self._cfg.dictation.activation = (
            "push_to_talk" if self._cfg.dictation.activation == "toggle" else "toggle"
        )
        try:
            self._cfg.save()
        except Exception:
            pass
        self._refresh_tray()

    def _copy_history(self, text: str) -> None:
        if copy_to_clipboard(text):
            send_notification("Скопировано из истории", text[:80])

    def _clear_history(self) -> None:
        self._history.clear()
        self._refresh_tray()

    def _shutdown(self) -> None:
        if self._health_timer_id is not None:
            GLib.source_remove(self._health_timer_id)
            self._health_timer_id = None
        if self._instant:
            self._instant.cancel()
        if self._popup:
            self._popup.cancel_and_close()
        if self._transcribe_win:
            self._transcribe_win.shutdown()
        if self._subtitles_win:
            self._subtitles_win.shutdown()
        self._translator.close()
        self._diarizer.close()
        self._sherpa_asr.close()
        if self._portal:
            self._portal.close()
        if self._dbus_trigger:
            self._dbus_trigger.close()
        if self._tray:
            self._tray.close()
        if self._ibus_proc is not None and self._ibus_proc.poll() is None:
            self._ibus_proc.terminate()
            try:
                self._ibus_proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                self._ibus_proc.kill()
        self.release()
        self.quit()
