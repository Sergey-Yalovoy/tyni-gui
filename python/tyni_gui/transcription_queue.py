from __future__ import annotations

import json
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

SUPPORTED_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".mp3",
        ".wav",
        ".ogg",
        ".opus",
        ".m4a",
        ".aac",
        ".flac",
        ".mp4",
        ".mkv",
        ".webm",
        ".mov",
        ".avi",
        ".wma",
    }
)

FORMAT_TO_API: dict[str, str] = {
    "txt": "text",
    "srt": "srt",
    "vtt": "vtt",
    "json": "verbose_json",
}

FORMAT_EXTENSIONS: dict[str, str] = {
    "txt": ".txt",
    "srt": ".srt",
    "vtt": ".vtt",
    "json": ".json",
}

ACTIVE_STATUSES: frozenset[str] = frozenset({"decoding", "running", "diarizing", "translating"})


class TranscriptionCancelledError(Exception):
    """Raised when an active SSE transcription stream is cancelled by the user."""


@dataclass
class TranscriptionItem:
    item_id: str
    path: Path
    status: str = "pending"  # pending | decoding | running | done | error | cancelled
    progress: float = 0.0
    detected_lang: str = ""
    duration: float = 0.0
    output_format: str = "txt"
    result_content: str = ""
    result_text: str = ""
    error: str = ""


class TranscriptionQueue:
    """Thread-safe queue model for offline audio/video transcription jobs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: list[TranscriptionItem] = []

    def add_files(self, paths: Iterable[Path | str]) -> list[TranscriptionItem]:
        added: list[TranscriptionItem] = []
        with self._lock:
            existing = {item.path for item in self._items}
            for raw in paths:
                try:
                    resolved = Path(raw).expanduser().resolve()
                except OSError:
                    continue
                if resolved.is_dir() or resolved in existing:
                    continue
                item = TranscriptionItem(
                    item_id=uuid.uuid4().hex[:12],
                    path=resolved,
                )
                self._items.append(item)
                existing.add(resolved)
                added.append(item)
        return added

    def items(self) -> list[TranscriptionItem]:
        with self._lock:
            return list(self._items)

    def get(self, item_id: str) -> TranscriptionItem | None:
        with self._lock:
            for item in self._items:
                if item.item_id == item_id:
                    return item
            return None

    def completed_items(self) -> list[TranscriptionItem]:
        with self._lock:
            return [item for item in self._items if item.status == "done"]

    def pending_items(self) -> list[TranscriptionItem]:
        with self._lock:
            return [item for item in self._items if item.status == "pending"]

    def next_pending(self) -> TranscriptionItem | None:
        with self._lock:
            for item in self._items:
                if item.status == "pending":
                    return item
            return None

    def mark_decoding(self, item_id: str) -> TranscriptionItem | None:
        with self._lock:
            item = self._find(item_id)
            if item is None:
                return None
            item.status = "decoding"
            item.progress = 0.0
            item.error = ""
            return item

    def mark_progress(
        self,
        item_id: str,
        fraction: float,
        lang: str = "",
        duration: float = 0.0,
    ) -> TranscriptionItem | None:
        with self._lock:
            item = self._find(item_id)
            if item is None:
                return None
            item.status = "running"
            item.progress = max(0.0, min(1.0, float(fraction)))
            if lang:
                item.detected_lang = lang
            if duration > 0.0:
                item.duration = float(duration)
            return item

    def mark_diarizing(self, item_id: str, fraction: float = 0.0) -> TranscriptionItem | None:
        with self._lock:
            item = self._find(item_id)
            if item is None:
                return None
            item.status = "diarizing"
            clamped = max(0.0, min(1.0, float(fraction)))
            item.progress = 0.75 + 0.21 * clamped
            return item

    def mark_translating(self, item_id: str) -> TranscriptionItem | None:
        with self._lock:
            item = self._find(item_id)
            if item is None:
                return None
            item.status = "translating"
            item.progress = 0.98
            return item

    def mark_done(
        self,
        item_id: str,
        content: str,
        text: str = "",
        lang: str = "",
        duration: float = 0.0,
        fmt: str = "txt",
    ) -> TranscriptionItem | None:
        with self._lock:
            item = self._find(item_id)
            if item is None:
                return None
            item.status = "done"
            item.progress = 1.0
            item.result_content = content
            item.result_text = text if text else content
            if lang:
                item.detected_lang = lang
            if duration > 0.0:
                item.duration = float(duration)
            item.output_format = fmt if fmt in FORMAT_EXTENSIONS else "txt"
            item.error = ""
            return item

    def update_result_content(self, item_id: str, content: str) -> bool:
        with self._lock:
            item = self._find(item_id)
            if item is None or item.status != "done":
                return False
            item.result_content = content
            return True

    def mark_error(self, item_id: str, message: str) -> TranscriptionItem | None:
        with self._lock:
            item = self._find(item_id)
            if item is None:
                return None
            item.status = "error"
            item.error = message
            return item

    def mark_cancelled(self, item_id: str) -> TranscriptionItem | None:
        with self._lock:
            item = self._find(item_id)
            if item is None:
                return None
            item.status = "cancelled"
            item.progress = 0.0
            item.error = ""
            return item

    def reset_to_pending(self, item_id: str) -> TranscriptionItem | None:
        with self._lock:
            item = self._find(item_id)
            if item is None:
                return None
            item.status = "pending"
            item.progress = 0.0
            item.error = ""
            return item

    def remove(self, item_id: str) -> bool:
        with self._lock:
            for idx, item in enumerate(self._items):
                if item.item_id == item_id:
                    del self._items[idx]
                    return True
            return False

    def clear_completed(self) -> int:
        with self._lock:
            before = len(self._items)
            self._items = [item for item in self._items if item.status != "done"]
            return before - len(self._items)

    def clear_all(self, include_running: bool = False) -> int:
        with self._lock:
            before = len(self._items)
            if include_running:
                self._items.clear()
            else:
                self._items = [item for item in self._items if item.status in ACTIVE_STATUSES]
            return before - len(self._items)

    def _find(self, item_id: str) -> TranscriptionItem | None:
        for item in self._items:
            if item.item_id == item_id:
                return item
        return None


def default_export_filename(source_path: Path, fmt: str) -> str:
    ext = FORMAT_EXTENSIONS.get(fmt, ".txt")
    return f"{source_path.stem}{ext}"


def resolve_batch_export_paths(
    items: Iterable[TranscriptionItem],
    target_dir: Path,
    fmt_override: str | None = None,
) -> list[tuple[TranscriptionItem, Path]]:
    used: set[str] = set()
    resolved: list[tuple[TranscriptionItem, Path]] = []
    for item in items:
        if item.status != "done":
            continue
        fmt = fmt_override if (fmt_override and fmt_override in FORMAT_EXTENSIONS) else item.output_format
        ext = FORMAT_EXTENSIONS.get(fmt, ".txt")
        stem = item.path.stem
        candidate = f"{stem}{ext}"
        counter = 2
        while candidate.lower() in used:
            candidate = f"{stem}_{counter}{ext}"
            counter += 1
        used.add(candidate.lower())
        resolved.append((item, target_dir / candidate))
    return resolved


def export_item(item: TranscriptionItem, dest_path: Path) -> Path:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_text(item.result_content, encoding="utf-8")
    return dest_path


def export_batch(
    items: Iterable[TranscriptionItem],
    target_dir: Path,
    fmt_override: str | None = None,
) -> list[Path]:
    written: list[Path] = []
    for item, dest in resolve_batch_export_paths(items, target_dir, fmt_override=fmt_override):
        written.append(export_item(item, dest))
    return written


def parse_sse_data_line(line: str) -> dict[str, Any] | None:
    stripped = line.strip()
    if not stripped or stripped.startswith(":"):
        return None
    if not stripped.startswith("data:"):
        return None
    payload = stripped[5:].strip()
    if not payload:
        return None
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def stream_transcribe_file(
    base_url: str,
    api_key: str | None,
    file_path: Path,
    lang: str,
    fmt: str,
    prompt: str | None,
    on_event: Callable[[dict[str, Any]], None],
    cancel_event: threading.Event,
    exclude_langs: list[str] | None = None,
) -> dict[str, Any]:
    import requests

    if cancel_event.is_set():
        raise TranscriptionCancelledError("cancelled before upload")

    url = f"{base_url.rstrip('/')}/v1/audio/transcriptions/stream"
    api_format = FORMAT_TO_API.get(fmt, "text")
    headers: dict[str, str] = {}
    if api_key and api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    data: dict[str, str] = {
        "language": lang,
        "response_format": api_format,
    }
    if prompt and prompt.strip():
        data["prompt"] = prompt.strip()
    if exclude_langs is not None:
        data["exclude_langs"] = ",".join(exclude_langs)

    final_result: dict[str, Any] | None = None
    with file_path.open("rb") as fp:
        files = {"file": (file_path.name, fp)}
        resp = requests.post(
            url,
            files=files,
            data=data,
            headers=headers,
            stream=True,
            timeout=(10, 600),
        )
        resp.encoding = "utf-8"
        try:
            if resp.status_code != 200:
                body = resp.text.strip()
                raise RuntimeError(f"HTTP {resp.status_code}: {body[:200]}")

            # Read raw bytes so UTF-8 0x85 (e.g. Cyrillic 'х' = D1 85) is never split as Latin-1 NEL (U+0085).
            for raw_line in resp.iter_lines(decode_unicode=False):
                if cancel_event.is_set():
                    resp.close()
                    raise TranscriptionCancelledError("cancelled during transcription")
                if not raw_line:
                    continue
                line = raw_line.decode("utf-8", errors="replace")
                ev = parse_sse_data_line(line)
                if ev is None:
                    continue
                etype = ev.get("type")
                if etype == "error":
                    raise RuntimeError(str(ev.get("message", "unknown transcription error")))
                on_event(ev)
                if etype == "result":
                    final_result = ev
        finally:
            resp.close()

    if final_result is None:
        raise RuntimeError("stream closed without result event")
    return final_result
