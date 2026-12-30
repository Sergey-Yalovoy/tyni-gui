from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any


@dataclass
class SubtitleCue:
    start: float
    end: float
    text: str
    speaker: str = ""
    channel: str = ""
    cue_id: int = 0
    translation: str = ""


def format_srt_timestamp(secs: float) -> str:
    total_ms = int(round(max(0.0, secs) * 1000.0))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def format_short_timestamp(secs: float) -> str:
    total_s = int(max(0.0, secs))
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def _format_cue_text(text: str, speaker: str, show_speakers: bool) -> str:
    if show_speakers and speaker:
        return f"[{speaker}] {text}"
    return text


class SubtitlesTranscript:
    """In-memory rolling live subtitles transcript supporting dual channels (system + mic)."""

    def __init__(self) -> None:
        self._cues: list[SubtitleCue] = []
        self._cue_by_id: dict[int, SubtitleCue] = {}
        self._partials: dict[str, tuple[str, str]] = {}
        self._session_start: float = time.monotonic()
        self._next_id = 1

    def reset(self, now: float | None = None) -> None:
        self._cues.clear()
        self._cue_by_id.clear()
        self._partials.clear()
        self._session_start = time.monotonic() if now is None else now
        self._next_id = 1

    def cues(self) -> list[SubtitleCue]:
        return list(self._cues)

    def has_content(self) -> bool:
        return bool(self._cues) or any(text.strip() for _, text in self._partials.values())

    def on_partial(self, channel: str, text: str, speaker: str = "") -> None:
        clean = " ".join(text.split())
        if clean:
            self._partials[channel] = (speaker, clean)
        else:
            self._partials.pop(channel, None)

    def on_commit(
        self,
        channel: str,
        text: str,
        speaker: str = "",
        words: list[dict[str, Any]] | None = None,
        elapsed: float | None = None,
    ) -> SubtitleCue | None:
        self._partials.pop(channel, None)
        clean = " ".join(text.split())
        if not clean:
            return None

        start, end = self._resolve_times(clean, words=words, elapsed=elapsed)
        cue = SubtitleCue(
            start=start,
            end=end,
            text=clean,
            speaker=speaker,
            channel=channel,
            cue_id=self._next_id,
        )
        self._next_id += 1
        self._cues.append(cue)
        self._cue_by_id[cue.cue_id] = cue
        return cue

    def on_replace(
        self,
        channel: str,
        text: str,
        speaker: str = "",
        elapsed: float | None = None,
    ) -> SubtitleCue | None:
        self._partials.pop(channel, None)
        if any(c.channel == channel for c in self._cues):
            return None
        clean = " ".join(text.split())
        if not clean:
            return None
        start, end = self._resolve_times(clean, words=None, elapsed=elapsed)
        cue = SubtitleCue(
            start=start,
            end=end,
            text=clean,
            speaker=speaker,
            channel=channel,
            cue_id=self._next_id,
        )
        self._next_id += 1
        self._cues.append(cue)
        self._cue_by_id[cue.cue_id] = cue
        return cue

    def set_translation(self, cue_id: int, translation: str) -> bool:
        cue = self._cue_by_id.get(cue_id)
        if cue is None:
            return False
        cue.translation = " ".join(translation.split())
        return True

    def set_speaker(self, cue_id: int, speaker: str) -> bool:
        clean = speaker.strip()
        if not clean:
            return False
        cue = self._cue_by_id.get(cue_id)
        if cue is None:
            return False
        cue.speaker = clean
        return True

    def _resolve_times(
        self,
        clean_text: str,
        words: list[dict[str, Any]] | None,
        elapsed: float | None,
    ) -> tuple[float, float]:
        if words:
            starts = [
                float(w["start"])
                for w in words
                if isinstance(w, dict) and isinstance(w.get("start"), (int, float))
            ]
            ends = [
                float(w["end"])
                for w in words
                if isinstance(w, dict) and isinstance(w.get("end"), (int, float))
            ]
            if starts and ends:
                start = max(0.0, starts[0])
                end = max(start + 0.1, ends[-1])
                return start, end

        end = (
            max(0.2, float(elapsed))
            if elapsed is not None
            else max(0.2, time.monotonic() - self._session_start)
        )
        est_dur = min(4.0, max(0.5, len(clean_text) * 0.06))
        start = max(0.0, end - est_dur)
        if end < start + 0.1:
            end = start + 0.1
        return start, end

    def _render_cue_lines(self, cue: SubtitleCue, show_speakers: bool, display_mode: str, arrow: bool = False) -> list[str]:
        if display_mode == "translated_only":
            body = cue.translation or cue.text
            return [_format_cue_text(body, cue.speaker, show_speakers)]
        if display_mode == "both":
            orig = _format_cue_text(cue.text, cue.speaker, show_speakers)
            if cue.translation and cue.translation.lower() != cue.text.lower():
                prefix = "↳ " if arrow else ""
                return [orig, f"{prefix}{cue.translation}"]
            return [orig]
        return [_format_cue_text(cue.text, cue.speaker, show_speakers)]

    def render_cue_text(
        self,
        cue: SubtitleCue,
        show_speakers: bool = True,
        display_mode: str = "off",
    ) -> str:
        return "\n".join(self._render_cue_lines(cue, show_speakers, display_mode, arrow=True))

    def render_partial_lines(
        self,
        show_speakers: bool = True,
    ) -> str:
        lines: list[str] = []
        for speaker, text in self._partials.values():
            if text:
                lines.append(_format_cue_text(text, speaker, show_speakers))
        return "\n".join(lines)

    def render_all_lines(
        self,
        show_speakers: bool = True,
        display_mode: str = "off",
    ) -> str:
        lines: list[str] = []
        for c in self._cues:
            lines.extend(self._render_cue_lines(c, show_speakers, display_mode, arrow=True))
        for speaker, text in self._partials.values():
            if text:
                lines.append(_format_cue_text(text, speaker, show_speakers))
        return "\n".join(lines)

    def format_export(
        self,
        style: str = "cues",
        display_mode: str = "off",
        include_speakers: bool = True,
        include_timestamps: bool = False,
        include_translation: bool = True,
    ) -> str:
        if not self._cues:
            return ""
        eff_mode = display_mode if include_translation else "off"

        if style == "plain":
            orig = " ".join(c.text for c in self._cues)
            if eff_mode == "translated_only":
                return " ".join((c.translation or c.text) for c in self._cues)
            if eff_mode == "both":
                has_diff = any(c.translation and c.translation.lower() != c.text.lower() for c in self._cues)
                if has_diff:
                    trans = " ".join((c.translation or c.text) for c in self._cues)
                    return f"{orig}\n\n{trans}"
            return orig

        if style == "formatted":
            groups: list[list[SubtitleCue]] = []
            for cue in self._cues:
                if (
                    not groups
                    or cue.speaker != groups[-1][-1].speaker
                    or (cue.start - groups[-1][-1].end) >= 3.0
                ):
                    groups.append([cue])
                else:
                    groups[-1].append(cue)

            paragraphs: list[str] = []
            for grp in groups:
                prefix_parts: list[str] = []
                if include_timestamps:
                    prefix_parts.append(f"[{format_short_timestamp(grp[0].start)}]")
                if include_speakers and grp[0].speaker:
                    prefix_parts.append(f"[{grp[0].speaker}]")
                prefix = " ".join(prefix_parts)

                orig = " ".join(c.text for c in grp)
                trans = " ".join((c.translation or c.text) for c in grp)
                has_diff = any(c.translation and c.translation.lower() != c.text.lower() for c in grp)

                if eff_mode == "translated_only":
                    body = trans
                    paragraphs.append(f"{prefix} {body}".strip() if prefix else body)
                elif eff_mode == "both":
                    head = f"{prefix} {orig}".strip() if prefix else orig
                    if has_diff:
                        paragraphs.append(f"{head}\n↳ {trans}")
                    else:
                        paragraphs.append(head)
                else:
                    paragraphs.append(f"{prefix} {orig}".strip() if prefix else orig)
            return "\n\n".join(paragraphs)

        # Default: "cues" (line-by-line with optional markers)
        out: list[str] = []
        for c in self._cues:
            lines = self._render_cue_lines(c, include_speakers, eff_mode, arrow=True)
            if include_timestamps and lines:
                lines[0] = f"[{format_short_timestamp(c.start)}] {lines[0]}"
            out.append("\n".join(lines))
        return "\n".join(out)

    def format_srt(
        self,
        show_speakers: bool = True,
        display_mode: str = "off",
        include_translation: bool = True,
    ) -> str:
        eff_mode = display_mode if include_translation else "off"
        blocks: list[str] = []
        for idx, cue in enumerate(self._cues, start=1):
            body = "\n".join(self._render_cue_lines(cue, show_speakers, eff_mode, arrow=False))
            blocks.append(
                f"{idx}\n{format_srt_timestamp(cue.start)} --> {format_srt_timestamp(cue.end)}\n{body}\n"
            )
        return "\n".join(blocks)
