from __future__ import annotations

import logging
import shutil
import subprocess

from .base import InsertionBackend

log = logging.getLogger(__name__)


def copy_to_clipboard(text: str) -> bool:
    """Copy UTF-8 text to clipboard using wl-copy (Wayland) or xclip (X11)."""
    if not text:
        return False
    if shutil.which("wl-copy"):
        try:
            subprocess.run(["wl-copy", "--"], input=text.encode("utf-8"), check=True, timeout=3)
            return True
        except Exception as exc:
            log.warning("wl-copy failed: %s", exc)
    if shutil.which("xclip"):
        try:
            subprocess.run(
                ["xclip", "-selection", "clipboard"],
                input=text.encode("utf-8"),
                check=True,
                timeout=3,
            )
            return True
        except Exception as exc:
            log.warning("xclip failed: %s", exc)
    return False


def send_notification(title: str, body: str) -> None:
    if not shutil.which("notify-send"):
        return
    try:
        subprocess.Popen(
            ["notify-send", "-a", "tyni-gui", "-i", "audio-input-microphone-symbolic", title, body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


class ClipboardBackend(InsertionBackend):
    name = "clipboard"
    supports_preedit = False

    def __init__(self, notify: bool = True) -> None:
        self._notify = notify

    def begin_session(self) -> bool:
        return bool(shutil.which("wl-copy") or shutil.which("xclip"))

    def update_preedit(self, text: str) -> None:
        # Clipboard backend cannot render inline preedit text.
        return

    def commit_text(self, text: str) -> bool:
        ok = copy_to_clipboard(text)
        if ok and self._notify:
            preview = text.strip().replace("\n", " ")
            if len(preview) > 80:
                preview = preview[:77] + "..."
            send_notification("Скопировано в буфер", preview or "Текст готов к вставке (Ctrl+V)")
        return ok

    def end_session(self) -> None:
        return
