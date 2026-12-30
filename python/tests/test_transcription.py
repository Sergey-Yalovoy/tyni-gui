from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tyni_gui.config import format_display_path
from tyni_gui.hotkeys import PortalGlobalShortcuts
from tyni_gui.transcription_queue import (
    TranscriptionQueue,
    default_export_filename,
    export_batch,
    export_item,
    parse_sse_data_line,
    resolve_batch_export_paths,
    stream_transcribe_file,
)


class TranscriptionQueueTests(unittest.TestCase):
    def test_add_dedup_and_skip_directories(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            f1 = d / "a.wav"
            f2 = d / "b.mp3"
            f1.write_bytes(b"")
            f2.write_bytes(b"")

            q = TranscriptionQueue()
            added = q.add_files([d, f1, f1, str(f2)])
            self.assertEqual(len(added), 2)
            self.assertEqual([i.path.name for i in q.items()], ["a.wav", "b.mp3"])
            self.assertEqual(len(q.add_files([f1])), 0)

    def test_status_transitions_and_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f1 = Path(td) / "clip.ogg"
            f2 = Path(td) / "clip2.ogg"
            f1.write_bytes(b"")
            f2.write_bytes(b"")

            q = TranscriptionQueue()
            item1, item2 = q.add_files([f1, f2])
            self.assertIs(q.next_pending(), item1)

            q.mark_decoding(item1.item_id)
            self.assertEqual(item1.status, "decoding")

            q.mark_progress(item1.item_id, 1.4, lang="ru", duration=12.5)
            self.assertEqual(item1.status, "running")
            self.assertEqual(item1.progress, 1.0)
            self.assertEqual(item1.detected_lang, "ru")
            self.assertEqual(item1.duration, 12.5)

            q.mark_progress(item1.item_id, -0.2)
            self.assertEqual(item1.progress, 0.0)

            q.mark_done(item1.item_id, "1\n00:00:00,000 --> 00:00:01,000\nHi\n", text="Hi", lang="en", duration=1.0, fmt="srt")
            self.assertEqual(item1.status, "done")
            self.assertEqual(item1.progress, 1.0)
            self.assertEqual(item1.output_format, "srt")
            self.assertEqual(len(q.completed_items()), 1)

            q.mark_error(item2.item_id, "boom")
            self.assertEqual(item2.status, "error")
            self.assertEqual(item2.error, "boom")

            q.mark_cancelled(item2.item_id)
            self.assertEqual(item2.status, "cancelled")
            self.assertEqual(item2.error, "")

            q.reset_to_pending(item2.item_id)
            self.assertEqual(item2.status, "pending")
            self.assertIs(q.next_pending(), item2)

            self.assertEqual(q.clear_completed(), 1)
            self.assertEqual([i.item_id for i in q.items()], [item2.item_id])

            q.mark_decoding(item2.item_id)
            self.assertEqual(q.clear_all(include_running=False), 0)
            self.assertEqual(q.clear_all(include_running=True), 1)
            self.assertEqual(q.items(), [])


class TranscriptionExportTests(unittest.TestCase):
    def test_default_export_filenames(self) -> None:
        src = Path("/tmp/meeting.mp4")
        self.assertEqual(default_export_filename(src, "txt"), "meeting.txt")
        self.assertEqual(default_export_filename(src, "srt"), "meeting.srt")
        self.assertEqual(default_export_filename(src, "vtt"), "meeting.vtt")
        self.assertEqual(default_export_filename(src, "json"), "meeting.json")

    def test_batch_export_disambiguates_duplicate_stems(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            f1 = d / "dir1" / "rec.wav"
            f2 = d / "dir2" / "rec.mp3"
            f1.parent.mkdir()
            f2.parent.mkdir()
            f1.write_bytes(b"")
            f2.write_bytes(b"")

            q = TranscriptionQueue()
            i1, i2 = q.add_files([f1, f2])
            q.mark_done(i1.item_id, "first", fmt="txt")
            q.mark_done(i2.item_id, "second", fmt="txt")

            out_dir = d / "out"
            pairs = resolve_batch_export_paths(q.items(), out_dir)
            self.assertEqual([p.name for _, p in pairs], ["rec.txt", "rec_2.txt"])

            written = export_batch(q.items(), out_dir)
            self.assertEqual([p.name for p in written], ["rec.txt", "rec_2.txt"])
            self.assertEqual(written[0].read_text(encoding="utf-8"), "first")
            self.assertEqual(written[1].read_text(encoding="utf-8"), "second")

            single = export_item(i1, out_dir / "nested" / "custom.txt")
            self.assertEqual(single.read_text(encoding="utf-8"), "first")


class SseParserTests(unittest.TestCase):
    def test_parse_sse_data_line(self) -> None:
        self.assertEqual(
            parse_sse_data_line('data: {"type":"progress","fraction":0.5}'),
            {"type": "progress", "fraction": 0.5},
        )
        self.assertIsNone(parse_sse_data_line(""))
        self.assertIsNone(parse_sse_data_line(": ping"))
        self.assertIsNone(parse_sse_data_line("event: message"))
        self.assertIsNone(parse_sse_data_line("data: not-json"))
        self.assertIsNone(parse_sse_data_line('data: ["array"]'))

    def test_stream_transcribe_preserves_utf8_cyrillic_x_byte_0x85(self) -> None:
        # Cyrillic 'х' encodes as 0xD1 0x85 in UTF-8; Latin-1 turns 0x85 into U+0085 (NEL), splitting JSON lines.
        payload = {
            "type": "result",
            "lang": "ru",
            "duration": 2.0,
            "format": "text",
            "content": "Хорошо, выход на крыльцо",
            "text": "Хорошо, выход на крыльцо",
        }
        sse_lines = [
            b'data: {"type":"decoding"}',
            b"",
            ("data: " + json.dumps(payload, ensure_ascii=False)).encode("utf-8"),
            b"",
        ]
        self.assertIn(b"\xd1\x85", sse_lines[2])

        class FakeResponse:
            status_code = 200
            encoding: str | None = "ISO-8859-1"
            text = ""
            saw_decode_unicode: bool | None = None

            def iter_lines(self, decode_unicode: bool = False):
                self.saw_decode_unicode = decode_unicode
                if decode_unicode:
                    for raw in sse_lines:
                        yield from raw.decode(self.encoding or "ISO-8859-1").splitlines()
                else:
                    yield from sse_lines

            def close(self) -> None:
                pass

        fake_resp = FakeResponse()
        events: list[dict] = []
        with tempfile.TemporaryDirectory() as td:
            sample = Path(td) / "test.ogg"
            sample.write_bytes(b"OggS")
            with mock.patch("requests.post", return_value=fake_resp):
                res = stream_transcribe_file(
                    base_url="http://127.0.0.1:8765",
                    api_key=None,
                    file_path=sample,
                    lang="ru",
                    fmt="txt",
                    prompt=None,
                    on_event=events.append,
                    cancel_event=threading.Event(),
                )

        self.assertEqual(fake_resp.encoding, "utf-8")
        self.assertFalse(fake_resp.saw_decode_unicode)
        self.assertEqual(res["text"], "Хорошо, выход на крыльцо")
        self.assertEqual(len(events), 2)

    def test_format_display_path(self) -> None:
        home = Path.home()
        self.assertEqual(format_display_path(home), "~")
        self.assertEqual(format_display_path(home / "a" / "b.ogg"), "~/a/b.ogg")
        self.assertEqual(format_display_path("/tmp/other.ogg"), "/tmp/other.ogg")


class PortalRegistryTests(unittest.TestCase):
    def test_registers_host_app_id_before_create_session(self) -> None:
        calls: list[tuple[str, str, tuple]] = []

        class FakeVariant:
            def __init__(self, value):
                self._value = value

            def unpack(self):
                return self._value

        class FakeConn:
            def signal_subscribe(self, *_args):
                return len(calls) + 1

            def call_sync(self, dest, path, iface, method, params, *_args):
                calls.append((iface, method, params.unpack()))
                return FakeVariant(("/org/freedesktop/portal/desktop/request/1",))

        class FakeProxy:
            def call_sync(self, method, params, *_args):
                calls.append((PortalGlobalShortcuts.PORTAL_IFACE, method, params.unpack()))
                return FakeVariant(("/org/freedesktop/portal/desktop/request/2",))

        with (
            mock.patch(
                "tyni_gui.hotkeys.Gio.dbus_address_get_for_bus_sync",
                return_value="unix:path=/tmp/fake-bus",
            ),
            mock.patch(
                "tyni_gui.hotkeys.Gio.DBusConnection.new_for_address_sync",
                return_value=FakeConn(),
            ),
            mock.patch("tyni_gui.hotkeys.Gio.DBusProxy.new_sync", return_value=FakeProxy()),
        ):
            portal = PortalGlobalShortcuts(on_activated=lambda _s: None, on_deactivated=lambda _s: None)
            portal.start()
            self.assertTrue(portal._private_conn)

        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "org.freedesktop.host.portal.Registry")
        self.assertEqual(calls[0][1], "Register")
        self.assertEqual(calls[0][2][0], "io.github.tyni_gui")
        self.assertEqual(calls[1][0], "org.freedesktop.portal.GlobalShortcuts")
        self.assertEqual(calls[1][1], "CreateSession")


if __name__ == "__main__":
    unittest.main()
