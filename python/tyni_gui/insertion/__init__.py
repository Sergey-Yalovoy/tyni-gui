"""Pluggable text insertion backends."""

from .base import InsertionBackend
from .clipboard import ClipboardBackend
from .ibus_backend import IBusBackend
from .manager import InsertionManager

__all__ = [
    "ClipboardBackend",
    "IBusBackend",
    "InsertionBackend",
    "InsertionManager",
]
