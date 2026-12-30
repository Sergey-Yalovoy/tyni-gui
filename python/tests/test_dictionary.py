from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tyni_gui.audio import build_capture_cmd
from tyni_gui.buffer_controller import BufferState
from tyni_gui.config import AppConfig
from tyni_gui.dictionary import PersonalDictionary, extract_learned_terms


class DictionaryTests(unittest.TestCase):
    def test_extract_learned_terms_targets_concise_replacements(self) -> None:
        raw = "Я на вайп-кодил проект на Tiny ISR и настроил апи и sql"
        edited = "Я на вайб-кодил проект на tinyasr и настроил API и SQL"
        learned = extract_learned_terms(raw, edited)
        self.assertIn("вайб-кодил", learned)
        self.assertIn("tinyasr", learned)
        self.assertIn("API", learned)
        self.assertIn("SQL", learned)

        # Deletions, long inserted sentences, and short Russian words should not be learned.
        self.assertEqual(extract_learned_terms("привет мир да", "привет мир на"), [])
        self.assertEqual(
            extract_learned_terms(
                "обычный текст",
                "обычный текст и ещё очень длинное предложение которое я сам дописал",
            ),
            [],
        )
        self.assertEqual(extract_learned_terms("слово один два", "слово"), [])

    def test_personal_dictionary_roundtrip_priority_and_budget(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "dictionary.txt"
            d = PersonalDictionary(p)
            self.assertIsNone(d.prompt_string())

            d.set_from_text("Kubernetes\nWayland\n")
            added = d.record_corrections("вайп-кодил и Tiny ISR", "вайб-кодил и tinyasr")
            self.assertEqual(added, ["вайб-кодил", "tinyasr"])
            # Duplicate of manual term is ignored.
            self.assertEqual(d.record_corrections("кубер", "kubernetes"), [])

            # Reload from disk preserves manual vs auto sections.
            reloaded = PersonalDictionary(p)
            self.assertEqual(reloaded.manual_terms, ["Kubernetes", "Wayland"])
            self.assertEqual(reloaded.auto_terms, ["tinyasr", "вайб-кодил"])
            self.assertEqual(
                reloaded.prompt_string(),
                "Kubernetes, Wayland, tinyasr, вайб-кодил",
            )

            # Cap at 64 active phrases with manual terms first and newest auto terms ahead.
            for i in range(70):
                reloaded.record_corrections(f"ошибка{i}", f"термин{i}")
            active = reloaded.active_phrases(max_phrases=64)
            self.assertEqual(len(active), 64)
            self.assertEqual(active[:2], ["Kubernetes", "Wayland"])
            self.assertEqual(active[2], "термин69")

            # Export / import roundtrip.
            exported = reloaded.export_text()
            other = PersonalDictionary(Path(td) / "other.txt")
            imported = other.import_text(exported)
            self.assertGreater(imported, 60)
            self.assertEqual(other.manual_terms, ["Kubernetes", "Wayland"])

    def test_auto_promote_and_apply_replacement_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "dictionary.txt"
            d = PersonalDictionary(p)
            d.set_from_text("Tiny ISR => tinyasr\n")
            self.assertEqual(d.apply_replacements("Это Tiny ISR! И tiny isr."), "Это tinyasr! И tinyasr.")

            # First edit does not promote yet (threshold = 2).
            _, promoted1 = d.record_corrections_with_rules(
                "Я на вайп-кодил проект", "Я на вайб-кодил проект", promote_threshold=2
            )
            self.assertEqual(promoted1, [])
            self.assertEqual(d.auto_replacements, [])

            # Second identical edit promotes `вайп-кодил => вайб-кодил` into # auto-replace.
            _, promoted2 = d.record_corrections_with_rules(
                "Снова вайп-кодил вчера", "Снова вайб-кодил вчера", promote_threshold=2
            )
            self.assertEqual(promoted2, [("вайп-кодил", "вайб-кодил")])

            # Reload preserves # auto-replace and preserves sentence capitalization.
            reloaded = PersonalDictionary(p)
            self.assertEqual(reloaded.auto_replacements, [("вайп-кодил", "вайб-кодил")])
            self.assertEqual(
                reloaded.apply_replacements("Вайп-кодил весь вечер, и ещё вайп-кодил."),
                "Вайб-кодил весь вечер, и ещё вайб-кодил.",
            )
            # Word boundary guard: does not alter substrings inside longer words.
            self.assertEqual(reloaded.apply_replacements("навайп-кодил"), "навайп-кодил")

            # Short single-char/2-char Cyrillic mistakes are not promoted.
            _, promoted_short = reloaded.record_corrections_with_rules(
                "он и она", "он ну она", promote_threshold=1
            )
            self.assertEqual(promoted_short, [])

    def test_buffer_state_raw_baseline_text(self) -> None:
        buf = BufferState()
        buf.begin_run(0)
        buf.on_commit("Привет, я на вайп-кодил.")
        buf.on_partial("тест")
        buf.apply_user_edit("Привет, я на вайб-кодил. тест")
        self.assertEqual(buf.raw_baseline_text, "Привет, я на вайп-кодил. тест")
        self.assertEqual(
            extract_learned_terms(buf.raw_baseline_text, buf.text),
            ["вайб-кодил"],
        )

        # Mid-text resume keeps prefix and suffix intact.
        resumed = BufferState(text="Начало конец.", cursor=6)
        resumed.begin_run(6)
        resumed.on_commit("вайп-кодил")
        resumed.apply_user_edit("Начало вайб-кодил конец.")
        self.assertEqual(resumed.raw_baseline_text, "Начало вайп-кодил конец.")


class MicNoiseFilterTests(unittest.TestCase):
    def test_build_capture_cmd_applies_filter_only_to_mic(self) -> None:
        with mock.patch("tyni_gui.audio.shutil.which", return_value="/usr/bin/gst-launch-1.0"):
            sink_cmd = build_capture_cmd(target="45", capture_sink=True, noise_filter="webrtc_moderate")
            self.assertEqual(sink_cmd[0], "pw-record")
            self.assertIn("stream.capture.sink=true", sink_cmd)

            off_cmd = build_capture_cmd(capture_sink=False, noise_filter="off")
            self.assertEqual(off_cmd[0], "pw-record")

            hp_cmd = build_capture_cmd(target="44", capture_sink=False, noise_filter="highpass")
            self.assertEqual(hp_cmd[0], "gst-launch-1.0")
            self.assertIn("target-object=44", hp_cmd)
            self.assertIn("audiocheblimit", hp_cmd)
            self.assertIn("cutoff=80", hp_cmd)

            wr_cmd = build_capture_cmd(capture_sink=False, noise_filter="webrtc_moderate")
            self.assertEqual(wr_cmd[0], "gst-launch-1.0")
            self.assertIn("webrtcdsp", wr_cmd)
            self.assertIn("echo-cancel=false", wr_cmd)
            self.assertIn("noise-suppression-level=moderate", wr_cmd)

            wr_low = build_capture_cmd(capture_sink=False, noise_filter="webrtc_low")
            self.assertIn("noise-suppression-level=low", wr_low)

    def test_config_roundtrip_new_dictation_fields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.toml"
            cfg = AppConfig()
            self.assertTrue(cfg.dictation.auto_learn_dictionary)
            self.assertEqual(cfg.dictation.mic_noise_filter, "webrtc_moderate")

            cfg.dictation.auto_learn_dictionary = False
            cfg.dictation.mic_noise_filter = "highpass"
            cfg.save(p)

            loaded = AppConfig.load(p)
            self.assertFalse(loaded.dictation.auto_learn_dictionary)
            self.assertEqual(loaded.dictation.mic_noise_filter, "highpass")


if __name__ == "__main__":
    unittest.main()
