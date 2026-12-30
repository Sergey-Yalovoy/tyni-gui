# Troubleshooting

> **English** | [Русский](./TROUBLESHOOTING.ru.md)

A practical troubleshooting reference for `tyni-gui` on Ubuntu 26.04 (GNOME on Wayland). For architecture see [DESIGN.md](./DESIGN.md); for basic setup see [README.md](../README.md).

## 1. Quick Diagnostics & Logs

```bash
# Status of the tynid daemon and installed tinyasr models
tyni status

# Status of systemd user services
systemctl --user status tynid.service tyni-gui.service

# Recent logs for both services
journalctl --user -u tynid.service -u tyni-gui.service -n 100 --no-pager

# Rotating GTK application log (512 KiB × 3 files)
tail -n 100 ~/.local/share/tyni-gui/tyni-gui.log

# Quick UI self-check without waiting in the tray
tyni-gui --debug --self-check 2.0
```

If `tyni-gui.log` contains `GLib main loop stalled for >3.0s`, inspect the attached main-thread stack trace — the watchdog logs it automatically whenever the UI freezes.

## 2. GNOME Wayland: Hotkeys, IBus, Subtitles Window & Rendering

- **Global shortcuts do not fire.**
  `tyni-gui` registers them through `org.freedesktop.portal.GlobalShortcuts` (using a private D-Bus connection and pre-subscribing to the `Response` signal before calling `CreateSession` / `BindShortcuts`). If your GNOME session does not grant the shortcuts or they conflict with system bindings, add custom shortcuts in **GNOME → Settings → Keyboard → Custom Shortcuts** running:
  `tyni trigger popup`, `tyni trigger instant`, `tyni trigger subtitles`, `tyni trigger transcribe`, `tyni trigger stop`.
  To test the application's D-Bus interface manually:
  ```bash
  gdbus call --session --dest io.github.tyni_gui.App \
    --object-path /io/github/tyni_gui/App \
    --method io.github.tyni_gui.App.Ping
  ```
- **Instant dictation copies to the clipboard instead of typing directly.**
  If GNOME rejects switching the input source to `tyni-asr` (150 ms activation timeout), `InsertionManager` automatically falls back to `wl-copy` and starts a **60-second cooldown** to avoid slowing down subsequent dictations. Save a setting in **Settings…** (or restart `tyni-gui`) to reset the cooldown. Make sure `wl-copy` (`wl-clipboard` package) is installed.
- **Live subtitles window falls behind other windows.**
  GNOME Wayland does not support `wlr-layer-shell`. **Right-click** the window header or press **Alt+Space → Always on Top**.
- **Popup rendering issues / Vulkan leaks.**
  By default `tyni-gui` sets `GSK_RENDERER=gl` before initializing GTK4. To test another renderer, override the environment variable at launch: `GSK_RENDERER=cairo tyni-gui`.

## 3. Audio, PipeWire & File Decoding

```bash
# List PipeWire sinks (system audio) and sources (microphones)
wpctl status
pactl list short sinks
pactl list short sources

# Check decoders available for offline transcription and noise filtering
which pw-record gst-launch-1.0 ffmpeg
gst-inspect-1.0 webrtcdsp >/dev/null && echo "webrtcdsp OK" || echo "webrtcdsp missing"
```

- **Microphone noise filter does not work or distorts audio.**
  `mic_noise_filter` (`webrtc_moderate`, `webrtc_low`, `highpass`, `off`) uses `gst-launch-1.0` and applies **only to the microphone** (system audio is always captured directly via `pw-record`). If the `webrtcdsp` plugin is missing, switch to `highpass` or `off` in **Settings… → Dictation**.
- **Audio/video file decoding errors.**
  Both pipelines (`tyni-core` and Python workers via `worker_audio.py`) try the fast WAV path (16 kHz mono 16-bit) first, then `gst-launch-1.0 decodebin`, and finally `ffmpeg`. Ensure at least one of them is installed (`ffmpeg` or the required GStreamer packages: `gstreamer1.0-plugins-good/bad/ugly/libav`).
- **Live subtitles audio recording does not create a file.**
  Check write permissions on `subtitles.record_dir` (default `~/.local/share/tyni-gui/recordings/`) and the availability of GStreamer encoders (`opusenc`/`oggmux` for `ogg`, `lamemp3enc` for `mp3`, `flacenc` for `flac`, `wavenc` for `wav`). Stopping runs asynchronously (`stop_async()`), and the status message updates to the saved path once the file header is finalized.

## 4. Offline Translation, Diarization & Enhanced ASR Models

Default paths (overridable in `~/.config/tyni-gui/config.toml` and automatically forwarded by the install buttons in **Settings…** via environment variables):

| Component | Environment Variables | Default Path | Install Script |
| --- | --- | --- | --- |
| Auto-translation (Argos) | `TYNI_TRANSLATE_VENV`, `TYNI_TRANSLATE_MODELS` | `~/.local/share/tyni-gui/{translate-venv,translate-models}` | `./scripts/install-translate.sh en:ru ru:en` |
| Diarization (`sherpa-onnx`) | `TYNI_DIARIZE_VENV`, `TYNI_DIARIZE_MODELS` | `~/.local/share/tyni-gui/{diarize-venv,diarize-models}` | `./scripts/install-diarize.sh` |
| Hybrid ASR (Parakeet / GigaAM) | `TYNI_DIARIZE_VENV`, `TYNI_ASR_MODELS` | `~/.local/share/tyni-gui/{diarize-venv,asr-models}` | `./scripts/install-asr-models.sh all` |

If a worker crashes or hangs when launched manually:
- Ensure `PYTHONPATH` includes `<repo>/python` when invoking it from your shell (`JsonLinesWorkerClient` adds `<repo>/python` automatically).
- If neural diarization models (`CAM++`) are absent, live subtitles automatically fall back to `timbre` mode.
- When `server.api_key` or `llm.api_key` is set, `~/.config/tyni-gui/config.toml` is written with `0600` (owner-only) permissions.

## 5. Updating After Code Changes

```bash
source "$HOME/.cargo/env"
cargo build --release --offline
./scripts/install-local.sh
systemctl --user daemon-reload
systemctl --user restart tynid.service tyni-gui.service

# Run tests
cargo test --workspace --offline
python3 -m unittest discover -s python/tests -v
```

Changes to `[server]` and `[models]` in `config.toml` take effect in `tynid` only after restarting `tynid.service`.
