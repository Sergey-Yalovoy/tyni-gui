# tyni-gui

> **English** | [Русский](docs/README.ru.md)

Local voice dictation, live subtitles, offline file transcription, and an OpenAI-compatible API for Ubuntu 26.04 (GNOME on Wayland), powered by [`dkaraush/tinyasr`](https://github.com/dkaraush/tinyasr) (quantized INT4 Zipformer2 models, ~36 MiB).

## Features

- **Popup Dictation** — two-step window with live streaming output, safe editing (`tinypar` replacements never overwrite manual edits), cursor-position resume (`Enter` to insert, `Shift+Enter` for newline, `Esc` to cancel), optional second-pass refinement (`Parakeet v3` / `GigaAM v3`), and LLM post-polishing (`✨`).
- **Instant Dictation** — direct text insertion into the active window via the built-in `IBus` engine (`tyni-asr` preedit) with automatic clipboard fallback (`wl-copy` / `xclip`).
- **Personal Dictionary & Mic Noise Filter** — `~/.config/tyni-gui/dictionary.txt` with hotword hints, auto-learning from Popup edits, `wrong => right` auto-replacements, and a GStreamer noise filter (`webrtcdsp` / `highpass`) applied exclusively to the microphone.
- **Live Subtitles** — compact frameless translucent overlay for GNOME Wayland: captures **System** audio (PipeWire sink monitor), **Microphone**, or **Both** simultaneously (labeled `[Я]` / `[Система]`), with PipeWire device pickers, font size, background opacity, incremental rendering without scroll jumps, **offline auto-translation** (`Off` / `Original + translation` / `Translation only`), parallel audio recording, and `.txt` / `.srt` copy/export.
- **Offline File Transcription** — drag-and-drop audio/video queue with real-time SSE progress, cancel/retry, contextual `prompt`, engine selector (`tinyasr` / `Parakeet v3` / `GigaAM v3`), speaker diarization, optional **offline auto-translation**, and export to `txt` / `srt` / `vtt` / `json` (per file or batch to a folder).
- **LLM Post-Polishing** — optional dictation cleanup via `vLLM` (OpenAI-compatible API) or local `Ollama` (`✨` button or automatic polish after recording stops).
- **Settings & History** — preferences window (`Adw.PreferencesWindow`) bound to `~/.config/tyni-gui/config.toml`, plus a full history viewer with search, copy, and delete.
- **OpenAI-Compatible HTTP + WebSocket Server (`tynid`)** — `127.0.0.1:8765`, optional Bearer authentication, `POST /v1/audio/transcriptions`, `POST /v1/audio/transcriptions/stream` (SSE), and `GET /ws/stream`.

## Screenshots

| Popup Dictation | Live Subtitles (Dual Channel + Translation) |
| --- | --- |
| ![Popup Dictation](docs/screenshots/popup-dictation.png) | ![Live Subtitles](docs/screenshots/live-subtitles.png) |

![Offline File Transcription](docs/screenshots/offline-transcribe.png)

<details>
<summary>Settings &amp; Dictation History</summary>

| Settings | Dictation History |
| --- | --- |
| ![Settings](docs/screenshots/settings.png) | ![Dictation History](docs/screenshots/history.png) |

</details>

See [docs/SCENARIOS.md](docs/SCENARIOS.md) for practical workflows and ready-to-copy `config.toml` recipes.

## Quick Start

```bash
# 1. Build the Rust binaries (tynid, tyni)
source "$HOME/.cargo/env"
cargo build --release

# 2. Install local wrappers, .desktop entry, and systemd user services
./scripts/install-local.sh

# 3. Download models (~44 MiB total: en-ru-uk, silero_vad, tinylid, tinypar)
tyni models download

# 4. Start background services
systemctl --user daemon-reload
systemctl --user enable --now tynid.service tyni-gui.service

# Check status
tyni status

# (Optional) Install offline subtitle auto-translation (Argos Translate, CTranslate2 INT8 + MiniSBD, no PyTorch/CUDA)
./scripts/install-translate.sh en:ru ru:en

# (Optional) Install neural speaker diarization (sherpa-onnx: CAM++ for live + Pyannote 3.0 & TitaNet-Large for files)
./scripts/install-diarize.sh

# (Optional) Install enhanced CPU ASR models (Parakeet TDT 0.6B v3 RU+EN and/or GigaAM v3 e2e RU)
./scripts/install-asr-models.sh all  # or: parakeet | gigaam
```

### Building a `.deb` Package (Ubuntu / Debian)

```bash
# Build dist/tyni-gui_0.1.0_amd64.deb (release binaries + GTK4 UI + systemd + icon + metainfo)
./scripts/build-deb.sh

# Install the built package
sudo apt install ./dist/tyni-gui_0.1.0_amd64.deb

# Then for the current user:
tyni models download
systemctl --user daemon-reload
systemctl --user enable --now tynid.service tyni-gui.service
```

## Speaker Diarization & Parallel Audio Recording

- **Live Subtitles (two modes + off):**
  - **Timbre / voice (`timbre`)** — works out of the box with no model downloads (pure `numpy`: MFCC, F0/pitch, spectral centroid/rolloff + cosine similarity).
  - **Neural (`neural`)** — `3D-Speaker CAM++` (~28 MB ONNX) in an isolated `~/.local/share/tyni-gui/diarize-venv` (automatically falls back to `timbre` if models are unavailable).
  - In **Both** mode, the microphone stays `[Я]` while `[Система]` is split into `[Спикер 1]`, `[Спикер 2]`, …
- **Parallel Audio Recording:** enabled in **Settings → Live Subtitles** or from the subtitles popover (`record_audio = true`). Audio is saved via GStreamer to your chosen directory and format (`ogg` Opus ~32 kbps by default, `mp3`, `flac`, `wav`). After stopping, a button lets you open the latest recording directly in File Transcription.
- **Offline File Diarization:** in **File Transcription**, choose **Speakers: Auto** or a fixed count (`2..8`). Uses `sherpa-onnx` (`Pyannote Segmentation 3.0` + `NVIDIA TitaNet-Large`) with word-timestamp alignment and full compatibility with auto-translation (`txt` / `srt` / `vtt` / `json`).

## Offline Subtitles Auto-Translation (Argos Translate)

Auto-translation runs completely locally inside an isolated environment at `~/.local/share/tyni-gui/translate-venv` (Python 3.12, `ctranslate2` INT8 + `minisbd` ONNX, zero PyTorch or CUDA) via the persistent JSON-lines worker `tyni_gui.translation.worker`.

- **Install language pairs:** `./scripts/install-translate.sh en:ru ru:en` (or click **Install EN↔RU** in **Settings → Dictation → Auto-Translation**). Pass additional pairs as arguments, e.g. `./scripts/install-translate.sh en:ru ru:en uk:en en:uk`.
- **Live Subtitles:** toggle display mode (`Off` / `Original + translation` / `Translation only`) and target language (`→ RU` / `→ EN` / `→ UK`) directly in the top bar. Translation runs asynchronously on finalized phrases (`commit`) and is preserved when exporting `.srt` / `.txt`.
- **Offline File Transcription:** toggle auto-translation in the window toolbar (`srt`/`vtt` preserve exact timestamps; `json` adds `translated_text` and `translated_lang`).

## Personal Hotword Dictionary & Microphone Noise Filter

- **Dictionary file:** `~/.config/tyni-gui/dictionary.txt` (edit directly or via **Settings → Dictation**, with import/export and copy controls).
- **Hints & auto-replacements:** one phrase per line (first 64 are passed as `hotwords` to `tinyasr`). For exact replacement rules, use `wrong => right`.
- **Auto-learning:** when you correct words in the Popup window (including edits made *after* stopping recording, before pressing `Enter`), new terms are added under `# auto-learned`. After `auto_replace_threshold` (default `2`) identical corrections, a rule is promoted to `# auto-replace` (counters are stored in `~/.local/share/tyni-gui/dictionary_stats.json`). Auto-replacements apply in Popup (`commit`/`replace`), Instant Dictation (`commit`, `final`, and trailing `partial`), and Live Subtitles.
- **Microphone noise filter (`mic_noise_filter`):** `webrtc_moderate` (default), `webrtc_low`, `highpass` (80 Hz cutoff), or `off`. Uses `gst-launch-1.0` and applies **only to the microphone** — system audio (`capture_sink=true`) is always captured directly via `pw-record`.

## Enhanced CPU ASR Models & LLM Post-Polishing

- **Hybrid `sherpa-onnx` models:** `Parakeet TDT 0.6B v3` (RU+EN+23 EU languages, ~640 MB) and `GigaAM v3 e2e CTC` (RU with punctuation, ~230 MB) run inside the isolated `~/.local/share/tyni-gui/diarize-venv`. Install with `./scripts/install-asr-models.sh all` (or `parakeet` / `gigaam`), or via buttons in **Settings → Server & Models**.
- **Usage:** second-pass refinement in Popup (`asr_refine.popup_second_pass`) after recording stops, and model selection (`tinyasr` / `Parakeet v3` / `GigaAM v3`) in **File Transcription**.
- **LLM post-polishing (`[llm]`):** supports `vLLM` (OpenAI-compatible API, `provider = "openai"`) and local `Ollama` (`provider = "ollama"`). Includes `cleanup` / `business` / `custom` presets, a connection test button, and the `✨` button in Popup (plus `auto_polish_popup = true`). Manual LLM polishing updates the buffer baseline without polluting dictionary auto-learning.

## Hotkeys

`tyni-gui` registers shortcuts via `org.freedesktop.portal.GlobalShortcuts` (using a private D-Bus connection and `org.freedesktop.host.portal.Registry.Register("io.github.tyni_gui", {})`).

For maximum reliability, you can also bind these commands in **GNOME → Settings → Keyboard → Custom Shortcuts**:

| Action | Command | Recommended Shortcut |
| --- | --- | --- |
| Popup dictation | `tyni trigger popup` | `Super+Alt+D` |
| Instant dictation | `tyni trigger instant` | `Super+Alt+Space` |
| Live subtitles | `tyni trigger subtitles` | `Super+Alt+S` |
| File transcription | `tyni trigger transcribe` | `Super+Alt+T` |
| Stop recording | `tyni trigger stop` | — |

## OpenAI API Examples

### `curl` — standard transcription (`POST /v1/audio/transcriptions`)

```bash
curl http://127.0.0.1:8765/v1/audio/transcriptions \
  -F "file=@meeting.mp3" \
  -F "language=auto" \
  -F "exclude_langs=uk" \
  -F "response_format=verbose_json" \
  -F "prompt=Kubernetes, Apache Kafka, Prometheus"
```

Supported `response_format` values: `json`, `text`, `srt`, `vtt`, `verbose_json`.

### `curl` — streaming SSE progress (`POST /v1/audio/transcriptions/stream`)

```bash
curl -N http://127.0.0.1:8765/v1/audio/transcriptions/stream \
  -F "file=@meeting.mp4" \
  -F "language=ru" \
  -F "response_format=srt"
```

SSE events: `decoding` → `progress` (`position`, `duration`, `fraction`, `lang`) → `result` (`content`, `text`, `format`, `duration`, `lang`) / `error`.

### Python `openai` SDK

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8765/v1",
    api_key="local",  # set to server.api_key from config.toml if configured
)

with open("recording.wav", "rb") as f:
    res = client.audio.transcriptions.create(
        model="whisper-1",
        file=f,
        language="ru",
        prompt="tyni-gui, tinyasr, Wayland",
    )
print(res.text)
```

## Configuration

Configuration file: `~/.config/tyni-gui/config.toml` (edit directly or via **Settings…** in the tray menu):

```toml
[server]
host = "127.0.0.1"
port = 8765
# api_key = "optional-bearer-token"

[models]
dir = "~/.local/share/tyni-gui/models"
default_pack = "en-ru-uk"
threads = 4
idle_unload_secs = 0
beam = 4
low_cpu = false

[dictation]
default_lang = "ru"
activation = "toggle"        # "toggle" | "push_to_talk"
vad_auto_stop_ms = 2200
insertion_backend = "auto"   # "auto" | "ibus" | "clipboard"
history_enabled = true
history_limit = 30
exclude_langs = ["uk"]       # exclude languages from auto-detection (tinylid)
auto_learn_dictionary = true # auto-learn terms into ~/.config/tyni-gui/dictionary.txt from Popup edits
auto_replace_threshold = 2   # repeated edits needed to auto-add a "wrong => right" rule
mic_noise_filter = "webrtc_moderate" # "webrtc_moderate" | "webrtc_low" | "highpass" | "off" (mic only)

[subtitles]
source = "system"            # "system" | "mic" | "both"
lang = "auto"
font_size = 18
opacity = 0.82
show_speaker_labels = true
window_width = 760
window_height = 220
export_style = "cues"        # "plain" | "formatted" | "cues"
export_include_speakers = true
export_include_timestamps = false
export_include_translation = true
record_audio = false
record_dir = "~/.local/share/tyni-gui/recordings"
record_format = "ogg"        # "ogg" | "mp3" | "flac" | "wav"

[translation]
display_mode = "off"         # "off" | "both" | "translated_only"
target_lang = "ru"
packages_dir = "~/.local/share/tyni-gui/translate-models"
venv_dir = "~/.local/share/tyni-gui/translate-venv"
compute_type = "int8"

[diarization]
live_mode = "off"            # "off" | "timbre" | "neural"
timbre_threshold = 0.78
neural_threshold = 0.55
max_speakers = 8
min_segment_secs = 0.80
offline_threshold = 0.50
models_dir = "~/.local/share/tyni-gui/diarize-models"
venv_dir = "~/.local/share/tyni-gui/diarize-venv"
threads = 4

[asr_refine]
popup_second_pass = "off"    # "off" | "parakeet_v3" | "gigaam_v3"
models_dir = "~/.local/share/tyni-gui/asr-models"
threads = 4

[llm]
provider = "off"             # "off" | "openai" (vLLM) | "ollama"
base_url = "http://127.0.0.1:11434"
# api_key = "optional-bearer-token"
model = ""
preset = "cleanup"           # "cleanup" | "business" | "custom"
custom_prompt = ""
auto_polish_popup = false
timeout_secs = 20
```

Changes to `[server]` and `[models]` take effect in `tynid` after `systemctl --user restart tynid.service`. `config.toml` is saved atomically (temp file + `fsync` + `os.replace`); when `server.api_key` or `llm.api_key` is set, file permissions are automatically restricted to `0600`. Model installer buttons in **Settings…** forward custom paths from `config.toml` to the scripts via `TYNI_DIARIZE_VENV`, `TYNI_DIARIZE_MODELS`, `TYNI_ASR_MODELS`, `TYNI_TRANSLATE_VENV`, and `TYNI_TRANSLATE_MODELS`.

## GNOME Wayland Notes

- **`wlr-layer-shell` is not supported on GNOME Wayland:** the live subtitles window uses compact frameless GTK4 chrome with `Gtk.WindowHandle` for dragging. To pin it above other windows, use the window menu (**Right-click** or **Alt+Space → Always on Top**).
- **IBus fallback:** if GNOME rejects dynamically switching the input source to `tyni-asr` (150 ms activation timeout), `InsertionManager` automatically falls back to `wl-copy` with a notification and enables a 60-second cooldown so subsequent dictations stay responsive (reset when settings change).
- **GTK4 renderer (`GSK_RENDERER`):** defaults to `gl` at startup (overridable via the `GSK_RENDERER` environment variable) to avoid dmabuf/syncobj leaks and popup freezes seen with Vulkan/RADV on GTK 4.22.

## Testing & Documentation

```bash
source "$HOME/.cargo/env" && cargo test --workspace --offline
python3 -m unittest discover -s python/tests -v
```

- Architecture: [docs/DESIGN.md](docs/DESIGN.md)
- User Scenarios & Config Recipes: [docs/SCENARIOS.md](docs/SCENARIOS.md) ([Русский](docs/SCENARIOS.ru.md))
- Implementation Plan & Progress: [docs/PLAN.md](docs/PLAN.md)
- Troubleshooting: [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) ([Русский](docs/TROUBLESHOOTING.ru.md))
- Russian README: [docs/README.ru.md](docs/README.ru.md)
