"""Pure-Python offline transcription pipeline (ASR -> diarization -> translation)."""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Callable

from .config import AppConfig
from .diarization import (
    DiarizationCancelledError,
    DiarizationClient,
    assign_words_to_speakers,
    group_speaker_turns,
    render_diarized_output,
)
from .sherpa_asr import SherpaAsrCancelledError, SherpaAsrClient, format_words_output
from .transcription_queue import (
    TranscriptionCancelledError,
    TranscriptionItem,
    TranscriptionQueue,
    stream_transcribe_file,
)
from .translation import ArgosTranslationClient, translate_formatted_output

log = logging.getLogger(__name__)


def run_transcription_job(
    item: TranscriptionItem,
    cfg: AppConfig,
    queue: TranscriptionQueue,
    *,
    lang: str,
    engine: str,
    fmt: str,
    prompt: str | None,
    diarize_speakers: int,
    trans_mode: str,
    trans_target: str,
    cancel_event: threading.Event,
    sherpa_asr: SherpaAsrClient | None = None,
    diarizer: DiarizationClient | None = None,
    translator: ArgosTranslationClient | None = None,
    on_update: Callable[[str], None] | None = None,
    on_toast: Callable[[str], None] | None = None,
) -> None:
    """Execute one queued offline transcription job and update `queue` state."""
    diarize_threshold = float(cfg.diarization.offline_threshold)
    base_url = cfg.server.base_url
    api_key = cfg.server.normalized_api_key()

    def _notify_update() -> None:
        if on_update is not None:
            on_update(item.item_id)

    def _notify_toast(msg: str) -> None:
        if on_toast is not None:
            on_toast(msg)

    queue.mark_decoding(item.item_id)
    _notify_update()

    def _on_event(ev: dict[str, Any]) -> None:
        if ev.get("type") == "progress":
            frac = float(ev.get("fraction", 0.0))
            if diarize_speakers >= 0:
                frac *= 0.75
            queue.mark_progress(
                item.item_id,
                fraction=frac,
                lang=str(ev.get("lang", "")),
                duration=float(ev.get("duration", 0.0)),
            )
            _notify_update()

    try:
        if engine in ("parakeet_v3", "gigaam_v3"):
            if sherpa_asr is None:
                raise RuntimeError("Модуль sherpa-onnx ASR не инициализирован")

            def _on_sherpa_prog(frac: float) -> None:
                f = float(frac) * (0.75 if diarize_speakers >= 0 else 1.0)
                queue.mark_progress(
                    item.item_id,
                    fraction=f,
                    lang="ru" if engine == "gigaam_v3" else "",
                )
                _notify_update()

            sres = sherpa_asr.transcribe_file(
                engine,
                item.path,
                on_progress=_on_sherpa_prog,
                cancel_event=cancel_event,
            )
            text = str(sres.get("text", ""))
            res_lang = str(sres.get("lang", "ru" if engine == "gigaam_v3" else "auto"))
            duration = float(sres.get("duration", 0.0))
            words = sres.get("words") if isinstance(sres.get("words"), list) else []
            content = format_words_output(
                "json" if diarize_speakers >= 0 else fmt,
                text,
                words,
                duration,
                res_lang,
            )
            res: dict[str, Any] = {
                "duration": duration,
                "lang": res_lang,
                "text": text,
                "content": content,
            }
        else:
            api_fmt = "json" if diarize_speakers >= 0 else fmt
            res = stream_transcribe_file(
                base_url=base_url,
                api_key=api_key,
                file_path=item.path,
                lang=lang,
                fmt=api_fmt,
                prompt=prompt,
                on_event=_on_event,
                cancel_event=cancel_event,
                exclude_langs=list(cfg.dictation.exclude_langs),
            )
            content = str(res.get("content", ""))
            text = str(res.get("text", ""))
            res_lang = str(res.get("lang", ""))

        # Always keep the UI format code (`txt`/`srt`/`vtt`/`json`) instead of
        # server labels like `verbose_json` or `text` so export & translation match.
        res_fmt = fmt

        if diarize_speakers >= 0 and not cancel_event.is_set():
            parsed: dict[str, Any] = {}
            try:
                loaded = json.loads(content)
                if isinstance(loaded, dict):
                    parsed = loaded
            except json.JSONDecodeError:
                parsed = {}
            words = parsed.get("words") if isinstance(parsed.get("words"), list) else []
            diar_segs: list[dict[str, Any]] | None = None
            if diarizer is not None and words:
                queue.mark_diarizing(item.item_id, 0.0)
                _notify_update()
                try:
                    diar_segs = diarizer.diarize_file(
                        item.path,
                        num_speakers=diarize_speakers,
                        threshold=diarize_threshold,
                        on_progress=lambda f: (
                            queue.mark_diarizing(item.item_id, f),
                            _notify_update(),
                        ),
                        cancel_event=cancel_event,
                    )
                except DiarizationCancelledError:
                    raise
                except Exception as d_exc:
                    log.warning("offline diarization failed for %s: %s", item.path, d_exc)
                    _notify_toast(f"Диаризация пропущена: {str(d_exc)[:56]}")
            if diar_segs is not None and words:
                tagged = assign_words_to_speakers(words, diar_segs)
                turns = group_speaker_turns(tagged)
                content = render_diarized_output(fmt, turns, raw_verbose_json=parsed)
            elif words:
                turns = group_speaker_turns([dict(w, speaker="Спикер 1") for w in words])
                if fmt == "json":
                    content = json.dumps(parsed, ensure_ascii=False, indent=2)
                else:
                    content = render_diarized_output(fmt, turns, raw_verbose_json=parsed)
                    content = content.replace("[Спикер 1] ", "")
            else:
                content = text or content

        if trans_mode != "off" and translator is not None and not cancel_event.is_set():
            queue.mark_translating(item.item_id)
            _notify_update()
            src_lang = res_lang or lang
            try:
                content = translate_formatted_output(
                    res_fmt,
                    content,
                    lambda batch: translator.translate_batch(
                        batch,
                        from_lang=src_lang,
                        to_lang=trans_target,
                    ),
                    mode=trans_mode,
                    target_lang=trans_target,
                )
            except Exception as tx_exc:
                log.warning("file translation failed for %s: %s", item.path, tx_exc)
                _notify_toast(f"Перевод пропущен: {str(tx_exc)[:64]}")

        if cancel_event.is_set():
            raise TranscriptionCancelledError("cancelled before completion")

        queue.mark_done(
            item.item_id,
            content=content,
            text=text,
            lang=res_lang,
            duration=float(res.get("duration", 0.0)),
            fmt=res_fmt,
        )
    except (TranscriptionCancelledError, DiarizationCancelledError, SherpaAsrCancelledError):
        queue.mark_cancelled(item.item_id)
    except Exception as exc:
        log.warning("transcription failed for %s: %s", item.path, exc)
        queue.mark_error(item.item_id, str(exc))
    finally:
        _notify_update()
