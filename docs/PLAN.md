# tyni-gui Implementation Plan & Progress

> This file preserves the full project state. Stages 1–4 are complete.
> Companion architecture spec: [DESIGN.md](./DESIGN.md). User guide: [../README.md](../README.md) ([Русский](./README.ru.md)). Troubleshooting: [TROUBLESHOOTING.md](./TROUBLESHOOTING.md) ([Русский](./TROUBLESHOOTING.ru.md)).

---

## 1. Current Status (Stages 1–4 Complete)

### Verified Environment
- **OS / Desktop:** Ubuntu 26.04.1 LTS, GNOME on Wayland (`XDG_SESSION_TYPE=wayland`, `XDG_CURRENT_DESKTOP=ubuntu:GNOME`), 12-core AMD CPU (Radeon 680M), 13 GiB RAM.
- **Audio / System:** PipeWire 1.6.2 (`pw-record`), IBus 1.0 (`ibus-daemon --panel disable` + `ibus-portal`), GStreamer 1.0 (`gst-launch-1.0` + `decodebin`), `wl-copy`, `xclip`, `notify-send`, `gdbus`.
- **GNOME Shell:** `ubuntu-appindicators@ubuntu.com` enabled (native D-Bus `StatusNotifierItem` + `com.canonical.dbusmenu` supported).
- **Portals:** `org.freedesktop.portal.GlobalShortcuts` and `RemoteDesktop` exposed on session bus.
- **Toolchains:**
  - Rust installed locally via `rustup` in `~/.cargo` (`rustc 1.101.0`, `cargo 1.101.0`, edition 2024).
  - System Python 3.14.4 with PyGObject (`Gtk 4.0`, `Adw 1`, `IBus 1.0`, `Gst 1.0`, `Soup 3.0`, `GLib 2.0`, `Gio 2.0`), `requests`, `dbus`, `dasbus`, `tomllib` (no venv required).

### Downloaded Models (`~/.local/share/tyni-gui/models/`)
- `en-ru-uk.tzf` — 36.5 MiB (INT4 Zipformer2 pack: English, Russian, Ukrainian)
- `silero_vad.onnx` — 2.1 MiB (Silero VAD)
- `tinylid.bin` — 4.2 MiB (spoken language identification, 78 languages)
- `tinypar.tpar` — 0.8 MiB (paragraph & line-break formatter)

### Local Installation (via `scripts/install-local.sh`)
- Binaries/wrappers: `~/.local/bin/{tynid,tyni,tyni-gui,tyni-ibus-engine}`
- Desktop entry: `~/.local/share/applications/io.github.tyni_gui.desktop`
- Systemd user units: `~/.config/systemd/user/{tynid.service,tyni-gui.service}`

### Stage 1 Checklist
- [x] Architecture & design specification (`docs/DESIGN.md`, `.gitignore`)
- [x] Local Rust toolchain (`rustup` in `~/.cargo`)
- [x] Rust workspace (`Cargo.toml`, `crates/tyni-core`, `crates/tynid`, `crates/tyni-cli`)
  - [x] `tyni-core`: config (`~/.config/tyni-gui/config.toml`), Hugging Face model downloader/unpacker, word/SRT/VTT formatter, `tinyasr` engine (`Session`, `Transcription`, `tinylid`, `tinypar`), WAV + GStreamer/`ffmpeg` audio decoder
  - [x] `tynid`: `127.0.0.1:8765`, optional Bearer auth, `GET /health`, `GET /v1/models`, `POST /v1/audio/transcriptions` (`json`, `text`, `srt`, `vtt`, `verbose_json`), `GET /ws/stream`, background warm-up & optional idle unload
  - [x] `tyni` CLI: `status`, `models list|download`, `transcribe`, `trigger popup|instant|subtitles|stop`
- [x] Models downloaded & verified (~209 ms warm load time)
- [x] Python GTK4 / Libadwaita desktop suite (`python/tyni_gui/`)
  - [x] `config.py` (`AppConfig`, `HistoryStore` capped at 30 items)
  - [x] `audio.py` (`PipeWireRecorder` via `pw-record`)
  - [x] `ws_client.py` (`DaemonWsClient` via `Soup.Session`)
  - [x] `buffer_controller.py` + `popup_window.py` (two-step popup dictation with live streaming, safe edit protection against `replace`, resume at cursor, `Enter` insert, `Shift+Enter` newline, `Esc` cancel)
  - [x] `instant_dictation.py` (direct dictation with IBus preedit + clipboard fallback)
  - [x] `insertion/` (`base.py`, `clipboard.py`, `ibus_constants.py`, `ibus_engine.py`, `ibus_backend.py`, `manager.py`)
  - [x] `hotkeys.py` (`PortalGlobalShortcuts` + `DbusTriggerService` `io.github.tyni_gui.App`)
  - [x] `tray.py` (D-Bus `StatusNotifierItem` + `dbusmenu`)
  - [x] `app.py`, `__main__.py`
- [x] Systemd user units, `.desktop` file, and `scripts/install-local.sh`
- [x] Verification passed:
  - `cargo test --workspace` — **7/7 passed** (`tyni-core`: 6, `tynid`: 1, `tyni-cli`: 0)
  - `cargo build --release` — succeeded
  - `python3 -m unittest discover -s python/tests -v` — **9/9 passed**
  - Live `tynid` smoke test — `/health`, `/v1/models`, all 5 `/v1/audio/transcriptions` formats (HTTP 200), `/ws/stream` (`ready` → `partial` → `final`)
  - Live `tyni-ibus-engine` probe on GNOME Wayland — `IBusBridge.Ping(): True`, dynamic switch `xkb:us::eng` → `tyni-asr` (`IsEnabled(): True`) → restored `xkb:us::eng`
  - Live `tyni-gui --debug --self-check 2.0` — exit 0, `StatusNotifierItem` registered, `io.github.tyni_gui.App.Ping()` → `(true,)`

### Stage 2 Checklist
- [x] Stage 1 polish:
  - [x] Removed unused `thiserror` from root `Cargo.toml` (zero Cargo warnings)
  - [x] Added `org.freedesktop.host.portal.Registry.Register("io.github.tyni_gui", {})` prior to `CreateSession` in `python/tyni_gui/hotkeys.py`
  - [x] Replaced `GLib.unix_signal_add` with `GLibUnix.signal_add` helper in `python/tyni_gui/app.py` and `python/tyni_gui/insertion/ibus_engine.py`
- [x] Backend enhancements (`tyni-core` + `tynid` + `tyni-cli`):
  - [x] `TranscribeOptions`, `TranscribeProgress`, and `parse_prompt_phrases` forwarding OpenAI `prompt` into `tinyasr::Transcription::set_context_phrases`
  - [x] Streaming progress callback in `AsrEngine::transcribe_pcm_with_progress`
  - [x] `POST /v1/audio/transcriptions` updated with `prompt` support and shared multipart/rendering helpers
  - [x] `POST /v1/audio/transcriptions/stream` SSE endpoint (`decoding` → `progress` → `result` / `error`) behind the same Bearer auth and 256 MiB body limit
  - [x] `tyni transcribe --prompt` and `tyni trigger transcribe`
- [x] GTK4 / Libadwaita Offline Transcription UI:
  - [x] `python/tyni_gui/transcription_queue.py`: thread-safe queue model, state transitions, batch filename disambiguation, export helpers, SSE stream client with cancellation
  - [x] `python/tyni_gui/transcribe_window.py`: drag-and-drop (`Gtk.DropTarget` with `Gdk.FileList` & `Gio.File`), `Gtk.FileDialog` open/save/batch folder picker, per-file progress bar, cancel/retry/clear controls, language/format/prompt controls, preview pane, copy/save/batch export
  - [x] Wired into tray menu (`Транскрибация файлов…`), `DbusTriggerService` (`transcribe`), and `TyniApp` lifecycle
- [x] Stage 2 verification passed:
  - `cargo test --workspace --offline` — **11/11 passed** (`tyni-core`: 8, `tynid`: 3, `tyni-cli`: 0)
  - `cargo build --release --offline` — succeeded (zero warnings)
  - `python3 -m unittest discover -s python/tests -v` — **15/15 passed**
  - Live `tynid` smoke test (`127.0.0.1:18765`, `--no-auto-download`) — `/health` (`loaded: true`), `POST /v1/audio/transcriptions` with `prompt` (`verbose_json`, `srt`, `vtt` HTTP 200), `POST /v1/audio/transcriptions/stream` SSE (`decoding` → `progress` → `result`)
  - Live `tyni-gui --debug --self-check 2.0` — exit 0, `StatusNotifierItem` registered, `io.github.tyni_gui.App` exported, `TranscribeWindow` initialized
  - `./scripts/install-local.sh` — updated local wrappers and release symlinks

### Stage 3 Checklist
- [x] Config, history, WebSocket, and portal enhancements:
  - [x] Added `[subtitles]` section (`SubtitlesConfig`) in `crates/tyni-core/src/config.rs` and `python/tyni_gui/config.py`
  - [x] Added `HistoryStore.search` and `HistoryStore.remove_entry`
  - [x] Added `DaemonWsClient.update_connection` and `sync_config()` in `PopupDictationWindow` / `InstantDictationController`
  - [x] Switched `PortalGlobalShortcuts` to a private session D-Bus connection so `org.freedesktop.host.portal.Registry.Register("io.github.tyni_gui", {})` succeeds even outside a `.desktop`/cgroup scope
- [x] PipeWire device enumeration & sink monitor capture (`python/tyni_gui/audio.py`):
  - [x] `AudioDevice`, `parse_wpctl_status`, `parse_pactl_short`, `list_pipewire_devices`, `build_pw_record_cmd`
  - [x] `PipeWireRecorder(..., capture_sink=True)` using `pw-record -P stream.capture.sink=true`
- [x] Live Subtitles floating window:
  - [x] `python/tyni_gui/subtitles_model.py`: `SubtitleCue`, `SubtitlesTranscript` (partial/commit/replace, dual `[Я]` / `[Система]` labels, rolling lines, TXT/SRT export)
  - [x] `python/tyni_gui/subtitles_window.py`: frameless translucent GTK4 overlay with `Gtk.WindowHandle`, dynamic CSS opacity/font size, `System` / `Mic` / `Both` capture (dual streams for `Both`), PipeWire sink/source pickers, Copy & Save `.srt` / `.txt`
- [x] Settings & History UI (`python/tyni_gui/settings_window.py`):
  - [x] `SettingsWindow` (`Adw.PreferencesWindow`) bound to `~/.config/tyni-gui/config.toml` (dictation, history, subtitles, server, models)
  - [x] `HistoryWindow` (`Adw.Window`) with search/filter, copy, delete, clear all
- [x] Wired into tray menu (`Живые субтитры`, `Вся история…`, `Настройки…`), `DbusTriggerService` (`subtitles`), and `TyniApp` lifecycle
- [x] Created `README.md` with quickstart, `systemd --user`, GNOME Custom Shortcuts, OpenAI API (`curl` & Python SDK), config reference, and GNOME Wayland notes
- [x] Stage 3 verification passed:
  - `cargo test --workspace --offline` — **12/12 passed** (`tyni-core`: 9, `tynid`: 3, `tyni-cli`: 0)
  - `cargo build --release --offline` — succeeded (zero warnings)
  - `python3 -m unittest discover -s python/tests -v` — **22/22 passed**
  - Live `list_pipewire_devices()` — enumerated real PipeWire sinks (`45` default, `53` HDMI) and source (`44` default)
  - Live `tyni-gui --debug --self-check 2.5` — exit 0, `registered host app id io.github.tyni_gui with portal registry`, `GlobalShortcuts session created`, `StatusNotifierItem` registered, all Stage 3 windows initialized
  - `./scripts/install-local.sh` — updated local wrappers and release symlinks

### Stage 3.1 — Offline Subtitles Auto-Translation (Argos Translate)
- [x] Added `[translation]` config schema (`display_mode`, `target_lang`, `packages_dir`, `venv_dir`, `compute_type`) in `crates/tyni-core/src/config.rs` and `python/tyni_gui/config.py`
- [x] Created isolated pure-Python translation package `python/tyni_gui/translation/`:
  - [x] `worker.py`: persistent JSON-lines worker (`ARGOS_CHUNK_TYPE=MINISBD`, `ARGOS_STANZA_AVAILABLE=0`, `ARGOS_COMPUTE_TYPE=int8`, `ARGOS_DEVICE_TYPE=cpu`) with minimal `stanza` stub to avoid ~3 GiB PyTorch/CUDA downloads
  - [x] `client.py`: thread-safe `ArgosTranslationClient`
  - [x] `formats.py`: heuristic language detection + format-preserving translators for `srt`, `vtt`, `txt`, `verbose_json`
- [x] Created `scripts/install-translate.sh` (installs lightweight CPU-only `argostranslate==1.11.0 --no-deps` + `ctranslate2`, `minisbd`, `onnxruntime`, `sentencepiece`, `spacy`, `sacremoses` into `~/.local/share/tyni-gui/translate-venv`, downloads `en->ru` & `ru->en` into `~/.local/share/tyni-gui/translate-models`, and warms up MiniSBD ONNX)
- [x] Integrated into Live Subtitles (`subtitles_model.py`, `subtitles_window.py`): toggleable `off` / `both` / `translated_only` + target language `ru`/`en`/`uk`, async cue translation via `ThreadPoolExecutor`, bilingual TXT/SRT export
- [x] Integrated into Offline File Transcription (`transcription_queue.py`, `transcribe_window.py`): `translating` queue status, toggleable `off` / `both` / `translated_only`, graceful fallback keeping original text on error
- [x] Added translation controls and `Установить EN↔RU` button to `SettingsWindow` (`settings_window.py`) and wired shared `ArgosTranslationClient` in `app.py`
- [x] Updated `README.md` with offline auto-translation documentation and `[translation]` config
- [x] Verification passed:
  - `cargo test --workspace --offline` — **13/13 passed** (`tyni-core`: 10, `tynid`: 3, `tyni-cli`: 0) + release build OK (zero warnings)
  - `python3 -m unittest discover -s python/tests -v` — **32/32 passed**
  - `./scripts/install-translate.sh en:ru ru:en` — succeeded in 23s (zero PyTorch/CUDA), installed `['en->ru', 'ru->en']`, warmed up MiniSBD
  - Live `ArgosTranslationClient` smoke test — EN→RU warm **214.4 ms**, RU→EN warm **64.4 ms**
  - Live `tyni-gui --debug --self-check 2.5` — exit 0
  - `./scripts/install-local.sh` — refreshed local wrappers and symlinks

### Stage 3.2 — Speaker Diarization, Parallel Recording, Dictionary & Mic Noise Filter
- [x] Added `[diarization]` config schema and `[subtitles]` recording fields (`record_audio`, `record_dir`, `record_format`) in `crates/tyni-core/src/config.rs` and `python/tyni_gui/config.py`
- [x] Created `python/tyni_gui/diarization/` (`acoustic.py` pure-numpy timbre extraction, `cluster.py` `PcmRingBuffer` + `OnlineSpeakerClusterer`, `align.py` two-pointer word-to-speaker alignment & turn grouping, `worker.py` persistent `sherpa-onnx` worker for CAM++ / Pyannote 3.0 + TitaNet-Large, `client.py`) and `scripts/install-diarize.sh`
- [x] Created `python/tyni_gui/audio_recorder.py` (`SubtitlesAudioRecorder` streaming mono/mixed dual-channel PCM into GStreamer `ogg`/`mp3`/`flac`/`wav`)
- [x] Created `python/tyni_gui/dictionary.py` (`PersonalDictionary`, `~/.config/tyni-gui/dictionary.txt`, `# auto-learned` / `# auto-replace` sections, stats in `~/.local/share/tyni-gui/dictionary_stats.json`) and wired auto-learning & replacements across Popup, Instant Dictation, and Live Subtitles
- [x] Added GStreamer mic noise filter (`webrtcdsp` / `audiocheblimit` high-pass 80 Hz) in `python/tyni_gui/audio.py` (strictly for microphones, never system sink monitors)

### Stage 3.3 — Hybrid CPU ASR & LLM Post-Polishing
- [x] Added `[asr_refine]` and `[llm]` config schemas in `crates/tyni-core/src/config.rs` and `python/tyni_gui/config.py`
- [x] Created `python/tyni_gui/sherpa_asr.py`, `python/tyni_gui/sherpa_asr_worker.py`, and `scripts/install-asr-models.sh` (`Parakeet TDT 0.6B v3` RU+EN and `GigaAM v3 e2e` RU for Popup 2nd-pass and offline file transcription)
- [x] Created `python/tyni_gui/llm_polish.py` (stateless HTTP client for `vLLM` / OpenAI-compatible and `Ollama` APIs with `cleanup`/`business`/`custom` presets and connection test)
- [x] Integrated into `PopupDictationWindow` (`✨` button + `auto_polish_popup`), `TranscribeWindow` (engine dropdown), and `SettingsWindow`

### Stage 4 — Full Codebase Audit & Hardening (18 Fixes)
- [x] Rust core & daemon:
  - [x] Zero-copy multipart uploads in `crates/tynid/src/main.rs` (`axum::body::Bytes`)
  - [x] Extracted `crates/tyni-core/src/stream_lid.rs` and `switch_session_with_replay` from `engine.rs`
  - [x] Fixed `idle_unload_secs` via RAII `LastUsedGuard` (updates `last_used` on completion/error/cancel)
  - [x] Removed unused `Config::save_to` and moved `encode_wav_i16` into `#[cfg(test)] mod tests`
- [x] Shared Python worker & audio infrastructure:
  - [x] Extracted `python/tyni_gui/worker_client.py` (`JsonLinesWorkerClient`, fixes `PYTHONPATH` `parents[1]` bug in `SherpaAsrClient`)
  - [x] Extracted `python/tyni_gui/worker_audio.py` (shared WAV → GStreamer → `ffmpeg` decoder with no GTK/GI imports)
  - [x] Migrated `sherpa_asr.py`, `diarization/client.py`, `translation/client.py`, `sherpa_asr_worker.py`, and `diarization/worker.py`
- [x] Config, security, performance & dead code:
  - [x] Atomic writes (`temp` + `fsync` + `os.replace`) in `config.py` with automatic `0o600` mode when `server.api_key` or `llm.api_key` is set
  - [x] Debounced config saves for opacity slider and exclude-langs entry in `subtitles_window.py`
  - [x] Cached compiled regexes in `PersonalDictionary` (`_compiled_rules`)
  - [x] Removed unused `AppConfig.to_dict()` and `InsertionManager.active_backend`
- [x] Bug fixes & controller extraction:
  - [x] Fixed dictionary auto-learning after `end_run()` in `buffer_controller.py` and added `set_programmatic_text()` for manual LLM polish
  - [x] Fixed `✨` button staying disabled on cancel/close/restart in `popup_window.py`
  - [x] Fixed missing dictionary replacements on `final` and trailing `_last_partial` in `instant_dictation.py`
  - [x] Fixed `GlobalShortcuts` portal signal race by pre-subscribing via `get_unique_name()` before `CreateSession` / `BindShortcuts`
  - [x] Reduced `IBusBackend` activation timeout to 150 ms and added 60 s cooldown backoff (`reset_backoff()` on settings change)
  - [x] Fixed `verbose_json` format preservation & translation in `transcription_pipeline.py` and `translation/formats.py`
  - [x] Added non-blocking `SubtitlesAudioRecorder.stop_async()` and extracted `subtitles_controller.py` + `installers.py` (`TYNI_*` env forwarding)
  - [x] Implemented incremental `Gtk.TextBuffer` rendering via `Gtk.TextMark(left_gravity=True)` and O(1) `_cue_by_id` index in `subtitles_model.py`, plus `gi.require_version("Gdk", "4.0")`
- [x] Post-review hardening & remaining bug fixes:
  - [x] Disambiguated same-second `make_recording_path(..., reserved=...)` and returned reaper threads from `stop_async()` so `shutdown()` joins them
  - [x] Guarded `queue.mark_done(...)` against late cancellation in `transcription_pipeline.py`
  - [x] Held `_models_hold` before `_touch` in `spawn_stream_session` so `LastUsedGuard` drops before `Arc::strong_count` hits `1`
  - [x] Set `run_active = False` in `BufferState.set_programmatic_text()` and bumped `_refine_gen` on manual LLM polish
  - [x] Added `BufferState.current_run_text` for `auto_polish_popup` (prevents prefix duplication when resuming mid-buffer)
  - [x] Protected `OnlineSpeakerClusterer` with `threading.RLock()` for concurrent `sync_config()` / `assign()`
  - [x] Used `atomic_write_text` (`0o600`) in `PersonalDictionary.save()` and `_save_stats()`, and simplified `config.py`'s `atomic_write_text`
  - [x] Added `TranscriptionQueue.update_result_content()` and synced manual preview edits in `TranscribeWindow`
  - [x] Encapsulated `InsertionManager.reset_backoff()` and checked `cancel_event` inside `JsonLinesWorkerClient.request()` before spawning a process
- [x] Stage 4 verification passed:
  - `cargo test --workspace --offline && cargo check --workspace --offline` — **27/27 passed** (`tyni-core`: 22, `tynid`: 5, `tyni-cli`: 0, zero warnings)
  - `python3 -m unittest discover -s python/tests -v` — **86/86 OK** (added `python/tests/test_audit_fixes.py`, zero `PyGIWarning`)
  - `graphify update .` — rebuilt successfully

### Repository Layout
```text
tyni-gui/
├── Cargo.toml
├── LICENSE
├── pyproject.toml
├── README.md
├── docs/
│   ├── DESIGN.md
│   ├── PLAN.md
│   ├── README.ru.md
│   ├── RELEASE_v0.1.0.md
│   ├── SCENARIOS.md
│   ├── SCENARIOS.ru.md
│   ├── TROUBLESHOOTING.md
│   ├── TROUBLESHOOTING.ru.md
│   └── screenshots/
├── crates/
│   ├── tyni-core/src/{lib,config,models,format,engine,stream_lid,audio_decode}.rs
│   ├── tynid/src/main.rs
│   └── tyni-cli/src/main.rs
├── python/
│   ├── tyni_gui/
│   │   ├── __init__.py, __main__.py, app.py, audio.py, audio_recorder.py
│   │   ├── buffer_controller.py, config.py, dictionary.py, hotkeys.py
│   │   ├── installers.py, instant_dictation.py, llm_polish.py, popup_window.py
│   │   ├── settings_window.py, sherpa_asr.py, sherpa_asr_worker.py
│   │   ├── subtitles_controller.py, subtitles_model.py, subtitles_window.py
│   │   ├── transcribe_window.py, transcription_pipeline.py, transcription_queue.py
│   │   ├── tray.py, worker_audio.py, worker_client.py, ws_client.py
│   │   ├── diarization/{__init__,acoustic,align,client,cluster,worker}.py
│   │   ├── insertion/{__init__,base,clipboard,ibus_constants,ibus_engine,ibus_backend,manager}.py
│   │   └── translation/{__init__,client,formats,worker}.py
│   └── tests/{test_core,test_transcription,test_stage3,test_translation,test_diarization,test_dictionary,test_hybrid_llm,test_audit_fixes}.py
├── data/
│   ├── icons/io.github.tyni_gui.svg
│   ├── io.github.tyni_gui.desktop
│   └── io.github.tyni_gui.metainfo.xml
├── systemd/{tynid.service,tyni-gui.service}
└── scripts/{build-deb,install-local,install-translate,install-diarize,install-asr-models}.sh
```

---

## 2. Resolved Notes

1. **Resolved in Stage 3 (`GlobalShortcuts` portal AppID):** `PortalGlobalShortcuts` now opens a private session D-Bus connection (`Gio.dbus_address_get_for_bus_sync` + `Gio.DBusConnection.new_for_address_sync`) before calling `org.freedesktop.host.portal.Registry.Register("io.github.tyni_gui", {})`, successfully creating a `GlobalShortcuts` session even outside a `.desktop`/cgroup scope. `tyni trigger popup|instant|subtitles|transcribe|stop` continues to work as well.
2. **Resolved in Stage 2:** Unused `thiserror` removed from `Cargo.toml`; `GLibUnix.signal_add` adopted in `app.py` and `ibus_engine.py` (the remaining `GLib.unix_signal_add_full` warning on import originates inside system `gi/overrides/__init__.py`).

---

## 3. Stage 2 Plan (Completed) — Offline Audio/Video Transcription GUI + OpenAI API & Portal Polish

All items from Stage 2 are implemented and verified above.

---

## 4. Stage 3 Plan (Completed) — Live Subtitles Overlay + Settings & History UI + Polish

All items from Stage 3 are implemented and verified above.

---

## 5. Quick Commands After Restarting `agy`

```bash
# Enable and start background services (optional)
systemctl --user daemon-reload
systemctl --user enable --now tynid.service tyni-gui.service

# Check daemon & models
tyni status

# Trigger actions manually (or bind in GNOME Custom Shortcuts)
tyni trigger popup
tyni trigger instant
tyni trigger subtitles
tyni trigger transcribe
tyni trigger stop

# Run test suites
source "$HOME/.cargo/env" && cargo test --workspace --offline
python3 -m unittest discover -s python/tests -v
```

All planned stages (1–4) are complete. See [README.md](../README.md) for usage examples and [TROUBLESHOOTING.md](./TROUBLESHOOTING.md) for diagnostics.
