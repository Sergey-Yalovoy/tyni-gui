from __future__ import annotations

import logging

from .base import InsertionBackend
from .clipboard import ClipboardBackend
from .ibus_backend import IBusBackend

log = logging.getLogger(__name__)


class InsertionManager:
    """Selects and manages the active insertion backend with graceful fallback."""

    def __init__(
        self,
        mode: str = "auto",
        ibus: InsertionBackend | None = None,
        clipboard: InsertionBackend | None = None,
    ) -> None:
        self.mode = mode
        self._ibus = ibus or IBusBackend()
        self._clipboard = clipboard or ClipboardBackend()
        self._active: InsertionBackend | None = None

    def reset_backoff(self) -> None:
        reset_fn = getattr(self._ibus, "reset_backoff", None)
        if callable(reset_fn):
            reset_fn()

    def begin_session(self, prefer_preedit: bool = True) -> InsertionBackend:
        if self.mode == "clipboard":
            self._clipboard.begin_session()
            self._active = self._clipboard
            return self._active

        if self.mode == "ibus":
            if self._ibus.begin_session():
                self._active = self._ibus
                return self._active
            log.warning("IBus backend requested but unavailable; falling back to clipboard")
            self._clipboard.begin_session()
            self._active = self._clipboard
            return self._active

        # mode == "auto"
        if prefer_preedit and self._ibus.begin_session():
            self._active = self._ibus
            return self._active

        self._clipboard.begin_session()
        self._active = self._clipboard
        return self._active

    def update_preedit(self, text: str) -> None:
        if self._active is not None:
            self._active.update_preedit(text)

    def commit_text(self, text: str) -> bool:
        if not text:
            return False
        if self._active is not None and self._active.commit_text(text):
            return True
        if self._active is not self._clipboard:
            log.info("primary insertion failed; falling back to clipboard")
            return self._clipboard.commit_text(text)
        return False

    def insert_once(self, text: str) -> bool:
        """Used after closing the popup: try IBus commit, else clipboard."""
        if not text.strip():
            return False
        backend = self.begin_session(prefer_preedit=True)
        try:
            return self.commit_text(text)
        finally:
            if backend is not None:
                self.end_session()

    def end_session(self) -> None:
        if self._active is not None:
            self._active.end_session()
            self._active = None
