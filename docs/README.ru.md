# tyni-gui

> [English](../README.md) | **Русский**

Локальный голосовой набор, живые субтитры, офлайн-транскрибация и OpenAI-совместимый API для Ubuntu 26.04 (GNOME on Wayland) на базе [`dkaraush/tinyasr`](https://github.com/dkaraush/tinyasr) (квантованные INT4 Zipformer2 модели, ~36 MiB).

## Возможности

- **Popup-диктовка** — двухшаговое окно с живым потоковым выводом, безопасным редактированием (автозамена `tinypar` не затирает ручные правки), продолжением с позиции курсора (`Enter` — вставить, `Shift+Enter` — перенос строки, `Esc` — отмена), опциональным чистовым 2-м проходом (`Parakeet v3` / `GigaAM v3`) и LLM-очисткой (`✨`).
- **Мгновенная диктовка** — прямой ввод в активное окно через встроенный `IBus` engine (`tyni-asr` preedit) с автоматическим fallback на буфер обмена (`wl-copy` / `xclip`).
- **Личный словарь и шумоподавление микрофона** — `~/.config/tyni-gui/dictionary.txt` с горячими подсказками (`hotwords`), автообучением из правок в Popup, автозаменами `неверно => верно` и GStreamer-фильтром шума (`webrtcdsp` / `highpass`) только для микрофона.
- **Живые субтитры** — компактное полупрозрачное окно без рамки для GNOME Wayland: захват **Системы** (PipeWire sink monitor), **Микрофона** или **Обоих** источников одновременно (с подписями `[Я]` / `[Система]`), выбор устройств PipeWire, размер шрифта, прозрачность фона, инкрементальный рендер без сброса прокрутки, **офлайн-автоперевод** (`Выкл` / `Оригинал + перевод` / `Только перевод`), параллельная запись аудио, копирование и сохранение `.txt` / `.srt`.
- **Офлайн-транскрибация файлов** — очередь аудио/видео с drag-and-drop, SSE-прогрессом в реальном времени, отменой/повтором, контекстным `prompt`, выбором модели (`tinyasr` / `Parakeet v3` / `GigaAM v3`), диаризацией спикеров, опциональным **офлайн-автопереводом** результата и экспортом в `txt` / `srt` / `vtt` / `json` (по одному файлу или пакетно в папку).
- **Пост-очистка текста через LLM** — опциональное редактирование диктовки через `vLLM` (OpenAI-совместимый API) или локальную `Ollama` (кнопка `✨` или авто-очистка после остановки).
- **Настройки и история** — окно параметров (`Adw.PreferencesWindow`), привязанное к `~/.config/tyni-gui/config.toml`, и полный просмотрщик истории с поиском, копированием и удалением записей.
- **OpenAI-совместимый HTTP + WebSocket сервер (`tynid`)** — `127.0.0.1:8765`, опциональная Bearer-аутентификация, `POST /v1/audio/transcriptions`, `POST /v1/audio/transcriptions/stream` (SSE) и `GET /ws/stream`.

## Скриншоты

| Popup-диктовка | Живые субтитры (оба канала + перевод) |
| --- | --- |
| ![Popup-диктовка](./screenshots/popup-dictation.png) | ![Живые субтитры](./screenshots/live-subtitles.png) |

![Офлайн-транскрибация файлов](./screenshots/offline-transcribe.png)

<details>
<summary>Настройки и история диктовок</summary>

| Настройки | История диктовок |
| --- | --- |
| ![Настройки](./screenshots/settings.png) | ![История диктовок](./screenshots/history.png) |

</details>

Подробные пользовательские сценарии и готовые фрагменты `config.toml` — в [SCENARIOS.ru.md](./SCENARIOS.ru.md).

## Быстрый старт

```bash
# 1. Сборка Rust-бинарников (tynid, tyni)
source "$HOME/.cargo/env"
cargo build --release

# 2. Установка обёрток, .desktop и systemd user-сервисов
./scripts/install-local.sh

# 3. Загрузка моделей (~44 MiB суммарно: en-ru-uk, silero_vad, tinylid, tinypar)
tyni models download

# 4. Запуск фоновых служб
systemctl --user daemon-reload
systemctl --user enable --now tynid.service tyni-gui.service

# Проверка статуса
tyni status

# (Опционально) Установка офлайн-автоперевода субтитров (Argos Translate, CTranslate2 INT8 + MiniSBD, без PyTorch/CUDA)
./scripts/install-translate.sh en:ru ru:en

# (Опционально) Установка нейросетевой диаризации спикеров (sherpa-onnx: CAM++ для live + Pyannote 3.0 и TitaNet-Large для файлов)
./scripts/install-diarize.sh

# (Опционально) Установка улучшенных CPU ASR-моделей (Parakeet TDT 0.6B v3 RU+EN и/или GigaAM v3 e2e RU)
./scripts/install-asr-models.sh all  # или: parakeet | gigaam
```

### Сборка `.deb`-пакета (Ubuntu / Debian)

```bash
# Собрать dist/tyni-gui_0.1.0_amd64.deb (release-бинарники + GTK4 UI + systemd + иконка + metainfo)
./scripts/build-deb.sh

# Установка собранного пакета
sudo apt install ./dist/tyni-gui_0.1.0_amd64.deb

# Затем для текущего пользователя:
tyni models download
systemctl --user daemon-reload
systemctl --user enable --now tynid.service tyni-gui.service
```

## Диаризация спикеров и параллельная запись субтитров

- **Живые субтитры (два режима + выкл):**
  - **Тембр / голос (`timbre`)** — работает сразу без загрузки моделей (чистый `numpy`: MFCC, F0/питч, спектральный центроид/rolloff + косинусное сходство).
  - **Нейросеть (`neural`)** — `3D-Speaker CAM++` (~28 МБ ONNX) в изолированном `~/.local/share/tyni-gui/diarize-venv` (при недоступности моделей автоматически откатывается на `timbre`).
  - В режиме **«Оба»** микрофон остаётся `[Я]`, а `[Система]` разбирается на `[Спикер 1]`, `[Спикер 2]`, …
- **Параллельная запись аудио:** включается в **Настройки… → Живые субтитры** или в поповере окна субтитров (`record_audio = true`). Поток сохраняется через GStreamer в выбранную папку и формат (`ogg` Opus ~32 kbps по умолчанию, `mp3`, `flac`, `wav`). После остановки появляется кнопка **«Открыть последнюю запись в транскрибации файлов»** для доразбора.
- **Тяжёлая офлайн-диаризация файлов:** в окне **Транскрибация файлов** выберите **«Спикеры: Авто»** или точное число (`2..8`). Используется `sherpa-onnx` (`Pyannote Segmentation 3.0` + `NVIDIA TitaNet-Large`) с выравниванием по таймкодам слов и совместимостью с автопереводом (`txt` / `srt` / `vtt` / `json`).

## Офлайн-автоперевод субтитров (Argos Translate)

Автоперевод работает полностью локально через изолированное окружение `~/.local/share/tyni-gui/translate-venv` (Python 3.12, `ctranslate2` INT8 + `minisbd` ONNX, без PyTorch и CUDA) и persistent JSON-lines воркер `tyni_gui.translation.worker`.

- **Установка пакетов:** `./scripts/install-translate.sh en:ru ru:en` (или кнопка **Установить EN↔RU** в **Настройки… → Диктовка → Автоперевод**). Для дополнительных языков можно передать пары аргументами, например `./scripts/install-translate.sh en:ru ru:en uk:en en:uk`.
- **Живые субтитры:** переключатель режима (`Выкл` / `Оригинал + перевод` / `Только перевод`) и целевого языка (`→ RU` / `→ EN` / `→ UK`) прямо в верхней панели; перевод выполняется асинхронно по готовым фразам (`commit`) и сохраняется при экспорте `.srt` / `.txt`.
- **Офлайн-транскрибация файлов:** переключатель автоперевода в верхней панели окна (для `srt`/`vtt` сохраняются точные таймкоды, для `json` добавляются поля `translated_text` и `translated_lang`).

## Личный словарь подсказок и фильтр шума микрофона

- **Файл словаря:** `~/.config/tyni-gui/dictionary.txt` (редактируется напрямую или в **Настройки… → Диктовка**, доступны импорт/экспорт и копирование).
- **Подсказки и автозамены:** одна фраза на строку (первые 64 активны как `hotwords` для `tinyasr`). Для точной автозамены используйте формат `неверно => верно`.
- **Автообучение:** при исправлении слов в окне Popup (включая правки *после* остановки записи, до нажатия `Enter`) новые термины добавляются в секцию `# auto-learned`. После `auto_replace_threshold` (по умолчанию `2`) одинаковых правок правило автоматически переносится в `# auto-replace` (счётчики хранятся в `~/.local/share/tyni-gui/dictionary_stats.json`). Автозамены применяются в Popup (на `commit`/`replace`), мгновенной диктовке (на `commit`, `final` и хвост `partial`) и живых субтитрах.
- **Шумоподавление микрофона (`mic_noise_filter`):** `webrtc_moderate` (по умолчанию), `webrtc_low`, `highpass` (срез 80 Гц) или `off`. Использует `gst-launch-1.0` и применяется **только к микрофону** — системный звук (`capture_sink=true`) захватывается напрямую через `pw-record`.

## Улучшенные CPU ASR-модели и пост-очистка LLM

- **Гибридные модели `sherpa-onnx`:** `Parakeet TDT 0.6B v3` (RU+EN+23 языка ЕС, ~640 МБ) и `GigaAM v3 e2e CTC` (RU с пунктуацией, ~230 МБ) работают в изолированном `~/.local/share/tyni-gui/diarize-venv`. Установка: `./scripts/install-asr-models.sh all` (или `parakeet` / `gigaam`) либо кнопками в **Настройки… → Сервер и модели**.
- **Применение:** чистовой 2-й проход в окне Popup (`asr_refine.popup_second_pass`) после остановки записи и выбор модели (`tinyasr` / `Parakeet v3` / `GigaAM v3`) в окне **Транскрибация файлов**.
- **Пост-очистка через LLM (`[llm]`):** поддержка `vLLM` (OpenAI-совместимый API, `provider = "openai"`) и локальной `Ollama` (`provider = "ollama"`). Доступны пресеты `cleanup` / `business` / `custom`, кнопка проверки соединения и кнопка `✨` в Popup (плюс опция `auto_polish_popup = true`). Ручная LLM-полировка обновляет базу буфера без засорения автообучения словаря.

## Горячие клавиши

`tyni-gui` регистрирует комбинации через портал `org.freedesktop.portal.GlobalShortcuts` (с приватным D-Bus соединением и `org.freedesktop.host.portal.Registry.Register("io.github.tyni_gui", {})`).

Для максимальной надёжности также можно привязать команды в **GNOME → Настройки → Клавиатура → Пользовательские комбинации клавиш**:

| Действие | Команда | Рекомендуемое сочетание |
| --- | --- | --- |
| Popup-диктовка | `tyni trigger popup` | `Super+Alt+D` |
| Мгновенная диктовка | `tyni trigger instant` | `Super+Alt+Space` |
| Живые субтитры | `tyni trigger subtitles` | `Super+Alt+S` |
| Транскрибация файлов | `tyni trigger transcribe` | `Super+Alt+T` |
| Остановить запись | `tyni trigger stop` | — |

## OpenAI API примеры

### `curl` — обычная транскрибация (`POST /v1/audio/transcriptions`)

```bash
curl http://127.0.0.1:8765/v1/audio/transcriptions \
  -F "file=@meeting.mp3" \
  -F "language=auto" \
  -F "exclude_langs=uk" \
  -F "response_format=verbose_json" \
  -F "prompt=Kubernetes, Apache Kafka, Prometheus"
```

Поддерживаемые значения `response_format`: `json`, `text`, `srt`, `vtt`, `verbose_json`.

### `curl` — потоковый прогресс SSE (`POST /v1/audio/transcriptions/stream`)

```bash
curl -N http://127.0.0.1:8765/v1/audio/transcriptions/stream \
  -F "file=@meeting.mp4" \
  -F "language=ru" \
  -F "response_format=srt"
```

События SSE: `decoding` → `progress` (`position`, `duration`, `fraction`, `lang`) → `result` (`content`, `text`, `format`, `duration`, `lang`) / `error`.

### Python `openai` SDK

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8765/v1",
    api_key="local",  # укажите server.api_key из config.toml, если задан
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

## Конфигурация

Файл настроек: `~/.config/tyni-gui/config.toml` (редактируется напрямую или через окно **Настройки…** в трее):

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
exclude_langs = ["uk"]       # исключить языки из автоопределения (tinylid)
auto_learn_dictionary = true # автопополнение ~/.config/tyni-gui/dictionary.txt из правок в Popup
auto_replace_threshold = 2   # число одинаковых правок для автодобавления правила "неверно => верно"
mic_noise_filter = "webrtc_moderate" # "webrtc_moderate" | "webrtc_low" | "highpass" | "off" (только микрофон)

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

Изменения параметров `[server]` и `[models]` применяются к `tynid` после `systemctl --user restart tynid.service`. Файл `config.toml` сохраняется атомарно (временный файл + `fsync` + `os.replace`); если задан `server.api_key` или `llm.api_key`, файлу автоматически выставляются права `0600`. Кнопки установки моделей в **Настройки…** передают пользовательские пути из `config.toml` в скрипты через переменные `TYNI_DIARIZE_VENV`, `TYNI_DIARIZE_MODELS`, `TYNI_ASR_MODELS`, `TYNI_TRANSLATE_VENV` и `TYNI_TRANSLATE_MODELS`.

## Заметки по GNOME Wayland

- **`wlr-layer-shell` не поддерживается в GNOME Wayland:** окно живых субтитров использует компактный безрамочный GTK4-хром с `Gtk.WindowHandle` для перетаскивания. Для закрепления поверх остальных окон используйте системное меню окна (**ПКМ** или **Alt+Space → Поверх всех окон**).
- **IBus fallback:** если GNOME отклоняет динамическое переключение раскладки на `tyni-asr` (ожидание активации до 150 мс), `InsertionManager` автоматически переключается на копирование через `wl-copy` с уведомлением и включает 60-секундный cooldown, чтобы не задерживать последующие диктовки (сбрасывается при смене настроек).
- **Рендерер GTK4 (`GSK_RENDERER`):** при запуске по умолчанию выбирается `gl` (можно переопределить переменной окружения `GSK_RENDERER`), чтобы избежать утечек dmabuf/syncobj и зависаний popup-окон на Vulkan/RADV в GTK 4.22.

## Тестирование

```bash
source "$HOME/.cargo/env" && cargo test --workspace --offline
python3 -m unittest discover -s python/tests -v
```

Подробная архитектура описана в [DESIGN.md](./DESIGN.md), пользовательские сценарии — в [SCENARIOS.ru.md](./SCENARIOS.ru.md) ([English](./SCENARIOS.md)), журнал прогресса — в [PLAN.md](./PLAN.md), диагностика типовых проблем — в [TROUBLESHOOTING.ru.md](./TROUBLESHOOTING.ru.md) (English: [README.md](../README.md), [TROUBLESHOOTING.md](./TROUBLESHOOTING.md)).
