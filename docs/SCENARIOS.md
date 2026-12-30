# User Scenarios & Configuration Recipes

> **English** | [Русский](./SCENARIOS.ru.md)

Practical workflows for **tyni-gui** on Ubuntu 26.04 (GNOME on Wayland), complete with ready-to-copy snippets for `~/.config/tyni-gui/config.toml` and real GTK4 screenshots.

For installation and CLI basics see [README.md](../README.md); for diagnostics see [TROUBLESHOOTING.md](./TROUBLESHOOTING.md).

---

## 1. Fast Dictation into Chat, Browser, or IDE (Instant Dictation)

**When to use:** quickly dictating a message in Slack/Telegram, a Jira comment, or a prompt directly at the cursor without opening extra windows.

**How it works:**
1. Focus any input field and press `Super+Alt+Space` (`tyni trigger instant`).
2. Speak — text streams directly into the active window through the built-in `IBus` engine (`tyni-asr`). After `vad_auto_stop_ms` of silence, recording stops automatically (or press the hotkey again).
3. If an application rejects IBus preedit input, `tyni-gui` automatically falls back to copying via `wl-copy` with a desktop notification.

```toml
[dictation]
default_lang = "ru"
activation = "toggle"          # or "push_to_talk"
vad_auto_stop_ms = 2200
insertion_backend = "auto"     # IBus first, wl-copy fallback
exclude_langs = ["uk"]
mic_noise_filter = "webrtc_moderate"
```

---

## 2. Emails, Specs & Notes with Clean Punctuation (Popup + 2nd Pass + LLM)

**When to use:** longer text where punctuation, technical terminology, and tone matter — and you want to review or tweak the draft before inserting it.

**How it works:**
1. Press `Super+Alt+D` (`tyni trigger popup`).
2. Dictate — fast `tinyasr` streams live text. You can pause, edit manually (edits are never overwritten by `tinypar`), and continue dictating at the cursor position.
3. On stop, the optional **2nd refinement pass** (`gigaam_v3` for Russian or `parakeet_v3` for RU+EN) runs automatically, followed by **`✨`** LLM polishing (or `auto_polish_popup = true`) via local `Ollama` or `vLLM`.
4. Press `Enter` to insert into the active window (`Shift+Enter` for a newline, `Esc` to cancel).

![Popup Dictation window with LLM polish button and GigaAM v3 refinement](./screenshots/popup-dictation.png)

```toml
[dictation]
default_lang = "ru"
auto_learn_dictionary = true
auto_replace_threshold = 2
mic_noise_filter = "webrtc_moderate"

[asr_refine]
popup_second_pass = "gigaam_v3"   # "gigaam_v3" (RU) | "parakeet_v3" (RU+EN)
threads = 4

[llm]
provider = "ollama"               # or "openai" for vLLM
base_url = "http://127.0.0.1:11434"
model = "qwen2.5:7b"
preset = "business"               # "cleanup" | "business" | "custom"
auto_polish_popup = true
timeout_secs = 20
```

---

## 3. Work Meetings: Live Subtitles, Speaker Labels, Translation & Recording

**When to use:** Zoom / Google Meet / Teams calls (including bilingual meetings) where you want real-time captions, speaker separation, and a saved recording for follow-up notes.

**How it works:**
1. Open **Live Subtitles** (`Super+Alt+S` / `tyni trigger subtitles`) and pin it above other windows (**Right-click header → Always on Top**).
2. Choose **Both** (`both`): your microphone is labeled `[Я]`, while remote participants on system audio are diarized as `[Спикер 1]`, `[Спикер 2]`, … (via neural `CAM++` or lightweight numpy `timbre`).
3. Enable **Original + translation → RU** and parallel **Audio recording (`ogg`)**.
4. After the meeting, export `.srt` / `.txt` or click the **Open latest recording in File Transcription** button in the header to re-process the audio with heavier offline diarization.

![Live Subtitles overlay showing dual-channel capture, speaker diarization, and offline translation](./screenshots/live-subtitles.png)

```toml
[subtitles]
source = "both"                    # mic [Я] + system audio [Спикер N]
lang = "auto"
font_size = 18
opacity = 0.84
show_speaker_labels = true
record_audio = true
record_format = "ogg"              # compact Opus ~32 kbps
export_style = "cues"
export_include_speakers = true
export_include_timestamps = true
export_include_translation = true

[translation]
display_mode = "both"              # "off" | "both" | "translated_only"
target_lang = "ru"

[diarization]
live_mode = "neural"               # "timbre" (no downloads) | "neural" (CAM++)
max_speakers = 8
```

---

## 4. Watching Foreign Videos, Talks & Courses with Translation

**When to use:** YouTube, webinars, or recorded talks without captions — capture system audio only and display translated subtitles at the bottom of the screen.

```toml
[subtitles]
source = "system"
lang = "en"
font_size = 20
opacity = 0.78
show_speaker_labels = false
record_audio = false

[translation]
display_mode = "translated_only"
target_lang = "ru"

[diarization]
live_mode = "off"
```

---

## 5. Offline Transcription of Interviews, Lectures & Recordings

**When to use:** you have `.mp3` / `.wav` / `.mp4` / `.ogg` files and need accurate transcripts or subtitles with speaker labels.

**How it works:**
1. Open **File Transcription** (`Super+Alt+T` / `tyni trigger transcribe`).
2. Drag and drop files into the queue.
3. Choose an engine (`Parakeet v3` for multilingual audio, `GigaAM v3` for Russian, or `tinyasr` for speed), **Speakers: Auto** (or `2..8`), output format (`srt` / `vtt` / `txt` / `json`), and optional offline auto-translation.
4. Provide contextual terms in the `prompt` field, monitor SSE progress, and export individually or in batch.

![Offline File Transcription window with queue progress and bilingual SRT preview](./screenshots/offline-transcribe.png)

```toml
[diarization]
offline_threshold = 0.50
max_speakers = 6
threads = 4

[asr_refine]
threads = 4
```

You can also run offline transcription from the terminal:

```bash
tyni transcribe meeting.mp4 --lang ru --format srt --prompt "Kubernetes, Prometheus"
```

---

## 6. Technical Jargon, Names & Terms (Personal Dictionary + Auto-Learning)

**When to use:** speech models repeatedly misspell service names, libraries, or colleague names.

**How it works:**
1. Add terms and explicit replacement rules to `~/.config/tyni-gui/dictionary.txt` (or edit them directly in **Settings → Dictation**):
   ```text
   Kubernetes
   ClickHouse
   PipeWire
   кубернетис => Kubernetes
   клык хаус => ClickHouse
   тайни гуи => tyni-gui
   ```
2. The first 64 entries are passed to `tinyasr` as `hotwords`.
3. After correcting the same word in Popup `auto_replace_threshold` times (default `2`), `tyni-gui` automatically promotes a `wrong => right` rule under `# auto-replace`.

![Settings window showing dictation options and personal dictionary controls](./screenshots/settings.png)

Every completed Popup and Instant dictation is also stored in the searchable local history (capped by `dictation.history_limit`):

![Dictation History window with search, copy, and delete controls](./screenshots/history.png)

---

## 7. Laptop Battery Saver (Minimal CPU & RAM)

**When to use:** keeping `tynid` light on battery when you only dictate occasionally.

```toml
[models]
threads = 2
beam = 2
low_cpu = true
idle_unload_secs = 300    # unload model after 5 min idle (reloads in ~200 ms)
```

---

## 8. Local Speech-to-Text Backend for Scripts & AI Agents

**When to use:** pointing scripts, pipelines, or AI agents at a local OpenAI Whisper API replacement (`http://127.0.0.1:8765/v1`) with zero cloud traffic.

```toml
[server]
host = "127.0.0.1"
port = 8765
api_key = "my-local-secret"   # config.toml is automatically saved with 0600 permissions
```

After updating `[server]` or `[models]`, restart the daemon:

```bash
systemctl --user restart tynid.service
```

Any `openai` SDK client or `curl` command can then call `POST /v1/audio/transcriptions` and `POST /v1/audio/transcriptions/stream`.
