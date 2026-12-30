"""Live subtitles session controller (PipeWire capture, WS, diarization, translation, recording)."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from gi.repository import GLib

from .audio import PipeWireRecorder
from .audio_recorder import SubtitlesAudioRecorder, make_recording_path
from .config import AppConfig
from .dictionary import PersonalDictionary
from .diarization import (
    DiarizationClient,
    OnlineSpeakerClusterer,
    PcmRingBuffer,
    extract_active_speech_pcm,
    extract_timbre_vector,
)
from .subtitles_model import SubtitleCue, SubtitlesTranscript
from .translation import ArgosTranslationClient
from .ws_client import DaemonWsClient

log = logging.getLogger(__name__)

SOURCE_OPTIONS = [("system", "Система"), ("mic", "Микрофон"), ("both", "Оба")]


def format_subtitles_status(
    source_mode: str,
    configured_lang: str,
    stream_langs: dict[str, str],
) -> str:
    src_label = dict(SOURCE_OPTIONS).get(source_mode, source_mode)
    if source_mode == "both":
        sys_lang = stream_langs.get("system")
        mic_lang = stream_langs.get("mic")
        if sys_lang and mic_lang and sys_lang != mic_lang:
            return f"● {src_label} (Система: {sys_lang} · Я: {mic_lang})"
        lang = sys_lang or mic_lang or configured_lang
        return f"● {src_label} ({lang})"
    lang = stream_langs.get(source_mode) or configured_lang
    return f"● {src_label} ({lang})"


class _CaptureStream:
    def __init__(
        self,
        channel: str,
        speaker: str,
        recorder: PipeWireRecorder,
        ws: DaemonWsClient,
    ) -> None:
        self.channel = channel
        self.speaker = speaker
        self.recorder = recorder
        self.ws = ws


class SubtitlesSessionController:
    """Owns active live-subtitles capture streams and async enrichment workers."""

    def __init__(
        self,
        cfg: AppConfig,
        transcript: SubtitlesTranscript,
        *,
        translator: ArgosTranslationClient | None = None,
        diarizer: DiarizationClient | None = None,
        dictionary: PersonalDictionary | None = None,
        on_captions_changed: Callable[[bool], None] = lambda _full: None,
        on_status: Callable[[str], None] = lambda _msg: None,
        on_recording_saved: Callable[[Path | None], None] = lambda _p: None,
        on_state_change: Callable[[], None] | None = None,
    ) -> None:
        self._cfg = cfg
        self._transcript = transcript
        self._translator = translator
        self._diarizer = diarizer
        self._dictionary = dictionary
        self._on_captions_changed = on_captions_changed
        self._on_status = on_status
        self._on_recording_saved = on_recording_saved
        self._on_state_change = on_state_change

        self._streams: list[_CaptureStream] = []
        self._stream_langs: dict[str, str] = {}
        self._active_exclude_langs: list[str] = []
        self._tx_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tyni-translate")
        self._diarize_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tyni-diarize")
        self._ring_buffers: dict[str, PcmRingBuffer] = {}
        self._last_commit_sample: dict[str, int] = {}
        self._clusterers: dict[str, OnlineSpeakerClusterer] = {}
        self._diarize_gen: int = 0
        self._active_diarize_mode: str = "off"
        self._diarize_fallback_active = False
        self._audio_recorder: SubtitlesAudioRecorder | None = None
        self._active_recording_paths: set[Path] = set()
        self._reaper_threads: list[threading.Thread] = []
        self._tx_error_shown = False
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def active_exclude_langs(self) -> list[str]:
        return list(self._active_exclude_langs)

    def compose_running_status(self) -> str:
        status = format_subtitles_status(
            self._cfg.subtitles.source,
            self._cfg.subtitles.lang,
            self._stream_langs,
        )
        if self._audio_recorder is not None:
            status = f"● REC · {status[2:]}" if status.startswith("● ") else f"● REC · {status}"
        if self._diarize_fallback_active:
            status = f"{status} · нет нейро-моделей (тембр)"
        return status

    def reset_translation_error(self) -> None:
        self._tx_error_shown = False

    def reset_diarization(self) -> None:
        self._diarize_fallback_active = False
        self.rebuild_live_clusterers()
        for ch, rb in self._ring_buffers.items():
            self._last_commit_sample[ch] = rb.total_samples

    def sync_config(self) -> None:
        live_mode = self._cfg.diarization.live_mode
        if live_mode != self._active_diarize_mode:
            self._diarize_fallback_active = False
            self.rebuild_live_clusterers()
        elif live_mode != "off":
            thr = (
                float(self._cfg.diarization.timbre_threshold)
                if (live_mode == "timbre" or self._diarize_fallback_active)
                else float(self._cfg.diarization.neural_threshold)
            )
            max_spk = max(1, int(self._cfg.diarization.max_speakers))
            for cl in self._clusterers.values():
                cl.update_params(threshold=thr, max_speakers=max_spk)
        for stream in self._streams:
            stream.ws.update_connection(
                self._cfg.server.ws_url,
                self._cfg.server.normalized_api_key(),
            )

    def rebuild_live_clusterers(self) -> None:
        self._diarize_gen += 1
        self._clusterers.clear()
        live_mode = self._cfg.diarization.live_mode
        self._active_diarize_mode = live_mode
        if live_mode == "off":
            return
        thr = (
            float(self._cfg.diarization.neural_threshold)
            if (live_mode == "neural" and not self._diarize_fallback_active)
            else float(self._cfg.diarization.timbre_threshold)
        )
        max_spk = max(1, int(self._cfg.diarization.max_speakers))
        source_mode = self._cfg.subtitles.source
        target_ch = "system" if source_mode in ("system", "both") else "mic"
        self._clusterers[target_ch] = OnlineSpeakerClusterer(
            threshold=thr,
            max_speakers=max_spk,
            label_prefix="Спикер",
        )

    def start(self, *, sink_id: str | None, source_id: str | None) -> None:
        if self._running:
            return
        self._running = True
        self._streams.clear()
        self._stream_langs.clear()
        self._ring_buffers.clear()
        self._last_commit_sample.clear()
        self._diarize_fallback_active = False
        self._active_exclude_langs = list(self._cfg.dictation.exclude_langs)
        self._tx_error_shown = False

        source_mode = self._cfg.subtitles.source
        lang = self._cfg.subtitles.lang

        specs: list[tuple[str, str, str | None, bool]] = []
        if source_mode in ("system", "both"):
            specs.append(("system", "Система", sink_id, True))
        if source_mode in ("mic", "both"):
            specs.append(("mic", "Я", source_id, False))

        for channel, _speaker, _target, _capture_sink in specs:
            self._ring_buffers[channel] = PcmRingBuffer(max_secs=30.0)
            self._last_commit_sample[channel] = 0
        self.rebuild_live_clusterers()

        self._audio_recorder = None
        if self._cfg.subtitles.record_audio:
            dest = make_recording_path(
                self._cfg.subtitles.record_dir,
                fmt=self._cfg.subtitles.record_format,
                reserved=self._active_recording_paths,
            )
            rec_channels = [ch for ch, _, _, _ in specs]
            recorder = SubtitlesAudioRecorder(
                dest_path=dest,
                fmt=self._cfg.subtitles.record_format,
                channels=rec_channels,
                on_error=lambda msg: GLib.idle_add(self._emit_status_idle, msg[:54]),
            )
            recorder.start()
            if recorder.is_running:
                self._audio_recorder = recorder
                self._active_recording_paths.add(dest)

        prompt = self._dictionary.prompt_string() if self._dictionary is not None else None
        for channel, speaker, target, capture_sink in specs:
            stream_ref: dict[str, _CaptureStream] = {}

            def _make_on_chunk(
                ref: dict[str, _CaptureStream],
                ch: str,
            ) -> Callable[[bytes, float], None]:
                def _on_chunk(chunk: bytes, _rms: float) -> None:
                    if not self._running:
                        return
                    rb = self._ring_buffers.get(ch)
                    if rb is not None:
                        rb.append(chunk)
                    if self._audio_recorder is not None:
                        self._audio_recorder.push_chunk(ch, chunk)
                    if "s" in ref:
                        ref["s"].ws.send_pcm(chunk)
                return _on_chunk

            def _make_on_event(ch: str, spk: str) -> Callable[[dict[str, Any]], None]:
                def _on_event(ev: dict[str, Any]) -> None:
                    self._handle_ws_event(ch, spk, ev)
                return _on_event

            def _make_on_error(ch: str) -> Callable[[str], None]:
                def _on_error(msg: str) -> None:
                    log.warning("subtitles [%s] error: %s", ch, msg)
                    self._on_status(f"Ошибка ({ch}): {msg[:48]}")
                return _on_error

            ws = DaemonWsClient(
                url=self._cfg.server.ws_url,
                api_key=self._cfg.server.normalized_api_key(),
                on_event=_make_on_event(channel, speaker),
                on_error=_make_on_error(channel),
            )
            rec = PipeWireRecorder(
                on_chunk=_make_on_chunk(stream_ref, channel),
                on_error=_make_on_error(channel),
                target=target,
                capture_sink=capture_sink,
                noise_filter="off" if capture_sink else self._cfg.dictation.mic_noise_filter,
            )
            cs = _CaptureStream(channel=channel, speaker=speaker, recorder=rec, ws=ws)
            stream_ref["s"] = cs
            self._streams.append(cs)

            ws.start(
                lang=lang,
                beam=self._cfg.models.beam,
                low_cpu=self._cfg.models.low_cpu,
                exclude_langs=self._cfg.dictation.exclude_langs,
                prompt=prompt,
            )
            rec.start()

        self._on_status(self.compose_running_status())
        self._on_captions_changed(True)
        if self._on_state_change:
            self._on_state_change()

    def stop(self, blocking: bool = False) -> Path | None:
        if not self._running and not self._streams and self._audio_recorder is None:
            return None
        self._running = False
        self._diarize_gen += 1
        streams = self._streams
        self._streams = []
        for cs in streams:
            cs.recorder.stop()
            cs.ws.close()
        recorder = self._audio_recorder
        self._audio_recorder = None
        saved_path: Path | None = None
        if recorder is not None:
            dest = recorder.dest_path
            if blocking:
                saved_path = recorder.stop()
                self._active_recording_paths.discard(dest)
                self._on_recording_saved(saved_path)
            else:
                self._on_status("Сохранение записи…")
                self._reaper_threads = [t for t in self._reaper_threads if t.is_alive()]
                reaper = recorder.stop_async(
                    on_done=lambda p, d=dest: GLib.idle_add(self._emit_recording_saved_idle, p, d)
                )
                if reaper is not None:
                    self._reaper_threads.append(reaper)
        else:
            self._on_status("Остановлено")
        if self._on_state_change:
            self._on_state_change()
        return saved_path

    def _emit_status_idle(self, msg: str) -> bool:
        self._on_status(msg)
        return GLib.SOURCE_REMOVE

    def _emit_recording_saved_idle(self, path: Path | None, dest: Path | None = None) -> bool:
        if dest is not None:
            self._active_recording_paths.discard(dest)
        self._on_recording_saved(path)
        return GLib.SOURCE_REMOVE

    def _handle_ws_event(self, channel: str, speaker: str, ev: dict[str, Any]) -> None:
        etype = ev.get("type")
        if etype == "partial":
            self._transcript.on_partial(channel, str(ev.get("text", "")), speaker=speaker)
            self._on_captions_changed(False)
        elif etype == "commit":
            words = ev.get("words") if isinstance(ev.get("words"), list) else None
            txt = str(ev.get("text", ""))
            if self._dictionary is not None and txt:
                txt = self._dictionary.apply_replacements(txt)
            cue = self._transcript.on_commit(channel, txt, speaker=speaker, words=words)
            if cue is not None:
                self._schedule_cue_diarization(channel, cue)
                self._schedule_cue_translation(channel, cue)
            self._on_captions_changed(False)
        elif etype == "replace":
            txt = str(ev.get("text", ""))
            if self._dictionary is not None and txt:
                txt = self._dictionary.apply_replacements(txt)
            cue = self._transcript.on_replace(channel, txt, speaker=speaker)
            if cue is not None:
                self._schedule_cue_diarization(channel, cue)
                self._schedule_cue_translation(channel, cue)
            self._on_captions_changed(False)
        elif etype == "ready":
            lang = ev.get("lang")
            if lang and lang != "auto":
                self._stream_langs[channel] = str(lang)
                if self._running:
                    self._on_status(self.compose_running_status())
        elif etype == "lang":
            lang = ev.get("lang")
            if lang:
                self._stream_langs[channel] = str(lang)
                if self._running:
                    self._on_status(self.compose_running_status())
        elif etype == "error":
            self._on_status(f"Ошибка: {str(ev.get('message', ''))[:48]}")

    def _schedule_cue_translation(self, channel: str, cue: SubtitleCue) -> None:
        if not self._cfg.translation.is_enabled or self._translator is None:
            return
        src_lang = self._stream_langs.get(channel) or self._cfg.subtitles.lang
        target_lang = self._cfg.translation.target_lang
        translator = self._translator
        text = cue.text
        cue_id = cue.cue_id

        def _work() -> None:
            try:
                translated = translator.translate(text, from_lang=src_lang, to_lang=target_lang)
            except Exception as exc:
                log.warning("subtitle translation failed: %s", exc)
                if not self._tx_error_shown:
                    self._tx_error_shown = True
                    GLib.idle_add(self._emit_status_idle, f"Перевод: {str(exc)[:42]}")
                return
            GLib.idle_add(self._on_cue_translated, cue_id, translated)

        try:
            self._tx_executor.submit(_work)
        except RuntimeError:
            pass

    def _on_cue_translated(self, cue_id: int, translated: str) -> bool:
        if self._transcript.set_translation(cue_id, translated):
            self._on_captions_changed(True)
        return GLib.SOURCE_REMOVE

    def _schedule_cue_diarization(self, channel: str, cue: SubtitleCue) -> None:
        clusterer = self._clusterers.get(channel)
        rb = self._ring_buffers.get(channel)
        live_mode = self._cfg.diarization.live_mode
        if clusterer is None or rb is None or live_mode == "off":
            return
        start_sample = self._last_commit_sample.get(channel, 0)
        pcm = rb.slice_since(start_sample, max_secs=12.0)
        self._last_commit_sample[channel] = rb.total_samples
        if not pcm:
            return
        cue_id = cue.cue_id
        min_secs = max(0.3, float(self._cfg.diarization.min_segment_secs))
        diarizer = self._diarizer
        gen = self._diarize_gen

        def _work() -> None:
            if gen != self._diarize_gen:
                return
            vec: Any = None
            if live_mode == "neural" and diarizer is not None and not self._diarize_fallback_active:
                active_pcm = extract_active_speech_pcm(pcm, min_speech_secs=min_secs)
                if active_pcm is not None:
                    try:
                        vec = diarizer.embed_pcm(active_pcm)
                    except Exception as exc:
                        if gen != self._diarize_gen:
                            return
                        log.warning("neural speaker embedding failed, falling back to timbre: %s", exc)
                        if not self._diarize_fallback_active:
                            self._diarize_fallback_active = True
                            clusterer.reset()
                            clusterer.update_params(
                                threshold=float(self._cfg.diarization.timbre_threshold),
                                max_speakers=max(1, int(self._cfg.diarization.max_speakers)),
                            )
                            GLib.idle_add(self._refresh_running_status)
                        vec = extract_timbre_vector(pcm, min_speech_secs=min_secs)
                else:
                    vec = None
            else:
                vec = extract_timbre_vector(pcm, min_speech_secs=min_secs)

            if gen != self._diarize_gen:
                return
            label = clusterer.assign(vec)
            if gen != self._diarize_gen:
                return
            GLib.idle_add(self._on_cue_speaker, cue_id, label, gen)

        try:
            self._diarize_executor.submit(_work)
        except RuntimeError:
            pass

    def _refresh_running_status(self) -> bool:
        if self._running:
            self._on_status(self.compose_running_status())
        return GLib.SOURCE_REMOVE

    def _on_cue_speaker(self, cue_id: int, speaker: str, gen: int) -> bool:
        if gen != self._diarize_gen:
            return GLib.SOURCE_REMOVE
        if self._transcript.set_speaker(cue_id, speaker):
            self._on_captions_changed(True)
        return GLib.SOURCE_REMOVE

    def shutdown(self) -> None:
        self.stop(blocking=True)
        for reaper in self._reaper_threads:
            if reaper.is_alive():
                reaper.join(timeout=4.0)
        self._reaper_threads.clear()
        self._active_recording_paths.clear()
        self._tx_executor.shutdown(wait=False, cancel_futures=True)
        self._diarize_executor.shutdown(wait=False, cancel_futures=True)
