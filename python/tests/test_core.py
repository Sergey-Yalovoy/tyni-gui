from __future__ import annotations

import math
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tyni_gui.audio import PipeWireRecorder, compute_rms
from tyni_gui.buffer_controller import BufferState
from tyni_gui.config import AppConfig, HistoryStore
from tyni_gui.insertion.base import InsertionBackend
from tyni_gui.insertion.manager import InsertionManager
from tyni_gui.ws_client import parse_stream_event


class FakeBackend(InsertionBackend):
    def __init__(self, name: str, supports_preedit: bool, ready: bool = True, commit_ok: bool = True) -> None:
        self.name = name
        self.supports_preedit = supports_preedit
        self.ready = ready
        self.commit_ok = commit_ok
        self.preedits: list[str] = []
        self.commits: list[str] = []
        self.ended = 0

    def begin_session(self) -> bool:
        return self.ready

    def update_preedit(self, text: str) -> None:
        self.preedits.append(text)

    def commit_text(self, text: str) -> bool:
        self.commits.append(text)
        return self.commit_ok

    def end_session(self) -> None:
        self.ended += 1


class BufferControllerTests(unittest.TestCase):
    def test_streaming_partial_and_commit(self) -> None:
        buf = BufferState()
        buf.begin_run(0)
        buf.on_partial("Привет")
        self.assertEqual(buf.text, "Привет")
        buf.on_partial("Привет мир")
        self.assertEqual(buf.text, "Привет мир")
        buf.on_commit("Привет, мир.")
        self.assertEqual(buf.text, "Привет, мир.")
        buf.on_partial("Как")
        self.assertEqual(buf.text, "Привет, мир. Как")
        buf.on_commit("Как дела?")
        self.assertEqual(buf.text, "Привет, мир. Как дела?")

    def test_replace_applies_when_clean_and_skips_when_user_edited(self) -> None:
        buf = BufferState()
        buf.begin_run(0)
        buf.on_commit("привет мир")
        res = buf.on_replace("Привет, мир!")
        self.assertIsNotNone(res)
        self.assertEqual(buf.text, "Привет, мир!")

        # New run with manual user edit -> replace must NOT clobber edit
        buf.end_run()
        buf.begin_run(len(buf.text))
        buf.on_commit("вторая фраза")
        buf.apply_user_edit("Привет, мир! ВТОРАЯ ручная правка", len("Привет, мир! ВТОРАЯ ручная правка"))
        res2 = buf.on_replace("Вторая фраза.")
        self.assertIsNone(res2)
        self.assertEqual(buf.text, "Привет, мир! ВТОРАЯ ручная правка")

    def test_resume_dictation_at_cursor(self) -> None:
        buf = BufferState(text="Начало конец.", cursor=len("Начало"))
        buf.begin_run(cursor_pos=6)
        buf.on_commit("середина")
        self.assertEqual(buf.text, "Начало середина конец.")


class ConfigAndHistoryTests(unittest.TestCase):
    def test_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.toml"
            cfg = AppConfig()
            cfg.server.port = 9123
            cfg.server.api_key = "local-token"
            cfg.dictation.default_lang = "en"
            cfg.save(p)

            loaded = AppConfig.load(p)
            self.assertEqual(loaded.server.port, 9123)
            self.assertEqual(loaded.server.normalized_api_key(), "local-token")
            self.assertEqual(loaded.dictation.default_lang, "en")

    def test_history_cap_toggle_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "history.json"
            h = HistoryStore(path=p, enabled=True, limit=30)
            for i in range(35):
                h.add(f"item {i}", lang="ru", mode="popup")
            items = h.list()
            self.assertEqual(len(items), 30)
            self.assertEqual(items[0].text, "item 34")

            h.enabled = False
            h.add("should not save", lang="en", mode="instant")
            self.assertEqual(len(h.list()), 30)

            h.clear()
            self.assertEqual(len(h.list()), 0)
            self.assertFalse(p.exists())


class InsertionManagerTests(unittest.TestCase):
    def test_auto_falls_back_to_clipboard_when_ibus_unavailable(self) -> None:
        ibus = FakeBackend("ibus", supports_preedit=True, ready=False)
        clip = FakeBackend("clipboard", supports_preedit=False, ready=True)
        mgr = InsertionManager(mode="auto", ibus=ibus, clipboard=clip)

        active = mgr.begin_session(prefer_preedit=True)
        self.assertIs(active, clip)
        self.assertTrue(mgr.commit_text("hello"))
        self.assertEqual(clip.commits, ["hello"])
        mgr.end_session()
        self.assertEqual(clip.ended, 1)

    def test_commit_falls_back_if_ibus_commit_fails(self) -> None:
        ibus = FakeBackend("ibus", supports_preedit=True, ready=True, commit_ok=False)
        clip = FakeBackend("clipboard", supports_preedit=False, ready=True)
        mgr = InsertionManager(mode="auto", ibus=ibus, clipboard=clip)

        active = mgr.begin_session(prefer_preedit=True)
        self.assertIs(active, ibus)
        self.assertTrue(mgr.commit_text("fallback text"))
        self.assertEqual(clip.commits, ["fallback text"])


class ProtocolAndAudioTests(unittest.TestCase):
    def test_parse_stream_event(self) -> None:
        ev = parse_stream_event('{"type":"partial","text":"hello"}')
        self.assertEqual(ev, {"type": "partial", "text": "hello"})
        self.assertIsNone(parse_stream_event("not json"))
        self.assertIsNone(parse_stream_event('{"missing_type":1}'))

    def test_ws_client_ignores_stale_connection_signals(self) -> None:
        from tyni_gui.ws_client import DaemonWsClient

        events: list[dict] = []
        errors: list[str] = []
        closed: list[bool] = []
        client = DaemonWsClient(
            url="ws://127.0.0.1:8765/ws/stream",
            on_event=events.append,
            on_error=errors.append,
            on_closed=lambda: closed.append(True),
        )
        old_conn = object()
        new_conn = object()
        client._conn = new_conn  # type: ignore[assignment]

        client._on_ws_closed(old_conn)  # type: ignore[arg-type]
        client._on_ws_error(old_conn, "boom")  # type: ignore[arg-type]
        client._on_message(old_conn, None, None)  # type: ignore[arg-type]

        self.assertIs(client._conn, new_conn)
        self.assertEqual(events, [])
        self.assertEqual(errors, [])
        self.assertEqual(closed, [])

        client._on_ws_closed(new_conn)  # type: ignore[arg-type]
        self.assertIsNone(client._conn)
        self.assertEqual(closed, [True])

    def test_compute_rms(self) -> None:
        samples = [0.5] * 100
        raw = struct.pack(f"<{len(samples)}f", *samples)
        self.assertAlmostEqual(compute_rms(raw), 0.5, places=4)
        self.assertEqual(compute_rms(b""), 0.0)

    def test_pipewire_recorder_stop_is_nonblocking_and_isolated_on_restart(self) -> None:
        chunks: list[bytes] = []
        errors: list[str] = []
        scheduled: list[tuple] = []

        def _fake_idle_add(fn, *args):
            scheduled.append((fn, args))
            return 1

        # Child ignores SIGTERM so stop() would block >1s if reaping were synchronous.
        cmd_ignore_term = [
            sys.executable,
            "-u",
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(10)",
        ]

        rec = PipeWireRecorder(on_chunk=lambda c, _r: chunks.append(c), on_error=errors.append)
        with (
            mock.patch("tyni_gui.audio.build_capture_cmd", return_value=cmd_ignore_term),
            mock.patch("tyni_gui.audio.GLib.idle_add", side_effect=_fake_idle_add),
        ):
            rec.start()
            old_proc = rec._proc
            old_stop_ev = rec._stop_event
            self.assertIsNotNone(old_proc)

            t0 = time.monotonic()
            rec.stop()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.35, f"stop() blocked for {elapsed:.3f}s")
            self.assertTrue(old_stop_ev.is_set())

            # Rapid restart gets a brand-new stop event; the old event stays set.
            rec.start()
            new_stop_ev = rec._stop_event
            self.assertIsNot(new_stop_ev, old_stop_ev)
            self.assertTrue(old_stop_ev.is_set())
            self.assertFalse(new_stop_ev.is_set())

            # Simulate a late chunk callback queued by the previous run.
            rec._emit_chunk(b"\x00" * 16, 0.0, old_stop_ev)
            self.assertEqual(chunks, [])

            rec.stop()

        # Wait briefly for the background reaper to SIGKILL both processes.
        assert old_proc is not None
        deadline = time.monotonic() + 3.0
        while old_proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNotNone(old_proc.poll(), "background reaper did not terminate stubborn child")
        self.assertEqual(errors, [])

    def test_main_defaults_gsk_renderer_to_gl_and_preserves_override(self) -> None:
        python_root = str(Path(__file__).resolve().parents[1])
        base_env = dict(os.environ)
        base_env["PYTHONPATH"] = f"{python_root}:{base_env['PYTHONPATH']}" if base_env.get("PYTHONPATH") else python_root

        env_unset = dict(base_env)
        env_unset.pop("GSK_RENDERER", None)
        res_default = subprocess.run(
            [sys.executable, "-c", "import os, tyni_gui.__main__; print(os.environ.get('GSK_RENDERER', ''))"],
            env=env_unset,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(res_default.stdout.strip(), "gl")

        env_custom = dict(base_env)
        env_custom["GSK_RENDERER"] = "cairo"
        res_custom = subprocess.run(
            [sys.executable, "-c", "import os, tyni_gui.__main__; print(os.environ.get('GSK_RENDERER', ''))"],
            env=env_custom,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(res_custom.stdout.strip(), "cairo")


if __name__ == "__main__":
    unittest.main()
