"""Word-to-speaker alignment and format-preserving diarized transcript rendering."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from ..subtitles_model import format_srt_timestamp


@dataclass
class SpeakerTurn:
    speaker: str
    start: float
    end: float
    text: str
    words: list[dict[str, Any]]


def _join_words(words: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for w in words:
        tok = str(w.get("text", w.get("word", "")))
        if not tok:
            continue
        join = bool(w.get("join", False))
        if parts and not join and not parts[-1].endswith(("\n", " ")) and not tok.startswith("\n"):
            parts.append(" ")
        parts.append(tok)
    return "".join(parts).strip()


def _format_vtt_timestamp(secs: float) -> str:
    return format_srt_timestamp(secs).replace(",", ".")


def assign_words_to_speakers(
    words: list[dict[str, Any]],
    segments: list[dict[str, Any]],
    label_prefix: str = "Спикер",
) -> list[dict[str, Any]]:
    """Assign each timestamped word to a normalized speaker label (`Спикер 1`, ...)."""
    if not words:
        return []
    if not segments:
        return [dict(w, speaker=f"{label_prefix} 1") for w in words]

    ordered_segs = sorted(
        [
            {
                "start": float(s.get("start", 0.0)),
                "end": float(s.get("end", 0.0)),
                "speaker": str(s.get("speaker", 0)),
            }
            for s in segments
            if float(s.get("end", 0.0)) > float(s.get("start", 0.0))
        ],
        key=lambda s: s["start"],
    )
    if not ordered_segs:
        return [dict(w, speaker=f"{label_prefix} 1") for w in words]

    raw_to_label: dict[str, str] = {}

    def _label(raw_spk: str) -> str:
        lbl = raw_to_label.get(raw_spk)
        if lbl is None:
            lbl = f"{label_prefix} {len(raw_to_label) + 1}"
            raw_to_label[raw_spk] = lbl
        return lbl

    assigned: list[dict[str, Any]] = []
    prev_raw: str | None = None
    n_segs = len(ordered_segs)
    seg_idx = 0
    prev_w_start = -float("inf")
    best_left_seg: dict[str, Any] | None = None
    best_left_end = -float("inf")

    for w in words:
        w_start = float(w.get("start", 0.0))
        w_end = max(w_start, float(w.get("end", w_start)))
        w_mid = 0.5 * (w_start + w_end)

        if w_start < prev_w_start:
            seg_idx = 0
            best_left_seg = None
            best_left_end = -float("inf")
        prev_w_start = w_start

        while seg_idx < n_segs and ordered_segs[seg_idx]["end"] <= w_start:
            seg = ordered_segs[seg_idx]
            if seg["end"] > best_left_end:
                best_left_end = seg["end"]
                best_left_seg = seg
            seg_idx += 1

        best_raw: str | None = None
        best_overlap = 0.0
        first_right_seg: dict[str, Any] | None = None
        j = seg_idx
        while j < n_segs:
            seg = ordered_segs[j]
            if w_end > w_start and seg["start"] >= w_end:
                first_right_seg = seg
                break
            if seg["start"] > w_end:
                first_right_seg = seg
                break
            if seg["end"] > w_start:
                ov = min(w_end, seg["end"]) - max(w_start, seg["start"])
                if ov > best_overlap:
                    best_overlap = ov
                    best_raw = seg["speaker"]
                elif w_end == w_start and seg["start"] <= w_mid <= seg["end"] and best_raw is None:
                    best_raw = seg["speaker"]
            j += 1

        if best_raw is None:
            nearest_seg: dict[str, Any] | None = None
            nearest_dist = float("inf")
            if best_left_seg is not None:
                d_left = max(0.0, w_mid - best_left_end)
                if d_left < nearest_dist:
                    nearest_dist = d_left
                    nearest_seg = best_left_seg
            if first_right_seg is not None:
                d_right = max(0.0, first_right_seg["start"] - w_mid)
                if d_right < nearest_dist:
                    nearest_dist = d_right
                    nearest_seg = first_right_seg
            if nearest_seg is not None and nearest_dist <= 1.5:
                best_raw = nearest_seg["speaker"]
            elif prev_raw is not None:
                best_raw = prev_raw
            else:
                best_raw = ordered_segs[0]["speaker"]

        prev_raw = best_raw
        copy_w = dict(w)
        copy_w["_raw_speaker"] = best_raw
        assigned.append(copy_w)

    # Smooth isolated single-word flickers (< 0.35s) surrounded by the same other speaker.
    if len(assigned) >= 3:
        for i in range(1, len(assigned) - 1):
            cur = assigned[i]
            dur = float(cur.get("end", 0.0)) - float(cur.get("start", 0.0))
            left_spk = assigned[i - 1]["_raw_speaker"]
            right_spk = assigned[i + 1]["_raw_speaker"]
            if dur < 0.35 and left_spk == right_spk and cur["_raw_speaker"] != left_spk:
                cur["_raw_speaker"] = left_spk

    out: list[dict[str, Any]] = []
    for w in assigned:
        raw_spk = w.pop("_raw_speaker")
        w["speaker"] = _label(raw_spk)
        out.append(w)
    return out


def group_speaker_turns(words: list[dict[str, Any]], max_pause_secs: float = 2.0) -> list[SpeakerTurn]:
    """Group speaker-tagged words into contiguous turns."""
    turns: list[SpeakerTurn] = []
    buf: list[dict[str, Any]] = []

    def _flush() -> None:
        if not buf:
            return
        text = _join_words(buf)
        if text:
            start = max(0.0, float(buf[0].get("start", 0.0)))
            end = max(start + 0.1, float(buf[-1].get("end", start)))
            turns.append(
                SpeakerTurn(
                    speaker=str(buf[0].get("speaker", "Спикер 1")),
                    start=start,
                    end=end,
                    text=text,
                    words=list(buf),
                )
            )
        buf.clear()

    for w in words:
        tok = str(w.get("text", w.get("word", ""))).strip()
        if not tok:
            continue
        if buf:
            prev = buf[-1]
            same_speaker = str(w.get("speaker", "")) == str(prev.get("speaker", ""))
            gap = float(w.get("start", 0.0)) - float(prev.get("end", 0.0))
            if not same_speaker or gap >= max_pause_secs:
                _flush()
        buf.append(w)
    _flush()
    return turns


def _split_turn_cues(turn: SpeakerTurn, max_words: int = 10, max_secs: float = 4.0) -> list[tuple[float, float, str]]:
    cues: list[tuple[float, float, str]] = []
    buf: list[dict[str, Any]] = []

    def _flush() -> None:
        if not buf:
            return
        txt = _join_words(buf)
        if txt:
            start = max(0.0, float(buf[0].get("start", 0.0)))
            end = max(start + 0.1, float(buf[-1].get("end", start)))
            cues.append((start, end, f"[{turn.speaker}] {txt}"))
        buf.clear()

    for w in turn.words:
        tok = str(w.get("text", w.get("word", "")))
        if not tok.strip():
            continue
        if buf:
            first_start = float(buf[0].get("start", 0.0))
            cur_end = float(w.get("end", first_start))
            if len(buf) >= max_words or (cur_end - first_start) > max_secs:
                _flush()
        buf.append(w)
        if tok.rstrip().endswith((".", "!", "?", "\n")):
            _flush()
    _flush()
    return cues


def render_diarized_output(
    fmt: str,
    turns: list[SpeakerTurn],
    raw_verbose_json: dict[str, Any] | None = None,
) -> str:
    """Render speaker turns into `txt`, `srt`, `vtt`, or `json`."""
    norm = (fmt or "txt").strip().lower()

    if norm == "json":
        payload = dict(raw_verbose_json) if isinstance(raw_verbose_json, dict) else {}
        speakers: list[str] = []
        segments_out: list[dict[str, Any]] = []
        words_out: list[dict[str, Any]] = []
        for t in turns:
            if t.speaker not in speakers:
                speakers.append(t.speaker)
            segments_out.append(
                {
                    "speaker": t.speaker,
                    "start": round(t.start, 3),
                    "end": round(t.end, 3),
                    "text": t.text,
                }
            )
            words_out.extend(t.words)
        payload["speakers"] = speakers
        payload["segments"] = segments_out
        payload["words"] = words_out
        if "text" not in payload:
            payload["text"] = " ".join(t.text for t in turns)
        return json.dumps(payload, ensure_ascii=False, indent=2)

    if norm == "srt":
        blocks: list[str] = []
        idx = 1
        for t in turns:
            for start, end, body in _split_turn_cues(t):
                blocks.append(f"{idx}\n{format_srt_timestamp(start)} --> {format_srt_timestamp(end)}\n{body}\n")
                idx += 1
        return "\n".join(blocks)

    if norm == "vtt":
        blocks = ["WEBVTT\n"]
        for t in turns:
            for start, end, body in _split_turn_cues(t):
                blocks.append(f"{_format_vtt_timestamp(start)} --> {_format_vtt_timestamp(end)}\n{body}\n")
        return "\n".join(blocks)

    # Default: txt
    return "\n\n".join(f"[{t.speaker}] {t.text}" for t in turns)
