from __future__ import annotations

from abc import ABC, abstractmethod


class InsertionBackend(ABC):
    """Abstract interface for inserting dictated text into active desktop windows."""

    name: str = "base"
    supports_preedit: bool = False

    @abstractmethod
    def begin_session(self) -> bool:
        """Prepare the backend for a dictation session. Returns True if ready."""

    @abstractmethod
    def update_preedit(self, text: str) -> None:
        """Display transient live text at cursor (no-op if not supported)."""

    @abstractmethod
    def commit_text(self, text: str) -> bool:
        """Commit finalized text. Returns True on success."""

    @abstractmethod
    def end_session(self) -> None:
        """Clean up state and restore any previous desktop input source."""
