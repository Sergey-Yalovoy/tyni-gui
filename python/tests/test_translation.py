from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tyni_gui.config import AppConfig
from tyni_gui.subtitles_model import SubtitlesTranscript
from tyni_gui.transcription_queue import TranscriptionQueue
from tyni_gui.translation import (
    ArgosTranslationClient,
    detect_text_lang_heuristic,
    translate_formatted_output,
    translate_srt,
    translate_txt,
    translate_verbose_json,
    translate_vtt,
)


def _fake_translate_batch(texts: list[str]) -> list[str]:
    return [f"RU:{t}" for t in texts]


class LangHeuristicTests(unittest.TestCase):
    def test_detects_en_ru_uk_and_fallback(self) -> None:
        self.assertEqual(detect_text_lang_heuristic("Hello world from Linux"), "en")
        self.assertEqual(detect_text_lang_heuristic("Привет, мир!"), "ru")
        self.assertEqual(detect_text_lang_heuristic("Привіт, світе! Як справи?"), "uk")
        self.assertEqual(
            detect_text_lang_heuristic("Привіт, світе", exclude_langs=["uk"]),
            "ru",
        )
        self.assertEqual(detect_text_lang_heuristic("12345 !!!", fallback="en"), "en")


class FormatTranslationTests(unittest.TestCase):
    def test_translate_srt_modes(self) -> None:
        srt = (
            "1\n00:00:00,100 --> 00:00:01,500\nHello world.\n\n"
            "2\n00:00:02,000 --> 00:00:03,200\nSecond line.\n"
        )
        out_only = translate_srt(srt, _fake_translate_batch, mode="translated_only")
        self.assertIn("1\n00:00:00,100 --> 00:00:01,500\nRU:Hello world.\n", out_only)
        self.assertIn("2\n00:00:02,000 --> 00:00:03,200\nRU:Second line.\n", out_only)

        out_both = translate_srt(srt, _fake_translate_batch, mode="both")
        self.assertIn("1\n00:00:00,100 --> 00:00:01,500\nHello world.\nRU:Hello world.\n", out_both)

    def test_translate_vtt_modes(self) -> None:
        vtt = "WEBVTT\n\n00:00:00.100 --> 00:00:01.000\nHi there.\n"
        out = translate_vtt(vtt, _fake_translate_batch, mode="both")
        self.assertTrue(out.startswith("WEBVTT\n\n"))
        self.assertIn("00:00:00.100 --> 00:00:01.000\nHi there.\nRU:Hi there.\n", out)

    def test_translate_txt_preserves_blank_lines(self) -> None:
        txt = "Line one\n\nLine two"
        out_only = translate_txt(txt, _fake_translate_batch, mode="translated_only")
        self.assertEqual(out_only, "RU:Line one\n\nRU:Line two")

        out_both = translate_txt(txt, _fake_translate_batch, mode="both")
        self.assertEqual(out_both, "Line one\n↳ RU:Line one\n\nLine two\n↳ RU:Line two")

    def test_translate_verbose_json(self) -> None:
        raw = json.dumps(
            {
                "task": "transcribe",
                "language": "en",
                "duration": 1.2,
                "text": "Hello world.",
                "words": [{"word": "Hello", "start": 0.0, "end": 0.5}],
            }
        )
        out = translate_verbose_json(raw, _fake_translate_batch, target_lang="ru")
        data = json.loads(out)
        self.assertEqual(data["text"], "Hello world.")
        self.assertEqual(data["translated_text"], "RU:Hello world.")
        self.assertEqual(data["translated_lang"], "ru")
        self.assertEqual(len(data["words"]), 1)

    def test_translate_formatted_output_off_noop(self) -> None:
        raw = "Original text"
        self.assertEqual(
            translate_formatted_output("txt", raw, _fake_translate_batch, mode="off"),
            raw,
        )


class SubtitlesTranslationModelTests(unittest.TestCase):
    def test_display_modes_and_exports(self) -> None:
        tr = SubtitlesTranscript()
        tr.reset(now=0.0)

        c1 = tr.on_commit("system", "Good morning", speaker="Система", words=[{"start": 0.0, "end": 1.0}])
        c2 = tr.on_commit("system", "How are you?", speaker="Система", words=[{"start": 1.2, "end": 2.4}])
        assert c1 is not None and c2 is not None
        self.assertNotEqual(c1.cue_id, c2.cue_id)
        self.assertTrue(tr.set_translation(c1.cue_id, "Доброе утро"))
        self.assertTrue(tr.set_translation(c2.cue_id, "Как дела?"))
        self.assertFalse(tr.set_translation(9999, "nope"))

        self.assertEqual(
            tr.render_all_lines(show_speakers=False, display_mode="off").splitlines(),
            ["Good morning", "How are you?"],
        )
        self.assertEqual(
            tr.render_all_lines(show_speakers=False, display_mode="translated_only").splitlines(),
            ["Доброе утро", "Как дела?"],
        )
        self.assertEqual(
            tr.render_all_lines(show_speakers=False, display_mode="both").splitlines(),
            ["Good morning", "↳ Доброе утро", "How are you?", "↳ Как дела?"],
        )

        txt_both = tr.format_export(style="cues", include_speakers=True, display_mode="both")
        self.assertIn("[Система] Good morning\n↳ Доброе утро", txt_both)

        srt_both = tr.format_srt(show_speakers=False, display_mode="both")
        self.assertIn("1\n00:00:00,000 --> 00:00:01,000\nGood morning\nДоброе утро\n", srt_both)

        srt_only = tr.format_srt(show_speakers=False, display_mode="translated_only")
        self.assertIn("1\n00:00:00,000 --> 00:00:01,000\nДоброе утро\n", srt_only)


class TranslationConfigAndQueueTests(unittest.TestCase):
    def test_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.toml"
            cfg = AppConfig()
            cfg.translation.display_mode = "both"
            cfg.translation.target_lang = "uk"
            cfg.translation.compute_type = "auto"
            cfg.save(p)

            loaded = AppConfig.load(p)
            self.assertEqual(loaded.translation.display_mode, "both")
            self.assertEqual(loaded.translation.target_lang, "uk")
            self.assertEqual(loaded.translation.compute_type, "auto")
            self.assertTrue(loaded.translation.is_enabled)

    def test_queue_mark_translating(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "a.wav"
            f.write_bytes(b"")
            q = TranscriptionQueue()
            (item,) = q.add_files([f])
            q.mark_translating(item.item_id)
            self.assertEqual(item.status, "translating")
            self.assertAlmostEqual(item.progress, 0.98, places=2)
            # Active translating item is preserved by clear_all(include_running=False)
            self.assertEqual(q.clear_all(include_running=False), 0)


class WorkerProtocolTests(unittest.TestCase):
    def test_client_json_lines_with_fake_worker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            venv_bin = d / "venv" / "bin"
            venv_bin.mkdir(parents=True)
            py_link = venv_bin / "python"
            py_link.symlink_to(sys.executable)

            fake_mod = d / "fake_worker.py"
            fake_mod.write_text(
                "\n".join(
                    [
                        "import json, sys",
                        "for line in sys.stdin:",
                        "    req = json.loads(line)",
                        "    cmd = req.get('cmd')",
                        "    rid = req.get('id')",
                        "    if cmd == 'ping':",
                        "        resp = {'id': rid, 'ok': True, 'installed_pairs': [['en', 'ru']]}",
                        "    elif cmd == 'translate':",
                        "        resp = {'id': rid, 'ok': True, 'text': f\"{req['from']}->{req['to']}:{req['text']}\"}",
                        "    elif cmd == 'translate_batch':",
                        "        resp = {'id': rid, 'ok': True, 'texts': [f\"B:{t}\" for t in req['texts']]}",
                        "    elif cmd == 'quit':",
                        "        print(json.dumps({'id': rid, 'ok': True}), flush=True)",
                        "        break",
                        "    else:",
                        "        resp = {'id': rid, 'ok': False, 'error': 'bad'}",
                        "    print(json.dumps(resp), flush=True)",
                    ]
                ),
                encoding="utf-8",
            )

            # Put fake_worker importable via a shim using sys.path in python_root
            client = ArgosTranslationClient(
                packages_dir=d / "models",
                venv_dir=d / "venv",
                worker_module="fake_worker",
            )
            # Inject fake_worker dir into env by temporarily prepending sys.path? No, patch subprocess env.
            import os

            old_pp = os.environ.get("PYTHONPATH")
            os.environ["PYTHONPATH"] = f"{d}:{old_pp}" if old_pp else str(d)
            try:
                st = client.status()
                self.assertTrue(st["available"])
                self.assertEqual(st["installed_pairs"], [["en", "ru"]])
                self.assertEqual(client.translate("Hello", "auto", "ru"), "en->ru:Hello")
                self.assertEqual(client.translate("Привет", "ru", "ru"), "Привет")
                self.assertEqual(client.translate_batch(["One", "Two"], "en", "ru"), ["B:One", "B:Two"])
            finally:
                client.close()
                if old_pp is None:
                    os.environ.pop("PYTHONPATH", None)
                else:
                    os.environ["PYTHONPATH"] = old_pp


if __name__ == "__main__":
    unittest.main()
