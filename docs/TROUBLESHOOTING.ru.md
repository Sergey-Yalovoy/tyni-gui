# Диагностика и решение типовых проблем (Troubleshooting)

> [English](./TROUBLESHOOTING.md) | **Русский**

Краткий практический справочник для `tyni-gui` на Ubuntu 26.04 (GNOME on Wayland). Архитектура описана в [DESIGN.md](./DESIGN.md), базовая настройка — в [README.ru.md](./README.ru.md).

## 1. Быстрая диагностика и логи

```bash
# Статус демона tynid и установленных моделей tinyasr
tyni status

# Состояние user-сервисов systemd
systemctl --user status tynid.service tyni-gui.service

# Последние логи обоих сервисов
journalctl --user -u tynid.service -u tyni-gui.service -n 100 --no-pager

# Ротируемый лог GTK-приложения (512 КиБ × 3 файла)
tail -n 100 ~/.local/share/tyni-gui/tyni-gui.log

# Быстрый самотест UI без ожидания в трее
tyni-gui --debug --self-check 2.0
```

Если в `tyni-gui.log` появляется предупреждение `GLib main loop stalled for >3.0s`, посмотрите приложенный стек главного потока — watchdog автоматически пишет его при зависании UI.

## 2. GNOME Wayland: хоткеи, IBus, окно субтитров и рендеринг

- **Глобальные горячие клавиши не срабатывают.**
  `tyni-gui` регистрирует их через портал `org.freedesktop.portal.GlobalShortcuts` (с приватным D-Bus соединением и предподпиской на сигнал `Response` до вызова `CreateSession` / `BindShortcuts`). Если сессия GNOME не выдаёт хоткеи или они конфликтуют с системными, добавьте пользовательские сочетания в **GNOME → Настройки → Клавиатура → Пользовательские комбинации клавиш** с командами:
  `tyni trigger popup`, `tyni trigger instant`, `tyni trigger subtitles`, `tyni trigger transcribe`, `tyni trigger stop`.
  Проверить D-Bus интерфейс приложения вручную:
  ```bash
  gdbus call --session --dest io.github.tyni_gui.App \
    --object-path /io/github/tyni_gui/App \
    --method io.github.tyni_gui.App.Ping
  ```
- **Мгновенная диктовка копирует в буфер обмена вместо прямого ввода.**
  Если GNOME отклоняет переключение раскладки на `tyni-asr` (ожидание активации до 150 мс), `InsertionManager` автоматически переключается на `wl-copy` и включает **60-секундный cooldown**, чтобы не тормозить следующие диктовки. Сбросить cooldown можно пересохранением параметра в **Настройки…** (либо перезапуском `tyni-gui`). Убедитесь, что установлен `wl-copy` (пакет `wl-clipboard`).
- **Окно живых субтитров уходит под другие окна.**
  GNOME Wayland не поддерживает `wlr-layer-shell`. Нажмите **ПКМ** на заголовке окна или **Alt+Space → Поверх всех окон**.
- **Проблемы с отрисовкой popup-окон / утечки Vulkan.**
  По умолчанию `tyni-gui` задаёт `GSK_RENDERER=gl` до инициализации GTK4. Если нужно проверить другой рендерер, переопределите переменную при запуске: `GSK_RENDERER=cairo tyni-gui`.

## 3. Аудио, PipeWire и декодирование файлов

```bash
# Проверить список PipeWire sinks (системный звук) и sources (микрофоны)
wpctl status
pactl list short sinks
pactl list short sources

# Проверить наличие декодеров для офлайн-транскрибации и шумоподавления
which pw-record gst-launch-1.0 ffmpeg
gst-inspect-1.0 webrtcdsp >/dev/null && echo "webrtcdsp OK" || echo "webrtcdsp missing"
```

- **Шумоподавление микрофона не работает / искажает звук.**
  Фильтр `mic_noise_filter` (`webrtc_moderate`, `webrtc_low`, `highpass`, `off`) использует `gst-launch-1.0` и применяется **только к микрофону** (системный звук всегда захватывается напрямую через `pw-record`). Если плагин `webrtcdsp` отсутствует, переключитесь на `highpass` или `off` в **Настройки… → Диктовка**.
- **Ошибки декодирования аудио/видео файлов.**
  Оба конвейера (`tyni-core` и Python-воркеры через `worker_audio.py`) сначала пробуют быстрый WAV-путь (16 kHz mono 16-bit), затем `gst-launch-1.0 decodebin` и затем `ffmpeg`. Убедитесь, что установлен хотя бы один из них (`ffmpeg` или нужные GStreamer-плагины `gstreamer1.0-plugins-good/bad/ugly/libav`).
- **Запись аудио в живых субтитрах не создаёт файл.**
  Проверьте права на запись в `subtitles.record_dir` (по умолчанию `~/.local/share/tyni-gui/recordings/`) и наличие кодеков GStreamer (`opusenc`/`oggmux` для `ogg`, `lamemp3enc` для `mp3`, `flacenc` для `flac`, `wavenc` для `wav`). Остановка записи выполняется асинхронно (`stop_async()`), статус «Сохранение записи…» сменяется на путь к файлу после финализации заголовка.

## 4. Офлайн-перевод, диаризация и улучшенные ASR-модели

Стандартные каталоги (переопределяются в `~/.config/tyni-gui/config.toml` и автоматически пробрасываются кнопками установки из **Настройки…** через переменные окружения):

| Компонент | Переменные окружения | Путь по умолчанию | Скрипт установки |
| --- | --- | --- | --- |
| Автоперевод (Argos) | `TYNI_TRANSLATE_VENV`, `TYNI_TRANSLATE_MODELS` | `~/.local/share/tyni-gui/{translate-venv,translate-models}` | `./scripts/install-translate.sh en:ru ru:en` |
| Диаризация (`sherpa-onnx`) | `TYNI_DIARIZE_VENV`, `TYNI_DIARIZE_MODELS` | `~/.local/share/tyni-gui/{diarize-venv,diarize-models}` | `./scripts/install-diarize.sh` |
| Гибридный ASR (Parakeet / GigaAM) | `TYNI_DIARIZE_VENV`, `TYNI_ASR_MODELS` | `~/.local/share/tyni-gui/{diarize-venv,asr-models}` | `./scripts/install-asr-models.sh all` |

Если воркер падает или зависает при запуске вручную:
- Проверьте, что при запуске из своего окружения `PYTHONPATH` указывает на `<repo>/python` (встроенный `JsonLinesWorkerClient` добавляет `<repo>/python` автоматически).
- При отсутствии нейромоделей диаризации (`CAM++`) живые субтитры автоматически откатываются на режим тембра (`timbre`).
- При использовании `server.api_key` или `llm.api_key` файл `~/.config/tyni-gui/config.toml` создаётся с правами `0600` (только владелец).

## 5. Обновление после изменения кода

```bash
source "$HOME/.cargo/env"
cargo build --release --offline
./scripts/install-local.sh
systemctl --user daemon-reload
systemctl --user restart tynid.service tyni-gui.service

# Проверка тестами
cargo test --workspace --offline
python3 -m unittest discover -s python/tests -v
```

Изменения `[server]` и `[models]` в `config.toml` применяются к `tynid` только после перезапуска `tynid.service`.
