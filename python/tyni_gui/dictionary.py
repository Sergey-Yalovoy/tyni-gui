"""Portable personal hotword dictionary with auto-learning and auto-promoted replacements."""

from __future__ import annotations

import difflib
import json
import re
from pathlib import Path
from typing import Any

from .config import atomic_write_text, config_path, data_dir

AUTO_SECTION_HEADER = "# auto-learned"
REPLACE_SECTION_HEADER = "# auto-replace"
MAX_ACTIVE_PHRASES = 64
MAX_AUTO_ENTRIES = 256
MAX_AUTO_REPLACEMENTS = 128

_WORD_RE = re.compile(
    r"[A-Za-zА-Яа-яЁёІіЇїЄєҐґ0-9]+(?:[-'][A-Za-zА-Яа-яЁёІіЇїЄєҐґ0-9]+)*"
)
_ASCII_ALPHA_RE = re.compile(r"[A-Za-z]")

_DEFAULT_HEADER = (
    "# Личный словарь подсказок (hotwords) и автозамен для tyni-gui / tinyasr\n"
    "# Одна фраза на строку (первые 64 активны как hotwords). Для точной замены: неверно => верно\n"
)


def dictionary_path() -> Path:
    return config_path().parent / "dictionary.txt"


def dictionary_stats_path() -> Path:
    return data_dir() / "dictionary_stats.json"


def _is_useful_term(term: str) -> bool:
    clean = term.strip()
    if not clean or clean.isdigit():
        return False
    tokens = clean.split()
    if len(tokens) > 3:
        return False
    if len(tokens) == 1:
        if len(clean) >= 4:
            return True
        if _ASCII_ALPHA_RE.search(clean) or "-" in clean:
            return True
        return False
    return any(len(tok) >= 3 or _ASCII_ALPHA_RE.search(tok) for tok in tokens)


def _is_safe_replace_source(wrong: str) -> bool:
    clean = wrong.strip()
    if not clean or clean.isdigit():
        return False
    tokens = clean.split()
    if len(tokens) > 3:
        return False
    if len(tokens) == 1:
        return len(clean) >= 3 or bool(_ASCII_ALPHA_RE.search(clean))
    return True


def _is_meaningful_case_change(orig: str, edited: str) -> bool:
    if len(edited) >= 2 and edited.isupper() and not orig.isupper():
        return True
    if any(ch.isupper() for ch in edited[1:]) and not any(ch.isupper() for ch in orig[1:]):
        return True
    return False


def extract_correction_pairs(raw_text: str, edited_text: str) -> list[tuple[str, str]]:
    """Extract concise `(wrong, right)` replacement pairs (1–3 words) from a user's dictation edit."""
    raw_toks = _WORD_RE.findall(raw_text or "")
    edited_toks = _WORD_RE.findall(edited_text or "")
    if not raw_toks or not edited_toks:
        return []

    matcher = difflib.SequenceMatcher(
        None,
        [t.lower() for t in raw_toks],
        [t.lower() for t in edited_toks],
    )
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "replace" and 1 <= (i2 - i1) <= 3 and 1 <= (j2 - j1) <= 3:
            orig_phrase = " ".join(raw_toks[i1:i2]).strip()
            cand = " ".join(edited_toks[j1:j2]).strip()
            if not _is_useful_term(cand):
                continue
            if orig_phrase.lower() == cand.lower() and not _is_meaningful_case_change(orig_phrase, cand):
                continue
            key = (orig_phrase.lower(), cand.lower())
            if key not in seen:
                seen.add(key)
                pairs.append((orig_phrase, cand))
        elif tag == "equal":
            for r_tok, e_tok in zip(raw_toks[i1:i2], edited_toks[j1:j2]):
                if r_tok != e_tok and _is_useful_term(e_tok) and _is_meaningful_case_change(r_tok, e_tok):
                    key = (r_tok.lower(), e_tok.lower())
                    if key not in seen:
                        seen.add(key)
                        pairs.append((r_tok, e_tok))

    return pairs


def extract_learned_terms(raw_text: str, edited_text: str) -> list[str]:
    """Extract concise replacement terms (1–3 words) from a user's dictation edit."""
    out: list[str] = []
    seen: set[str] = set()
    for _wrong, right in extract_correction_pairs(raw_text, edited_text):
        key = right.lower()
        if key not in seen:
            seen.add(key)
            out.append(right)
    return out


def _parse_dictionary_text(
    raw: str,
) -> tuple[list[str], list[str], list[tuple[str, str]], list[tuple[str, str]]]:
    manual: list[str] = []
    auto: list[str] = []
    manual_rep: list[tuple[str, str]] = []
    auto_rep: list[tuple[str, str]] = []
    section = "manual"  # manual | auto | auto_replace

    seen_manual: set[str] = set()
    seen_auto: set[str] = set()
    seen_m_rep: set[str] = set()
    seen_a_rep: set[str] = set()

    for raw_line in (raw or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            low = line.lower()
            if low.startswith(AUTO_SECTION_HEADER):
                section = "auto"
            elif low.startswith(REPLACE_SECTION_HEADER):
                section = "auto_replace"
            continue

        if "=>" in line:
            left, right = line.split("=>", 1)
            wrong = " ".join(left.split())
            corr = " ".join(right.split())
            if not wrong or not corr:
                continue
            wkey = wrong.lower()
            if section == "auto_replace":
                if wkey not in seen_m_rep and wkey not in seen_a_rep:
                    seen_a_rep.add(wkey)
                    auto_rep.append((wrong, corr))
            else:
                if wkey not in seen_m_rep:
                    seen_m_rep.add(wkey)
                    manual_rep.append((wrong, corr))
                    if wkey in seen_a_rep:
                        auto_rep = [(w, r) for w, r in auto_rep if w.lower() != wkey]
                        seen_a_rep.discard(wkey)
            continue

        term = " ".join(line.split())
        if not term:
            continue
        key = term.lower()
        if section == "auto":
            if key not in seen_manual and key not in seen_auto:
                seen_auto.add(key)
                auto.append(term)
        else:
            if key not in seen_manual:
                seen_manual.add(key)
                manual.append(term)
                if key in seen_auto:
                    auto = [item for item in auto if item.lower() != key]
                    seen_auto.discard(key)

    return manual, auto, manual_rep, auto_rep


def _format_dictionary_text(
    manual: list[str],
    auto: list[str],
    manual_rep: list[tuple[str, str]],
    auto_rep: list[tuple[str, str]],
) -> str:
    lines: list[str] = [_DEFAULT_HEADER.rstrip("\n")]
    if manual:
        lines.extend(manual)
    if manual_rep:
        for wrong, right in manual_rep:
            lines.append(f"{wrong} => {right}")
    if auto:
        lines.append("")
        lines.append(AUTO_SECTION_HEADER)
        lines.extend(auto)
    if auto_rep:
        lines.append("")
        lines.append(REPLACE_SECTION_HEADER)
        for wrong, right in auto_rep:
            lines.append(f"{wrong} => {right}")
    lines.append("")
    return "\n".join(lines)


class PersonalDictionary:
    """File-backed hotword dictionary with auto-promoted `wrong => right` replacements."""

    def __init__(
        self,
        path: Path | None = None,
        stats_path: Path | None = None,
    ) -> None:
        self.path = Path(path) if path is not None else dictionary_path()
        self.stats_path = (
            Path(stats_path)
            if stats_path is not None
            else (self.path.parent / "dictionary_stats.json" if path is not None else dictionary_stats_path())
        )
        self._manual: list[str] = []
        self._auto: list[str] = []
        self._manual_replacements: list[tuple[str, str]] = []
        self._auto_replacements: list[tuple[str, str]] = []
        self._compiled_rules: list[tuple[re.Pattern[str], str]] | None = None
        self._stats: dict[str, dict[str, Any]] = {}
        self.load()

    @property
    def manual_terms(self) -> list[str]:
        return list(self._manual)

    @property
    def auto_terms(self) -> list[str]:
        return list(self._auto)

    @property
    def replacement_rules(self) -> list[tuple[str, str]]:
        return list(self._manual_replacements) + list(self._auto_replacements)

    @property
    def auto_replacements(self) -> list[tuple[str, str]]:
        return list(self._auto_replacements)

    def load(self) -> None:
        self._compiled_rules = None
        if not self.path.exists():
            self._manual = []
            self._auto = []
            self._manual_replacements = []
            self._auto_replacements = []
        else:
            try:
                raw = self.path.read_text(encoding="utf-8")
                (
                    self._manual,
                    self._auto,
                    self._manual_replacements,
                    self._auto_replacements,
                ) = _parse_dictionary_text(raw)
            except OSError:
                self._manual = []
                self._auto = []
                self._manual_replacements = []
                self._auto_replacements = []

        if not self.stats_path.exists():
            self._stats = {}
        else:
            try:
                loaded = json.loads(self.stats_path.read_text(encoding="utf-8"))
                self._stats = loaded if isinstance(loaded, dict) else {}
            except Exception:
                self._stats = {}

    def save(self) -> None:
        atomic_write_text(self.path, self.export_text())

    def _save_stats(self) -> None:
        try:
            atomic_write_text(
                self.stats_path,
                json.dumps(self._stats, ensure_ascii=False, indent=2),
            )
        except OSError:
            pass

    def export_text(self) -> str:
        return _format_dictionary_text(
            self._manual,
            self._auto,
            self._manual_replacements,
            self._auto_replacements,
        )

    def set_from_text(self, raw: str) -> int:
        (
            self._manual,
            self._auto,
            self._manual_replacements,
            self._auto_replacements,
        ) = _parse_dictionary_text(raw)
        if len(self._auto) > MAX_AUTO_ENTRIES:
            self._auto = self._auto[:MAX_AUTO_ENTRIES]
        if len(self._auto_replacements) > MAX_AUTO_REPLACEMENTS:
            self._auto_replacements = self._auto_replacements[:MAX_AUTO_REPLACEMENTS]
        self._compiled_rules = None
        self.save()
        return (
            len(self._manual)
            + len(self._auto)
            + len(self._manual_replacements)
            + len(self._auto_replacements)
        )

    def import_text(self, raw: str, replace: bool = False) -> int:
        new_manual, new_auto, new_m_rep, new_a_rep = _parse_dictionary_text(raw)
        if replace:
            self._manual = new_manual
            self._auto = new_auto[:MAX_AUTO_ENTRIES]
            self._manual_replacements = new_m_rep
            self._auto_replacements = new_a_rep[:MAX_AUTO_REPLACEMENTS]
            self._compiled_rules = None
            self.save()
            return (
                len(self._manual)
                + len(self._auto)
                + len(self._manual_replacements)
                + len(self._auto_replacements)
            )

        seen_manual = {t.lower() for t in self._manual}
        seen_auto = {t.lower() for t in self._auto}
        seen_m_rep = {w.lower() for w, _ in self._manual_replacements}
        seen_a_rep = {w.lower() for w, _ in self._auto_replacements}
        added = 0

        for term in new_manual:
            key = term.lower()
            if key not in seen_manual:
                self._manual.append(term)
                seen_manual.add(key)
                if key in seen_auto:
                    self._auto = [t for t in self._auto if t.lower() != key]
                    seen_auto.discard(key)
                added += 1
        for term in reversed(new_auto):
            key = term.lower()
            if key not in seen_manual and key not in seen_auto:
                self._auto.insert(0, term)
                seen_auto.add(key)
                added += 1
        for wrong, right in new_m_rep:
            wkey = wrong.lower()
            if wkey not in seen_m_rep:
                self._manual_replacements.append((wrong, right))
                seen_m_rep.add(wkey)
                if wkey in seen_a_rep:
                    self._auto_replacements = [(w, r) for w, r in self._auto_replacements if w.lower() != wkey]
                    seen_a_rep.discard(wkey)
                added += 1
        for wrong, right in reversed(new_a_rep):
            wkey = wrong.lower()
            if wkey not in seen_m_rep and wkey not in seen_a_rep:
                self._auto_replacements.insert(0, (wrong, right))
                seen_a_rep.add(wkey)
                added += 1

        if len(self._auto) > MAX_AUTO_ENTRIES:
            self._auto = self._auto[:MAX_AUTO_ENTRIES]
        if len(self._auto_replacements) > MAX_AUTO_REPLACEMENTS:
            self._auto_replacements = self._auto_replacements[:MAX_AUTO_REPLACEMENTS]
        if added:
            self._compiled_rules = None
            self.save()
        return added

    def active_phrases(self, max_phrases: int = MAX_ACTIVE_PHRASES) -> list[str]:
        return (self._manual + self._auto)[: max(0, int(max_phrases))]

    def prompt_string(self, max_phrases: int = MAX_ACTIVE_PHRASES) -> str | None:
        phrases = self.active_phrases(max_phrases=max_phrases)
        return ", ".join(phrases) if phrases else None

    def record_corrections(self, raw_text: str, edited_text: str) -> list[str]:
        added, _promoted = self.record_corrections_with_rules(
            raw_text, edited_text, promote_threshold=0
        )
        return added

    def record_corrections_with_rules(
        self,
        raw_text: str,
        edited_text: str,
        promote_threshold: int = 2,
    ) -> tuple[list[str], list[tuple[str, str]]]:
        pairs = extract_correction_pairs(raw_text, edited_text)
        if not pairs:
            return [], []

        manual_keys = {t.lower() for t in self._manual}
        manual_rep_keys = {w.lower() for w, _ in self._manual_replacements}
        auto_rep_map = {w.lower(): (w, r) for w, r in self._auto_replacements}

        added_terms: list[str] = []
        promoted_rules: list[tuple[str, str]] = []
        dict_changed = False
        stats_changed = False

        for wrong, right in pairs:
            rkey = right.lower()
            if rkey not in manual_keys:
                existing_idx = next((i for i, t in enumerate(self._auto) if t.lower() == rkey), None)
                if not (existing_idx == 0 and self._auto[0] == right):
                    if existing_idx is not None:
                        del self._auto[existing_idx]
                    else:
                        added_terms.append(right)
                    self._auto.insert(0, right)
                    dict_changed = True

            if promote_threshold > 0 and _is_safe_replace_source(wrong):
                wkey = wrong.lower()
                if wkey in manual_rep_keys:
                    continue
                entry = self._stats.get(wkey)
                if isinstance(entry, dict) and str(entry.get("right", "")).lower() == rkey:
                    count = int(entry.get("count", 0)) + 1
                    entry["count"] = count
                    entry["right"] = right
                else:
                    count = 1
                    self._stats[wkey] = {"wrong": wrong, "right": right, "count": count}
                stats_changed = True

                if count >= promote_threshold:
                    if wkey not in auto_rep_map or auto_rep_map[wkey][1] != right:
                        self._auto_replacements = [
                            (w, r) for w, r in self._auto_replacements if w.lower() != wkey
                        ]
                        self._auto_replacements.insert(0, (wrong, right))
                        auto_rep_map[wkey] = (wrong, right)
                        promoted_rules.append((wrong, right))
                        dict_changed = True

        if len(self._auto) > MAX_AUTO_ENTRIES:
            self._auto = self._auto[:MAX_AUTO_ENTRIES]
        if len(self._auto_replacements) > MAX_AUTO_REPLACEMENTS:
            self._auto_replacements = self._auto_replacements[:MAX_AUTO_REPLACEMENTS]
        if promoted_rules:
            self._compiled_rules = None
        if dict_changed:
            self.save()
        if stats_changed:
            self._save_stats()
        return added_terms, promoted_rules

    def _get_compiled_rules(self) -> list[tuple[re.Pattern[str], str]]:
        if self._compiled_rules is None:
            rules = self.replacement_rules
            ordered = sorted(rules, key=lambda pair: len(pair[0]), reverse=True)
            self._compiled_rules = [
                (re.compile(rf"(?<!\w){re.escape(wrong)}(?!\w)", flags=re.IGNORECASE), right)
                for wrong, right in ordered
            ]
        return self._compiled_rules

    def apply_replacements(self, text: str) -> str:
        if not text:
            return text
        compiled = self._get_compiled_rules()
        if not compiled:
            return text
        out = text
        for pattern, right in compiled:

            def _sub(match: re.Match[str], rep: str = right, full: str = out) -> str:
                src = match.group(0)
                if src and src[0].isupper() and rep and rep[0].islower() and rep.islower():
                    before = full[: match.start()].rstrip(" \t")
                    at_sentence_start = not before or before[-1] in ".!?\n"
                    if at_sentence_start:
                        return rep[0].upper() + rep[1:]
                return rep

            out = pattern.sub(_sub, out)
        return out
