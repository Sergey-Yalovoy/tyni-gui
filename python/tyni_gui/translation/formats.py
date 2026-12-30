from __future__ import annotations

import json
import re
from typing import Callable, Iterable

_UK_CHARS = frozenset("іїєґІЇЄҐ")
_TIMESTAMP_RE = re.compile(r"-->")


def detect_text_lang_heuristic(
    text: str,
    fallback: str = "en",
    exclude_langs: Iterable[str] | None = None,
) -> str:
    """Fast heuristic language detector for `auto` translation routing."""
    excluded = {str(x).strip().lower() for x in (exclude_langs or []) if str(x).strip()}
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return fallback
    if "uk" not in excluded and any(ch in _UK_CHARS for ch in letters):
        return "uk"
    cyrillic = sum(1 for ch in letters if "\u0400" <= ch <= "\u04ff")
    if "ru" not in excluded and cyrillic / len(letters) >= 0.3:
        return "ru"
    latin = sum(1 for ch in letters if ("a" <= ch.lower() <= "z"))
    if "en" not in excluded and latin > 0:
        return "en"
    return fallback


def _translate_cue_blocks(
    blocks: list[list[str]],
    translate_batch_fn: Callable[[list[str]], list[str]],
    mode: str,
) -> list[str]:
    cue_entries: list[tuple[list[str], str]] = []
    texts_to_translate: list[str] = []

    for lines in blocks:
        ts_idx = next((i for i, ln in enumerate(lines) if _TIMESTAMP_RE.search(ln)), -1)
        if ts_idx == -1 or ts_idx + 1 >= len(lines):
            cue_entries.append((lines, ""))
            continue
        header = lines[: ts_idx + 1]
        body = " ".join(ln.strip() for ln in lines[ts_idx + 1 :] if ln.strip())
        cue_entries.append((header, body))
        texts_to_translate.append(body)

    translated = translate_batch_fn(texts_to_translate) if texts_to_translate else []
    t_idx = 0
    out_blocks: list[str] = []
    for header, body in cue_entries:
        if not body:
            out_blocks.append("\n".join(header))
            continue
        trans = translated[t_idx].strip() if t_idx < len(translated) else ""
        t_idx += 1
        if mode == "both":
            if trans and trans.lower() != body.lower():
                out_blocks.append("\n".join(header + [body, trans]))
            else:
                out_blocks.append("\n".join(header + [body]))
        else:
            out_blocks.append("\n".join(header + [trans or body]))
    return out_blocks


def _split_blocks(content: str) -> list[list[str]]:
    normalized = content.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return []
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in normalized.split("\n"):
        if line.strip() == "":
            if current:
                blocks.append(current)
                current = []
        else:
            current.append(line)
    if current:
        blocks.append(current)
    return blocks


def translate_srt(
    content: str,
    translate_batch_fn: Callable[[list[str]], list[str]],
    mode: str = "translated_only",
) -> str:
    blocks = _split_blocks(content)
    if not blocks:
        return content
    rendered = _translate_cue_blocks(blocks, translate_batch_fn, mode=mode)
    return "\n\n".join(rendered) + "\n"


def translate_vtt(
    content: str,
    translate_batch_fn: Callable[[list[str]], list[str]],
    mode: str = "translated_only",
) -> str:
    blocks = _split_blocks(content)
    if not blocks:
        return content
    header_blocks: list[str] = []
    cue_blocks: list[list[str]] = []
    if blocks and blocks[0][0].startswith("WEBVTT"):
        header_blocks.append("\n".join(blocks[0]))
        cue_blocks = blocks[1:]
    else:
        cue_blocks = blocks
    rendered = _translate_cue_blocks(cue_blocks, translate_batch_fn, mode=mode)
    return "\n\n".join(header_blocks + rendered) + "\n"


def translate_txt(
    content: str,
    translate_batch_fn: Callable[[list[str]], list[str]],
    mode: str = "translated_only",
) -> str:
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    non_empty_indices = [i for i, ln in enumerate(lines) if ln.strip()]
    if not non_empty_indices:
        return content
    originals = [lines[i].strip() for i in non_empty_indices]
    translated = translate_batch_fn(originals)
    out = list(lines)
    for pos, idx in enumerate(non_empty_indices):
        orig = originals[pos]
        trans = translated[pos].strip() if pos < len(translated) else ""
        if mode == "both":
            if trans and trans.lower() != orig.lower():
                out[idx] = f"{orig}\n↳ {trans}"
            else:
                out[idx] = orig
        else:
            out[idx] = trans or orig
    return "\n".join(out)


def translate_verbose_json(
    content: str,
    translate_batch_fn: Callable[[list[str]], list[str]],
    target_lang: str,
) -> str:
    payload = json.loads(content)
    if not isinstance(payload, dict):
        return content
    text = str(payload.get("text", "")).strip()
    if text:
        translated = translate_batch_fn([text])
        payload["translated_text"] = translated[0].strip() if translated else ""
    else:
        payload["translated_text"] = ""
    payload["translated_lang"] = target_lang
    return json.dumps(payload, ensure_ascii=False, indent=2)


def translate_formatted_output(
    fmt: str,
    content: str,
    translate_batch_fn: Callable[[list[str]], list[str]],
    mode: str = "translated_only",
    target_lang: str = "ru",
) -> str:
    if mode == "off" or not content.strip():
        return content
    norm = fmt.lower().strip()
    if norm == "srt":
        return translate_srt(content, translate_batch_fn, mode=mode)
    if norm == "vtt":
        return translate_vtt(content, translate_batch_fn, mode=mode)
    if norm in ("json", "verbose_json"):
        return translate_verbose_json(content, translate_batch_fn, target_lang=target_lang)
    return translate_txt(content, translate_batch_fn, mode=mode)
