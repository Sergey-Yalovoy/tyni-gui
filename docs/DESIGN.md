# tyni-gui Design Specification

`tyni-gui` is a lightweight local speech-to-text suite for Ubuntu 26.04 (GNOME on Wayland) built on [`dkaraush/tinyasr`](https://github.com/dkaraush/tinyasr) (quantized INT4 Zipformer2 models, ~30–38 MiB download, ~46 MB RAM), with optional isolated CPU extensions for offline translation, speaker diarization, hybrid ASR refinement, and LLM text polishing.

## Scope & Roadmap

| Stage | Status | Capabilities |
| --- | --- | --- |
| **Stage 1** | Complete | Rust daemon (`tynid`) + CLI (`tyni`), warm model manager (`en-ru-uk`, `silero_vad`, `tinylid`, `tinypar`), OpenAI-compatible HTTP server, `/ws/stream`, `systemd --user` units, Python GTK4/Libadwaita tray app, `GlobalShortcuts` portal + D-Bus trigger, pluggable `IBus` preedit engine with `wl-copy` fallback, two-step Popup Dictation, Instant Dictation, dictation history (last 30 items). |
| **Stage 2** | Complete | Offline audio/video transcription UX (GTK4 drag-and-drop queue, SSE progress bar, cancel/retry, batch export to `txt`/`srt`/`vtt`/`json`), `prompt` biasing, `POST /v1/audio/transcriptions/stream`. |
| **Stage 3** | Complete | Live Subtitles floating window (PipeWire sink monitor / mic / both, device pickers, font/opacity settings, TXT/SRT export), Settings (`Adw.PreferencesWindow`) & History viewer, private D-Bus portal registration. |
| **Stage 3.1** | Complete | Offline subtitles & file auto-translation via isolated Argos Translate (`ctranslate2` INT8 + MiniSBD ONNX, no PyTorch/CUDA). |
| **Stage 3.2** | Complete | Speaker diarization (numpy `timbre` + `sherpa-onnx` CAM++ live, Pyannote 3.0 + TitaNet-Large offline), parallel GStreamer audio recording, personal hotword dictionary with auto-learning & auto-replacements, GStreamer mic noise filter (`webrtcdsp` / `highpass`). |
| **Stage 3.3** | Complete | Hybrid CPU ASR (`Parakeet TDT 0.6B v3` RU+EN, `GigaAM v3 e2e` RU) for Popup 2nd-pass and offline file transcription, plus stateless LLM post-polishing (`vLLM` / OpenAI-compatible and `Ollama`). |
| **Stage 4** | Complete | Audit & hardening (18 fixes): shared `JsonLinesWorkerClient` & `worker_audio.py`, `stream_lid.rs` extraction, `LastUsedGuard` idle unload fix, zero-copy `axum::body::Bytes` uploads, atomic `0600` config writes, regex caching, `BufferState` & `verbose_json` fixes, pre-subscribed portal requests, 60 s IBus backoff, non-blocking `stop_async()`, incremental subtitles buffer rendering, extracted `subtitles_controller`, `transcription_pipeline`, and `installers`, plus regression tests. |

## Architecture

```mermaid
flowchart LR
    subgraph Desktop["Ubuntu 26.04 GNOME (Wayland)"]
        PW["PipeWire (pw-record / gst)"]
        Portal["xdg-desktop-portal\nGlobalShortcuts"]
        SNI["ubuntu-appindicators\n(StatusNotifierWatcher)"]
        IBusD["ibus-daemon / ibus-portal"]
        WL["wl-copy / xclip"]
        LLM["vLLM / Ollama HTTP API"]
    end

    subgraph Rust["Rust Workspace"]
        Core["tyni-core\n(engine, stream_lid, models,\nconfig, format, audio_decode)"]
        Daemon["tynid\n(127.0.0.1:8765\nHTTP + SSE + WS)"]
        CLI["tyni CLI\n(status, models,\ntranscribe, trigger)"]
    end

    subgraph Python["Python 3.14 GTK4 / Libadwaita"]
        App["TyniApp\n(tray, popup, instant,\nsettings, history, hotkeys)"]
        Ctrl["Controllers & Pipelines\n(subtitles_controller, buffer_controller,\ntranscription_pipeline, installers,\ndictionary, audio_recorder)"]
        WC["JsonLinesWorkerClient\n(worker_client.py + worker_audio.py)"]
        IBusEng["tyni-ibus-engine\n(io.github.tyni_gui.IBusBridge)"]
    end

    subgraph Workers["Isolated Python Subprocesses"]
        TxW["translation.worker\n(Argos Translate INT8)"]
        DiarW["diarization.worker\n(CAM++ / Pyannote + TitaNet)"]
        AsrW["sherpa_asr_worker\n(Parakeet v3 / GigaAM v3)"]
    end

    Core --> Daemon
    Core --> CLI
    CLI -->|"HTTP /health, /v1/*"| Daemon
    CLI -->|"D-Bus Trigger"| App
    PW -->|"16 kHz mono f32"| App
    App --> Ctrl
    App <-->|"WS /ws/stream & SSE"| Daemon
    App -.->|"HTTP (llm_polish.py)"| LLM
    Ctrl --> WC
    WC -->|"JSON-lines"| TxW
    WC -->|"JSON-lines"| DiarW
    WC -->|"JSON-lines"| AsrW
    Portal -->|"Activated / Deactivated"| App
    App <-->|"StatusNotifierItem"| SNI
    App -->|"SetPreedit / CommitText"| IBusEng
    IBusEng <--> IBusD
    App -.->|"fallback"| WL
```

## API Contracts

### HTTP (`http://127.0.0.1:8765`)
Optional Bearer authentication (`Authorization: Bearer <api_key>`) applies to `/v1/*` and `/ws/*` when `server.api_key` is set in `~/.config/tyni-gui/config.toml`. `/health` is always open. Multipart file uploads keep `axum::body::Bytes` directly (zero extra `.to_vec()` copy up to the 256 MiB body limit).

- `GET /health`
  - Response: `{"status":"ok","loaded":true,"langs":["en","ru","uk"],"version":"0.1.0","loading":false,"error":null}`
- `GET /v1/models`
  - OpenAI-compatible model listing (`tinyasr-en-ru-uk`, `whisper-1` alias).
- `POST /v1/audio/transcriptions`
  - `multipart/form-data`: `file` (required, up to 256 MiB), optional `model`, `language` (`auto`, `ru`, `en`, `uk`), `prompt` (comma/semicolon/newline-separated terms forwarded to `tinyasr` context biasing), `exclude_langs` (CSV or JSON array), `response_format` (`json`, `text`, `srt`, `vtt`, `verbose_json`).
  - `json`: `{"text":"..."}`
  - `verbose_json`: `{"task":"transcribe","language":"...","duration":...,"text":"...","words":[{"word":"...","start":...,"end":...,"join":false}]}`
  - `text`: plain UTF-8 text (paragraph-formatted when `tinypar` is loaded)
  - `srt` / `vtt`: timestamped subtitle cues
- `POST /v1/audio/transcriptions/stream`
  - Same multipart fields, body limit, and Bearer auth as `/v1/audio/transcriptions`.
  - Responds with `text/event-stream; charset=utf-8` (10 s keep-alive comments `ping`) emitting JSON `data:` events: `decoding` -> `progress` (`position`, `duration`, `fraction`, `lang`) -> `result` (`lang`, `duration`, `format`, `content`, `text`) or `error` (`message`).

### WebSocket (`GET /ws/stream`)
- Client sends JSON text frame to start:
  `{"type":"start","lang":"ru","beam":4,"low_cpu":false,"exclude_langs":["uk"],"prompt":"Kubernetes, tinyasr"}` (`lang` may be `"auto"`, `"ru"`, `"en"`, `"uk"`).
- Client streams binary frames of little-endian `f32` mono 16 kHz PCM samples.
- Client sends JSON text frame `{"type":"finish"}` (or closes cleanly).
- Server emits JSON text frames:
  - `{"type":"ready","lang":"ru"}` (or `"auto"`)
  - `{"type":"lang","lang":"ru","prob":0.97}` (when `lang == "auto"`)
  - `{"type":"partial","open_text":"...","tail_text":"...","text":"..."}`
  - `{"type":"commit","text":"...","words":[{"text":"...","start":0.0,"end":0.4,"join":false}]}`
  - `{"type":"replace","text":"...","words":[...]}` (second-pass / `tinypar` full-context update at finish)
  - `{"type":"eou","at":3.1,"p":0.93}`
  - `{"type":"final","text":"..."}`
  - `{"type":"error","message":"..."}`
- **Streaming Auto-LID (`crates/tyni-core/src/stream_lid.rs`) & Idle Unload:**
  - Streams immediately using the best initial language guess (explicit config -> last detected -> system locale -> pack fallback).
  - Probes with Silero VAD + `tinylid` in the background; if language changes while probing, `switch_session_with_replay` replays the buffered speech onto a new session without losing onset audio.
  - Monitors a rolling 4 s window mid-stream (switches on high confidence or 2-check streak) and re-arms probing after 2.5 s of post-commit silence.
  - `AsrEngine` tracks model recency with an RAII `LastUsedGuard` so `idle_unload_secs` counts from the *end* of a transcription or stream session (including errors/cancellations), not its start.

### Session D-Bus Interfaces
- `io.github.tyni_gui.App` at `/io/github/tyni_gui/App`
  - `Trigger(action: s)` where `action` is `"popup" | "instant" | "subtitles" | "transcribe" | "stop"`.
  - `Ping() -> b`
- `io.github.tyni_gui.IBusBridge` at `/io/github/tyni_gui/IBusBridge`
  - `SetPreedit(text: s)`
  - `ClearPreedit()`
  - `CommitText(text: s)`
  - `IsEnabled() -> b`
  - `Ping() -> b`

### Subprocess Worker IPC (`python/tyni_gui/worker_client.py`)
All isolated Python runtimes (`translation`, `diarization`, `sherpa_asr`) share `JsonLinesWorkerClient` and `find_venv_python`:
- Spawns `[venv_python, "-u", "-m", worker_module]` in a new process group (`start_new_session=True`), always prepending `<repo>/python` to `PYTHONPATH` (`Path(__file__).resolve().parents[1]`) and merging worker-specific environment variables.
- Protocol: newline-delimited UTF-8 JSON objects over `stdin`/`stdout` (worker redirects accidental `stdout` prints to `stderr`):
  - Request: `{"id": 1, "cmd": "...", ...}` (graceful shutdown sends `{"id": 0, "cmd": "quit"}`).
  - Optional streaming progress: `{"id": 1, "type": "progress", "fraction": 0.5}`.
  - Response: `{"id": 1, "ok": true, ...}` or `{"id": 1, "ok": false, "error": "..."}`.
- Reads `stdout` via `select.select` (200 ms poll) for cooperative cancellation; on cancel or hang, kills the entire process group with `os.killpg` (`SIGTERM`, then `SIGKILL`).
- `worker_audio.py` is pure stdlib + `numpy` (no GTK/GI imports) so workers inside `diarize-venv` share `decode_audio_16k_f32` (WAV fast path -> `gst-launch-1.0` -> `ffmpeg` fallback).

## Pluggable Backends & Wayland Constraints

- **Insertion (`python/tyni_gui/insertion/`)**:
  - `InsertionBackend` base interface: `begin_session()`, `update_preedit(text)`, `commit_text(text)`, `end_session()`.
  - `IBusBackend` (default in `auto` mode): registers `tyni-asr` engine via `IBus.Bus.register_component`, temporarily switches active engine during dictation (150 ms activation timeout), restores previous layout on end. On activation timeout it applies a 60 s cooldown backoff (`reset_backoff()` runs when settings change) so repeated dictations never stall GTK.
  - `ClipboardBackend` (fallback): copies finalized text via `wl-copy` (or `xclip -selection clipboard` on X11) with desktop notification.
- **Hotkeys (`python/tyni_gui/hotkeys.py`)**:
  - `PortalGlobalShortcuts` opens a private session D-Bus connection, calls `org.freedesktop.host.portal.Registry.Register("io.github.tyni_gui", {})`, pre-subscribes to `/org/freedesktop/portal/desktop/request/{sender}/{handle_token}` **before** invoking `CreateSession` / `BindShortcuts` (avoiding the fast-response signal race), and unsubscribes on error or path mismatch.
  - `DbusTriggerService` enables `tyni trigger <action>` from GNOME Custom Shortcuts or scripts.
- **Audio & Recording (`audio.py`, `audio_recorder.py`, `audio_decode.rs`, `worker_audio.py`)**:
  - Live capture via `pw-record --rate 16000 --channels 1 --format f32 --raw -` (with `-P stream.capture.sink=true` for system audio). Optional GStreamer mic noise filter (`webrtcdsp` / `audiocheblimit` high-pass) applies strictly to microphones, never to sink monitors.
  - File decoding: fast in-process WAV path + `gst-launch-1.0 decodebin` + `ffmpeg` fallback (both in Rust and in Python workers).
  - Parallel live-subtitles recording (`SubtitlesAudioRecorder`): streams mono or clipped dual-channel f32 PCM into `gst-launch-1.0` (`ogg` Opus, `mp3`, `flac`, `wav`) with non-blocking `stop_async()` so closing/stopping never stalls the GTK main loop.
- **UI Controllers, Rendering & Dictionary**:
  - `SubtitlesSessionController` (`subtitles_controller.py`) owns capture streams, ring buffers, online speaker clustering, translation/diarization executors, and recording lifecycle separately from GTK widgets (`subtitles_window.py`).
  - `SubtitlesWindow` renders captions incrementally using a `Gtk.TextMark` with `left_gravity=True` for the active partial tail and an O(1) `_cue_by_id` index in `SubtitlesTranscript` (falling back to full render on mode/speaker/translation changes). Config writes on opacity slider and exclude-langs entry are debounced.
  - `run_transcription_job` (`transcription_pipeline.py`) encapsulates the pure-Python ASR -> diarization -> translation pipeline and always preserves the UI format code (`txt`/`srt`/`vtt`/`json`), while `translate_formatted_output` accepts both `json` and `verbose_json`.
  - `BufferState` (`buffer_controller.py`) keeps `run_dirty` tracking active after `end_run()` so edits made between stop and `Enter` feed dictionary auto-learning; `set_programmatic_text()` resets the baseline after manual LLM polishing.
  - `PersonalDictionary` (`dictionary.py`) caches compiled regex rules (`_compiled_rules`) and invalidates the cache on any rule update.
  - `installers.py` passes configured `config.toml` paths into `scripts/install-*.sh` via `TYNI_*` environment variables.
- **Known GNOME Wayland notes**:
  - `wlr-layer-shell` is not supported on GNOME Wayland; Live Subtitles uses a compact frameless GTK4 window with `Gtk.WindowHandle`.
  - `__main__.py` defaults `GSK_RENDERER=gl` before GTK initializes (preserving any user override) to avoid Vulkan/RADV dmabuf/syncobj leaks and popup surface hangs in GTK 4.22, and runs a daemon GLib mainloop stall watchdog (`--self-check` disables it).
  - If GNOME rejects dynamic `IBus.Bus.set_global_engine("tyni-asr")`, `InsertionManager` automatically falls back to `ClipboardBackend` without breaking dictation.

## Configuration & Storage Paths
- Config: `~/.config/tyni-gui/config.toml` (written atomically via temp file + `fsync` + `os.replace`; automatically `chmod 0600` when `server.api_key` or `llm.api_key` is set)
- Dictionary: `~/.config/tyni-gui/dictionary.txt` and `~/.local/share/tyni-gui/dictionary_stats.json`
- History: `~/.local/share/tyni-gui/history.json` (atomic write, configurable limit, default 30, toggleable/clearable)
- `tinyasr` models: `~/.local/share/tyni-gui/models/` (`en-ru-uk.tzf`, `silero_vad.onnx`, `tinylid.bin`, `tinypar.tpar`)
- Offline translation: `~/.local/share/tyni-gui/translate-venv/` and `~/.local/share/tyni-gui/translate-models/`
- Speaker diarization & hybrid ASR: `~/.local/share/tyni-gui/diarize-venv/`, `~/.local/share/tyni-gui/diarize-models/`, `~/.local/share/tyni-gui/asr-models/`
- Live recordings: `~/.local/share/tyni-gui/recordings/`
- Rotating UI log: `~/.local/share/tyni-gui/tyni-gui.log`
- Binaries/wrappers: `~/.local/bin/{tynid,tyni,tyni-gui,tyni-ibus-engine}`
- User services: `~/.config/systemd/user/{tynid.service,tyni-gui.service}`
- Desktop entry: `~/.local/share/applications/io.github.tyni_gui.desktop`
