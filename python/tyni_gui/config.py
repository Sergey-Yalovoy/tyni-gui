from __future__ import annotations

import json
import os
import re
import tempfile
import time
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


def parse_lang_list(raw: str) -> list[str]:
    """Parse a comma/semicolon/whitespace-separated list of language codes."""
    out: list[str] = []
    for part in re.split(r"[,;\s]+", raw or ""):
        norm = part.strip().lower()
        if norm and norm not in out:
            out.append(norm)
    return out


def format_lang_list(langs: list[str]) -> str:
    return ", ".join(langs)


def format_display_path(path: Path | str) -> str:
    """Format a filesystem path replacing the user's home directory with `~`."""
    raw = str(path)
    if not raw:
        return raw
    try:
        p = Path(raw).expanduser()
        home = Path.home()
        if p == home:
            return "~"
        rel = p.relative_to(home)
        return f"~/{rel}"
    except ValueError:
        return raw


def config_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "tyni-gui" / "config.toml"


def data_dir() -> Path:
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "tyni-gui"


def history_path() -> Path:
    return data_dir() / "history.json"


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    api_key: str | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def ws_url(self) -> str:
        return f"ws://{self.host}:{self.port}/ws/stream"

    @property
    def health_url(self) -> str:
        return f"http://{self.host}:{self.port}/health"

    def normalized_api_key(self) -> str | None:
        if not self.api_key:
            return None
        val = self.api_key.strip()
        return val or None


@dataclass
class ModelsConfig:
    dir: str = str(data_dir() / "models")
    default_pack: str = "en-ru-uk"
    threads: int = 4
    idle_unload_secs: int = 0
    beam: int = 4
    low_cpu: bool = False


@dataclass
class DictationConfig:
    default_lang: str = "ru"
    activation: str = "toggle"  # "toggle" | "push_to_talk"
    vad_auto_stop_ms: int = 2200
    insertion_backend: str = "auto"  # "auto" | "ibus" | "clipboard"
    history_enabled: bool = True
    history_limit: int = 30
    exclude_langs: list[str] = field(default_factory=list)
    auto_learn_dictionary: bool = True
    auto_replace_threshold: int = 2
    mic_noise_filter: str = "webrtc_moderate"


@dataclass
class SubtitlesConfig:
    source: str = "system"  # "system" | "mic" | "both"
    lang: str = "auto"
    font_size: int = 18
    opacity: float = 0.82
    show_speaker_labels: bool = True
    window_width: int = 760
    window_height: int = 220
    export_style: str = "cues"  # "plain" | "formatted" | "cues"
    export_include_speakers: bool = True
    export_include_timestamps: bool = False
    export_include_translation: bool = True
    record_audio: bool = False
    record_dir: str = str(data_dir() / "recordings")
    record_format: str = "ogg"  # "ogg" | "mp3" | "flac" | "wav"


@dataclass
class DiarizationConfig:
    live_mode: str = "off"  # "off" | "timbre" | "neural"
    timbre_threshold: float = 0.78
    neural_threshold: float = 0.55
    max_speakers: int = 8
    min_segment_secs: float = 0.8
    offline_threshold: float = 0.5
    models_dir: str = str(data_dir() / "diarize-models")
    venv_dir: str = str(data_dir() / "diarize-venv")
    threads: int = 4


@dataclass
class TranslationConfig:
    display_mode: str = "off"  # "off" | "both" | "translated_only"
    target_lang: str = "ru"
    packages_dir: str = str(data_dir() / "translate-models")
    venv_dir: str = str(data_dir() / "translate-venv")
    compute_type: str = "int8"

    @property
    def is_enabled(self) -> bool:
        return self.display_mode != "off"


@dataclass
class AsrRefineConfig:
    popup_second_pass: str = "off"  # "off" | "parakeet_v3" | "gigaam_v3"
    models_dir: str = str(data_dir() / "asr-models")
    threads: int = 4


@dataclass
class LlmConfig:
    provider: str = "off"  # "off" | "openai" | "ollama"
    base_url: str = "http://127.0.0.1:11434"
    api_key: str | None = None
    model: str = ""
    preset: str = "cleanup"  # "cleanup" | "business" | "custom"
    custom_prompt: str = ""
    auto_polish_popup: bool = False
    timeout_secs: int = 20


@dataclass
class AppConfig:
    server: ServerConfig = field(default_factory=ServerConfig)
    models: ModelsConfig = field(default_factory=ModelsConfig)
    dictation: DictationConfig = field(default_factory=DictationConfig)
    subtitles: SubtitlesConfig = field(default_factory=SubtitlesConfig)
    translation: TranslationConfig = field(default_factory=TranslationConfig)
    diarization: DiarizationConfig = field(default_factory=DiarizationConfig)
    asr_refine: AsrRefineConfig = field(default_factory=AsrRefineConfig)
    llm: LlmConfig = field(default_factory=LlmConfig)

    @classmethod
    def load(cls, path: Path | None = None) -> AppConfig:
        p = path or config_path()
        if not p.exists():
            return cls()
        with p.open("rb") as f:
            raw = tomllib.load(f)
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AppConfig:
        cfg = cls()
        if isinstance(raw.get("server"), dict):
            s = raw["server"]
            cfg.server.host = str(s.get("host", cfg.server.host))
            cfg.server.port = int(s.get("port", cfg.server.port))
            api_key = s.get("api_key")
            cfg.server.api_key = str(api_key) if api_key is not None else None
        if isinstance(raw.get("models"), dict):
            m = raw["models"]
            cfg.models.dir = str(m.get("dir", cfg.models.dir))
            cfg.models.default_pack = str(m.get("default_pack", cfg.models.default_pack))
            cfg.models.threads = int(m.get("threads", cfg.models.threads))
            cfg.models.idle_unload_secs = int(m.get("idle_unload_secs", cfg.models.idle_unload_secs))
            cfg.models.beam = int(m.get("beam", cfg.models.beam))
            cfg.models.low_cpu = bool(m.get("low_cpu", cfg.models.low_cpu))
        if isinstance(raw.get("dictation"), dict):
            d = raw["dictation"]
            cfg.dictation.default_lang = str(d.get("default_lang", cfg.dictation.default_lang))
            cfg.dictation.activation = str(d.get("activation", cfg.dictation.activation))
            cfg.dictation.vad_auto_stop_ms = int(d.get("vad_auto_stop_ms", cfg.dictation.vad_auto_stop_ms))
            cfg.dictation.insertion_backend = str(d.get("insertion_backend", cfg.dictation.insertion_backend))
            cfg.dictation.history_enabled = bool(d.get("history_enabled", cfg.dictation.history_enabled))
            cfg.dictation.history_limit = int(d.get("history_limit", cfg.dictation.history_limit))
            raw_excl = d.get("exclude_langs")
            if isinstance(raw_excl, list):
                cfg.dictation.exclude_langs = parse_lang_list(" ".join(str(x) for x in raw_excl))
            cfg.dictation.auto_learn_dictionary = bool(
                d.get("auto_learn_dictionary", cfg.dictation.auto_learn_dictionary)
            )
            cfg.dictation.auto_replace_threshold = max(
                1, int(d.get("auto_replace_threshold", cfg.dictation.auto_replace_threshold))
            )
            cfg.dictation.mic_noise_filter = str(
                d.get("mic_noise_filter", cfg.dictation.mic_noise_filter)
            )
        if isinstance(raw.get("subtitles"), dict):
            sub = raw["subtitles"]
            cfg.subtitles.source = str(sub.get("source", cfg.subtitles.source))
            cfg.subtitles.lang = str(sub.get("lang", cfg.subtitles.lang))
            cfg.subtitles.font_size = int(sub.get("font_size", cfg.subtitles.font_size))
            cfg.subtitles.opacity = float(sub.get("opacity", cfg.subtitles.opacity))
            cfg.subtitles.show_speaker_labels = bool(
                sub.get("show_speaker_labels", cfg.subtitles.show_speaker_labels)
            )
            cfg.subtitles.window_width = int(sub.get("window_width", cfg.subtitles.window_width))
            cfg.subtitles.window_height = int(sub.get("window_height", cfg.subtitles.window_height))
            cfg.subtitles.export_style = str(sub.get("export_style", cfg.subtitles.export_style))
            cfg.subtitles.export_include_speakers = bool(
                sub.get("export_include_speakers", cfg.subtitles.export_include_speakers)
            )
            cfg.subtitles.export_include_timestamps = bool(
                sub.get("export_include_timestamps", cfg.subtitles.export_include_timestamps)
            )
            cfg.subtitles.export_include_translation = bool(
                sub.get("export_include_translation", cfg.subtitles.export_include_translation)
            )
            cfg.subtitles.record_audio = bool(sub.get("record_audio", cfg.subtitles.record_audio))
            cfg.subtitles.record_dir = str(sub.get("record_dir", cfg.subtitles.record_dir))
            cfg.subtitles.record_format = str(sub.get("record_format", cfg.subtitles.record_format))
        if isinstance(raw.get("translation"), dict):
            tr = raw["translation"]
            cfg.translation.display_mode = str(tr.get("display_mode", cfg.translation.display_mode))
            cfg.translation.target_lang = str(tr.get("target_lang", cfg.translation.target_lang))
            cfg.translation.packages_dir = str(tr.get("packages_dir", cfg.translation.packages_dir))
            cfg.translation.venv_dir = str(tr.get("venv_dir", cfg.translation.venv_dir))
            cfg.translation.compute_type = str(tr.get("compute_type", cfg.translation.compute_type))
        if isinstance(raw.get("diarization"), dict):
            dr = raw["diarization"]
            cfg.diarization.live_mode = str(dr.get("live_mode", cfg.diarization.live_mode))
            cfg.diarization.timbre_threshold = float(dr.get("timbre_threshold", cfg.diarization.timbre_threshold))
            cfg.diarization.neural_threshold = float(dr.get("neural_threshold", cfg.diarization.neural_threshold))
            cfg.diarization.max_speakers = int(dr.get("max_speakers", cfg.diarization.max_speakers))
            cfg.diarization.min_segment_secs = float(dr.get("min_segment_secs", cfg.diarization.min_segment_secs))
            cfg.diarization.offline_threshold = float(dr.get("offline_threshold", cfg.diarization.offline_threshold))
            cfg.diarization.models_dir = str(dr.get("models_dir", cfg.diarization.models_dir))
            cfg.diarization.venv_dir = str(dr.get("venv_dir", cfg.diarization.venv_dir))
            cfg.diarization.threads = int(dr.get("threads", cfg.diarization.threads))
        if isinstance(raw.get("asr_refine"), dict):
            ar = raw["asr_refine"]
            cfg.asr_refine.popup_second_pass = str(
                ar.get("popup_second_pass", cfg.asr_refine.popup_second_pass)
            )
            cfg.asr_refine.models_dir = str(ar.get("models_dir", cfg.asr_refine.models_dir))
            cfg.asr_refine.threads = max(1, int(ar.get("threads", cfg.asr_refine.threads)))
        if isinstance(raw.get("llm"), dict):
            lm = raw["llm"]
            cfg.llm.provider = str(lm.get("provider", cfg.llm.provider))
            cfg.llm.base_url = str(lm.get("base_url", cfg.llm.base_url))
            api_key = lm.get("api_key")
            cfg.llm.api_key = str(api_key) if api_key is not None else None
            cfg.llm.model = str(lm.get("model", cfg.llm.model))
            cfg.llm.preset = str(lm.get("preset", cfg.llm.preset))
            cfg.llm.custom_prompt = str(lm.get("custom_prompt", cfg.llm.custom_prompt))
            cfg.llm.auto_polish_popup = bool(lm.get("auto_polish_popup", cfg.llm.auto_polish_popup))
            cfg.llm.timeout_secs = max(3, int(lm.get("timeout_secs", cfg.llm.timeout_secs)))
        return cfg

    def save(self, path: Path | None = None) -> None:
        p = path or config_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = ["[server]"]
        lines.append(f'host = {_toml_str(self.server.host)}')
        lines.append(f"port = {int(self.server.port)}")
        if self.server.normalized_api_key() is not None:
            lines.append(f"api_key = {_toml_str(self.server.normalized_api_key())}")
        lines.append("")
        lines.append("[models]")
        lines.append(f"dir = {_toml_str(self.models.dir)}")
        lines.append(f"default_pack = {_toml_str(self.models.default_pack)}")
        lines.append(f"threads = {int(self.models.threads)}")
        lines.append(f"idle_unload_secs = {int(self.models.idle_unload_secs)}")
        lines.append(f"beam = {int(self.models.beam)}")
        lines.append(f"low_cpu = {'true' if self.models.low_cpu else 'false'}")
        lines.append("")
        lines.append("[dictation]")
        lines.append(f"default_lang = {_toml_str(self.dictation.default_lang)}")
        lines.append(f"activation = {_toml_str(self.dictation.activation)}")
        lines.append(f"vad_auto_stop_ms = {int(self.dictation.vad_auto_stop_ms)}")
        lines.append(f"insertion_backend = {_toml_str(self.dictation.insertion_backend)}")
        lines.append(f"history_enabled = {'true' if self.dictation.history_enabled else 'false'}")
        lines.append(f"history_limit = {int(self.dictation.history_limit)}")
        lines.append(f"exclude_langs = {json.dumps(self.dictation.exclude_langs)}")
        lines.append(
            f"auto_learn_dictionary = {'true' if self.dictation.auto_learn_dictionary else 'false'}"
        )
        lines.append(f"auto_replace_threshold = {max(1, int(self.dictation.auto_replace_threshold))}")
        lines.append(f"mic_noise_filter = {_toml_str(self.dictation.mic_noise_filter)}")
        lines.append("")
        lines.append("[subtitles]")
        lines.append(f"source = {_toml_str(self.subtitles.source)}")
        lines.append(f"lang = {_toml_str(self.subtitles.lang)}")
        lines.append(f"font_size = {int(self.subtitles.font_size)}")
        lines.append(f"opacity = {float(self.subtitles.opacity):.2f}")
        lines.append(
            f"show_speaker_labels = {'true' if self.subtitles.show_speaker_labels else 'false'}"
        )
        lines.append(f"window_width = {int(self.subtitles.window_width)}")
        lines.append(f"window_height = {int(self.subtitles.window_height)}")
        lines.append(f"export_style = {_toml_str(self.subtitles.export_style)}")
        lines.append(
            f"export_include_speakers = {'true' if self.subtitles.export_include_speakers else 'false'}"
        )
        lines.append(
            f"export_include_timestamps = {'true' if self.subtitles.export_include_timestamps else 'false'}"
        )
        lines.append(
            f"export_include_translation = {'true' if self.subtitles.export_include_translation else 'false'}"
        )
        lines.append(f"record_audio = {'true' if self.subtitles.record_audio else 'false'}")
        lines.append(f"record_dir = {_toml_str(self.subtitles.record_dir)}")
        lines.append(f"record_format = {_toml_str(self.subtitles.record_format)}")
        lines.append("")
        lines.append("[translation]")
        lines.append(f"display_mode = {_toml_str(self.translation.display_mode)}")
        lines.append(f"target_lang = {_toml_str(self.translation.target_lang)}")
        lines.append(f"packages_dir = {_toml_str(self.translation.packages_dir)}")
        lines.append(f"venv_dir = {_toml_str(self.translation.venv_dir)}")
        lines.append(f"compute_type = {_toml_str(self.translation.compute_type)}")
        lines.append("")
        lines.append("[diarization]")
        lines.append(f"live_mode = {_toml_str(self.diarization.live_mode)}")
        lines.append(f"timbre_threshold = {float(self.diarization.timbre_threshold):.2f}")
        lines.append(f"neural_threshold = {float(self.diarization.neural_threshold):.2f}")
        lines.append(f"max_speakers = {int(self.diarization.max_speakers)}")
        lines.append(f"min_segment_secs = {float(self.diarization.min_segment_secs):.2f}")
        lines.append(f"offline_threshold = {float(self.diarization.offline_threshold):.2f}")
        lines.append(f"models_dir = {_toml_str(self.diarization.models_dir)}")
        lines.append(f"venv_dir = {_toml_str(self.diarization.venv_dir)}")
        lines.append(f"threads = {int(self.diarization.threads)}")
        lines.append("")
        lines.append("[asr_refine]")
        lines.append(f"popup_second_pass = {_toml_str(self.asr_refine.popup_second_pass)}")
        lines.append(f"models_dir = {_toml_str(self.asr_refine.models_dir)}")
        lines.append(f"threads = {max(1, int(self.asr_refine.threads))}")
        lines.append("")
        lines.append("[llm]")
        lines.append(f"provider = {_toml_str(self.llm.provider)}")
        lines.append(f"base_url = {_toml_str(self.llm.base_url)}")
        if self.llm.api_key and self.llm.api_key.strip():
            lines.append(f"api_key = {_toml_str(self.llm.api_key.strip())}")
        lines.append(f"model = {_toml_str(self.llm.model)}")
        lines.append(f"preset = {_toml_str(self.llm.preset)}")
        lines.append(f"custom_prompt = {_toml_str(self.llm.custom_prompt)}")
        lines.append(f"auto_polish_popup = {'true' if self.llm.auto_polish_popup else 'false'}")
        lines.append(f"timeout_secs = {max(3, int(self.llm.timeout_secs))}")
        lines.append("")
        _atomic_write_text(p, "\n".join(lines))


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text (mode 0600) via temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            os.chmod(tmp_path, 0o600)
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


_atomic_write_text = atomic_write_text


def _toml_str(value: str | None) -> str:
    return json.dumps(value or "")


@dataclass
class HistoryEntry:
    text: str
    lang: str
    mode: str
    ts: float


class HistoryStore:
    def __init__(self, path: Path | None = None, enabled: bool = True, limit: int = 30) -> None:
        self.path = path or history_path()
        self.enabled = enabled
        self.limit = max(1, limit)
        self._items: list[HistoryEntry] = []
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            self._items = []
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                self._items = [
                    HistoryEntry(
                        text=str(item.get("text", "")),
                        lang=str(item.get("lang", "")),
                        mode=str(item.get("mode", "")),
                        ts=float(item.get("ts", 0.0)),
                    )
                    for item in raw
                    if isinstance(item, dict) and item.get("text")
                ][: self.limit]
        except Exception:
            self._items = []

    def _save(self) -> None:
        payload = [asdict(item) for item in self._items[: self.limit]]
        _atomic_write_text(self.path, json.dumps(payload, ensure_ascii=False, indent=2))

    def add(self, text: str, lang: str, mode: str) -> None:
        clean = text.strip()
        if not self.enabled or not clean:
            return
        self._items.insert(0, HistoryEntry(text=clean, lang=lang, mode=mode, ts=time.time()))
        self._items = self._items[: self.limit]
        self._save()

    def list(self) -> list[HistoryEntry]:
        return list(self._items)

    def search(self, query: str) -> list[HistoryEntry]:
        q = query.strip().lower()
        if not q:
            return list(self._items)
        return [
            item
            for item in self._items
            if q in item.text.lower() or q in item.lang.lower() or q in item.mode.lower()
        ]

    def remove_entry(self, ts: float, text: str) -> bool:
        for idx, item in enumerate(self._items):
            if item.ts == ts and item.text == text:
                del self._items[idx]
                if self._items:
                    self._save()
                elif self.path.exists():
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                return True
        return False

    def clear(self) -> None:
        self._items = []
        if self.path.exists():
            try:
                self.path.unlink()
            except OSError:
                pass
