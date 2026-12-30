from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class BufferState:
    """Pure state machine for popup dictation text buffer.

    Tracks the active streaming segment (`seg_start`..`seg_end`) and the
    current dictation run (`run_start`..`seg_end`). If the user manually edits
    text inside the run, `run_dirty` flips to True so a late `replace`
    second-pass event never clobbers the user's manual edits.
    """

    text: str = ""
    cursor: int = 0
    seg_start: int = 0
    seg_end: int = 0
    run_start: int = 0
    run_active: bool = False
    run_dirty: bool = False
    has_committed_in_run: bool = False
    _run_prefix: str = ""
    _run_suffix: str = ""
    _asr_committed: list[str] = field(default_factory=list)
    _asr_partial: str = ""

    @property
    def current_run_text(self) -> str:
        if self.run_active:
            return self.text[self.run_start : self.seg_end].strip()
        return self.text.strip()

    @property
    def raw_baseline_text(self) -> str:
        parts = list(self._asr_committed)
        if self._asr_partial:
            parts.append(self._asr_partial)
        asr = " ".join(parts).strip()
        out = self._run_prefix
        if asr:
            if out and not out[-1].isspace() and out[-1] not in "([{\"'«" and asr[0] not in ".,!?;:)]}\"'»":
                out += " "
            out += asr
        return out + self._run_suffix

    def begin_run(self, cursor_pos: int | None = None) -> None:
        if cursor_pos is not None:
            pos = max(0, min(len(self.text), cursor_pos))
        else:
            pos = max(0, min(len(self.text), self.cursor))
        self.run_start = pos
        self.seg_start = pos
        self.seg_end = pos
        self.cursor = pos
        self.run_active = True
        self.run_dirty = False
        self.has_committed_in_run = False
        self._run_prefix = self.text[:pos]
        self._run_suffix = self.text[pos:]
        self._asr_committed = []
        self._asr_partial = ""

    def _replace_range(self, start: int, end: int, replacement: str) -> None:
        start = max(0, min(len(self.text), start))
        end = max(start, min(len(self.text), end))
        self.text = self.text[:start] + replacement + self.text[end:]
        new_end = start + len(replacement)
        self.seg_end = new_end
        self.cursor = new_end

    def _prefix_space_needed(self, insert_at: int, incoming: str) -> bool:
        if not incoming or insert_at <= 0:
            return False
        prev_char = self.text[insert_at - 1]
        if prev_char.isspace() or prev_char in "([{\"'«":
            return False
        if incoming[0].isspace() or incoming[0] in ".,!?;:)]}\"'»":
            return False
        return True

    def on_partial(self, partial_text: str) -> tuple[int, int, str]:
        if not self.run_active:
            self.begin_run()
        incoming = partial_text.strip()
        self._asr_partial = incoming
        if self._prefix_space_needed(self.seg_start, incoming):
            incoming = " " + incoming
        old_start, old_end = self.seg_start, self.seg_end
        self._replace_range(old_start, old_end, incoming)
        return (old_start, old_end, incoming)

    def on_commit(self, commit_text: str) -> tuple[int, int, str]:
        if not self.run_active:
            self.begin_run()
        incoming = commit_text.strip()
        self._asr_partial = ""
        if not incoming:
            return (self.seg_start, self.seg_end, "")
        self._asr_committed.append(incoming)
        if self._prefix_space_needed(self.seg_start, incoming):
            incoming = " " + incoming
        old_start, old_end = self.seg_start, self.seg_end
        self._replace_range(old_start, old_end, incoming)
        self.seg_start = self.seg_end
        self.has_committed_in_run = True
        return (old_start, old_end, incoming)

    def on_replace(self, replace_text: str) -> tuple[int, int, str] | None:
        """Apply full-context / tinypar replacement only if the user hasn't edited the run."""
        if not self.run_active:
            return None
        incoming = replace_text.strip()
        if self.run_dirty:
            # Preserve user edits; only clear untouched streaming tail if any.
            return None
        self._asr_partial = ""
        self._asr_committed = [incoming] if incoming else []
        start = self.run_start
        end = self.seg_end
        if self._prefix_space_needed(start, incoming):
            incoming = " " + incoming
        self._replace_range(start, end, incoming)
        self.seg_start = self.seg_end
        return (start, end, incoming)

    def end_run(self) -> None:
        self.seg_start = self.seg_end
        self.run_active = False

    def apply_user_edit(self, new_text: str, new_cursor: int | None = None) -> None:
        """Sync buffer state after a manual user edit."""
        if new_text == self.text:
            if new_cursor is not None:
                self.cursor = max(0, min(len(self.text), new_cursor))
            return
        self.text = new_text
        self.run_dirty = True
        if new_cursor is not None:
            pos = max(0, min(len(self.text), new_cursor))
            self.cursor = pos
            if not self.run_active:
                self.seg_start = pos
                self.seg_end = pos
                self.run_start = pos
        else:
            self.cursor = min(self.cursor, len(self.text))

    def set_programmatic_text(self, new_text: str, cursor: int | None = None) -> None:
        """Replace buffer text programmatically (e.g. LLM polish) and reset baseline."""
        self.text = new_text
        pos = max(0, min(len(new_text), cursor if cursor is not None else len(new_text)))
        self.cursor = pos
        self.seg_start = pos
        self.seg_end = pos
        self.run_start = pos
        self.run_active = False
        self.run_dirty = False
        self._run_prefix = ""
        self._run_suffix = ""
        self._asr_committed = [new_text] if new_text else []
        self._asr_partial = ""
