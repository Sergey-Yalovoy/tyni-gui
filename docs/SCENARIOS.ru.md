# Пользовательские сценарии и примеры настроек

> [English](./SCENARIOS.md) | **Русский**

Практические сценарии использования **tyni-gui** на Ubuntu 26.04 (GNOME on Wayland) с готовыми фрагментами `~/.config/tyni-gui/config.toml` и реальными скриншотами GTK4-окон.

Установка и базовые команды CLI — в [README.ru.md](./README.ru.md), диагностика — в [TROUBLESHOOTING.ru.md](./TROUBLESHOOTING.ru.md).

---

## 1. Быстрая диктовка в чат, браузер или IDE (Мгновенная диктовка)

**Когда нужен:** быстро надиктовать сообщение в Telegram/Slack, комментарий в Jira или промпт прямо в поле ввода без открытия лишних окон.

**Как работает:**
1. Ставите курсор в нужное поле и нажимаете `Super+Alt+Space` (`tyni trigger instant`).
2. Говорите — текст вводится прямо в активное окно через встроенный `IBus` engine (`tyni-asr`). После паузы `vad_auto_stop_ms` запись остановится сама (или по повторному нажатию хоткея).
3. Если приложение не принимает IBus-ввод, текст автоматически скопируется в буфер обмена (`wl-copy`) с уведомлением.

```toml
[dictation]
default_lang = "ru"
activation = "toggle"          # или "push_to_talk"
vad_auto_stop_ms = 2200
insertion_backend = "auto"     # сначала IBus, при отказе — wl-copy
exclude_langs = ["uk"]
mic_noise_filter = "webrtc_moderate"
```

---

## 2. Деловые письма, ТЗ и заметки с чистой пунктуацией (Popup + 2-й проход + LLM)

**Когда нужен:** длинный осмысленный текст, где важны знаки препинания, термины и аккуратный стиль — с возможностью проверить и поправить до вставки.

**Как работает:**
1. Нажимаете `Super+Alt+D` (`tyni trigger popup`).
2. Диктуете — быстрый `tinyasr` выводит текст в реальном времени; можно ставить паузу, править руками (автозамена `tinypar` не затирает ручные правки) и додиктовывать с позиции курсора.
3. После остановки автоматически запускается **2-й чистовой проход** (`gigaam_v3` для русского или `parakeet_v3` для RU+EN), а затем кнопка **`✨`** (или `auto_polish_popup = true`) убирает слова-паразиты и выравнивает стиль через локальную `Ollama` или `vLLM`.
4. Нажимаете `Enter` — готовый текст вставляется в активное окно (`Shift+Enter` — перенос строки, `Esc` — отмена).

![Окно Popup-диктовки с кнопкой LLM-очистки и чистовым проходом GigaAM v3](./screenshots/popup-dictation.png)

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
provider = "ollama"               # или "openai" для vLLM
base_url = "http://127.0.0.1:11434"
model = "qwen2.5:7b"
preset = "business"               # "cleanup" | "business" | "custom"
auto_polish_popup = true
timeout_secs = 20
```

---

## 3. Рабочий созвон: живые субтитры, спикеры, перевод и запись протокола

**Когда нужен:** митинг в Zoom / Google Meet / Teams (в том числе на английском), когда нужно следить за речью в реальном времени, различать участников и получить запись для итогового протокола.

**Как работает:**
1. Открываете **Живые субтитры** (`Super+Alt+S` / `tyni trigger subtitles`) и закрепляете окно поверх всех (**ПКМ по шапке → Поверх всех окон**).
2. Выбираете источник **Оба** (`both`): ваш микрофон подписывается `[Я]`, а собеседники из системного звука — `[Спикер 1]`, `[Спикер 2]`, … (нейросеть `CAM++` или лёгкий `timbre`).
3. Включаете перевод **Оригинал + перевод → RU** и **Запись аудио (`ogg`)**.
4. После созвона экспортируете `.srt` / `.txt` или нажимаете **«Открыть последнюю запись в транскрибации файлов»**, чтобы перепрогнать запись тяжёлой моделью с точной офлайн-диаризацией.

![Окно живых субтитров с двумя каналами, диаризацией спикеров и офлайн-переводом](./screenshots/live-subtitles.png)

```toml
[subtitles]
source = "both"                    # микрофон [Я] + системный звук [Спикер N]
lang = "auto"
font_size = 18
opacity = 0.84
show_speaker_labels = true
record_audio = true
record_format = "ogg"              # компактный Opus ~32 kbps
export_style = "cues"
export_include_speakers = true
export_include_timestamps = true
export_include_translation = true

[translation]
display_mode = "both"              # "off" | "both" | "translated_only"
target_lang = "ru"

[diarization]
live_mode = "neural"               # "timbre" (без моделей) | "neural" (CAM++)
max_speakers = 8
```

---

## 4. Просмотр англоязычных видео, докладов и курсов с переводом

**Когда нужен:** YouTube, вебинар или конференция без субтитров, где микрофон не нужен — только системный звук и компактный перевод внизу экрана.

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

## 5. Офлайн-расшифровка записанных интервью, лекций и встреч

**Когда нужен:** есть папка с `.mp3` / `.wav` / `.mp4` / `.ogg`, нужны точные субтитры или текстовый протокол с разделением по спикерам.

**Как работает:**
1. Открываете **Транскрибация файлов** (`Super+Alt+T` / `tyni trigger transcribe`).
2. Перетаскиваете файлы drag-and-drop в очередь.
3. Выбираете движок (`Parakeet v3` для мультиязычных записей, `GigaAM v3` для русского, `tinyasr` для максимальной скорости), **Спикеры: Авто** (или `2..8`), формат (`srt` / `vtt` / `txt` / `json`) и при необходимости автоперевод.
4. Задаёте `prompt` с именами/терминами, отслеживаете SSE-прогресс и сохраняете всё пакетно в папку.

![Окно офлайн-транскрибации файлов с очередью, прогрессом и предпросмотром двуязычного SRT](./screenshots/offline-transcribe.png)

```toml
[diarization]
offline_threshold = 0.50
max_speakers = 6
threads = 4

[asr_refine]
threads = 4
```

Также доступно из терминала:

```bash
tyni transcribe meeting.mp4 --lang ru --format srt --prompt "Kubernetes, Prometheus"
```

---

## 6. Технический сленг, имена и термины (Личный словарь + автообучение)

**Когда нужен:** модели регулярно коверкают названия сервисов, библиотек или фамилии коллег.

**Как работает:**
1. В `~/.config/tyni-gui/dictionary.txt` (или через **Настройки… → Диктовка**) добавляете термины и явные замены:
   ```text
   Kubernetes
   ClickHouse
   PipeWire
   кубернетис => Kubernetes
   клык хаус => ClickHouse
   тайни гуи => tyni-gui
   ```
2. Первые 64 строки подаются в `tinyasr` как `hotwords`.
3. Если вы `auto_replace_threshold` раз (по умолчанию `2`) вручную исправили одно и то же слово в Popup, правило `неверно => верно` автоматически попадёт в секцию `# auto-replace`.

![Окно настроек tyni-gui с параметрами диктовки и личного словаря](./screenshots/settings.png)

Все завершённые диктовки (Popup и Instant) сохраняются в истории с поиском (ограничена `dictation.history_limit`):

![Окно истории диктовок с поиском, копированием и удалением](./screenshots/history.png)

---

## 7. Ноутбук от батареи (минимум CPU и RAM)

**Когда нужен:** чтобы `tynid` не держал модель в памяти в простое и не раскручивал вентилятор.

```toml
[models]
threads = 2
beam = 2
low_cpu = true
idle_unload_secs = 300    # выгрузить модель через 5 минут простоя (подгрузится за ~200 мс)
```

---

## 8. Локальный Speech-to-Text бэкенд для скриптов и AI-агентов

**Когда нужен:** использовать `tynid` как drop-in замену OpenAI Whisper API (`http://127.0.0.1:8765/v1`) без облака и токенов.

```toml
[server]
host = "127.0.0.1"
port = 8765
api_key = "my-local-secret"   # config.toml автоматически сохранится с правами 0600
```

После изменения `[server]` или `[models]` перезапустите демон:

```bash
systemctl --user restart tynid.service
```

Дальше любой клиент `openai` SDK или `curl` работает с `POST /v1/audio/transcriptions` и `POST /v1/audio/transcriptions/stream`.
