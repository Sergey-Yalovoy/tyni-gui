from __future__ import annotations

import argparse
import logging
from logging.handlers import RotatingFileHandler
import os
import sys
import threading
import traceback

# Default to OpenGL GSK renderer on Wayland before Gtk initializes to avoid
# Vulkan/RADV dmabuf/syncobj descriptor leaks and popup surface hangs in GTK 4.22.
os.environ.setdefault("GSK_RENDERER", "gl")

from .app import TyniApp
from .config import data_dir

log = logging.getLogger("tyni_gui")


def _configure_logging(debug: bool) -> None:
    fmt = logging.Formatter("%(asctime)s %(name)s %(levelname)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    # Remove any pre-existing handlers to avoid duplicate records.
    for handler in list(root.handlers):
        root.removeHandler(handler)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(fmt)
    root.addHandler(stream_handler)

    try:
        log_dir = data_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_dir / "tyni-gui.log",
            maxBytes=512 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)
    except OSError:
        pass


def _start_mainloop_watchdog(
    main_tid: int,
    stop_ev: threading.Event,
    interval_secs: float = 5.0,
    stall_secs: float = 3.0,
) -> threading.Thread:
    def _watch() -> None:
        from gi.repository import GLib

        while not stop_ev.wait(timeout=interval_secs):
            ping = threading.Event()
            GLib.idle_add(lambda: (ping.set(), GLib.SOURCE_REMOVE)[1])
            if not ping.wait(timeout=stall_secs) and not stop_ev.is_set():
                frame = sys._current_frames().get(main_tid)
                stack = "".join(traceback.format_stack(frame)) if frame is not None else "(no frame)"
                log.warning(
                    "GLib main loop stalled for >%.1fs; main thread stack:\n%s",
                    stall_secs,
                    stack,
                )
                # Wait until the stall clears or shutdown begins before probing again.
                while not ping.wait(timeout=1.0):
                    if stop_ev.is_set():
                        return

    thread = threading.Thread(target=_watch, name="glib-watchdog", daemon=True)
    thread.start()
    return thread


def main() -> int:
    parser = argparse.ArgumentParser(prog="tyni-gui", description="GTK4 tray & dictation UI for tinyasr")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    parser.add_argument(
        "--self-check",
        type=float,
        default=None,
        metavar="SECS",
        help="Initialize app, run for SECS seconds, and exit cleanly",
    )
    args = parser.parse_args()

    _configure_logging(args.debug)
    log.info(
        "starting tyni-gui (pid=%d, GSK_RENDERER=%s, XDG_SESSION_TYPE=%s)",
        os.getpid(),
        os.environ.get("GSK_RENDERER", ""),
        os.environ.get("XDG_SESSION_TYPE", ""),
    )

    app = TyniApp(self_check_secs=args.self_check)
    stop_ev = threading.Event()
    watchdog: threading.Thread | None = None
    if args.self_check is None:
        watchdog = _start_mainloop_watchdog(threading.get_ident(), stop_ev)
    try:
        return app.run(None)
    finally:
        stop_ev.set()
        if watchdog is not None:
            watchdog.join(timeout=0.5)


if __name__ == "__main__":
    sys.exit(main())
