from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tyni_gui.audio import (
    AudioDevice,
    build_pw_record_cmd,
    parse_pactl_short,
    parse_wpctl_status,
)
from tyni_gui.config import AppConfig, HistoryStore
from tyni_gui.subtitles_model import SubtitlesTranscript, format_srt_timestamp

SAMPLE_WPCTL_STATUS = """
PipeWire 'pipewire-0' [1.6.2, user@host, cookie:123]
 └─ Clients:
        33. WirePlumber                         [1.6.2]

Audio
 ├─ Devices:
 │      48. Radeon High Definition Audio Controller [alsa]
 │      49. Ryzen HD Audio Controller           [alsa]
 │
 ├─ Sinks:
 │  *   45. Ryzen HD Audio Controller Analog Stereo [vol: 0.52]
 │      53. Radeon High Definition Audio Controller Digital Stereo (HDMI) [vol: 0.40]
 │
 ├─ Sources:
 │  *   44. Ryzen HD Audio Controller Analog Stereo [vol: 0.27]
 │      61. USB Condenser Microphone [vol: 0.90]
 │
 ├─ Filters:
 │
 └─ Streams:

Video
 ├─ Sinks:
 │
 ├─ Sources:
 │  *   68. Integrated RGB Camera (V4L2)
 │
 └─ Streams:

Settings
 └─ Default Configured Devices:
"""


class PipeWireDeviceParserTests(unittest.TestCase):
    def test_parse_wpctl_status_extracts_audio_only(self) -> None:
        sinks, sources = parse_wpctl_status(SAMPLE_WPCTL_STATUS)
        self.assertEqual(
            sinks,
            [
                AudioDevice("45", "Ryzen HD Audio Controller Analog Stereo", "sink", True),
                AudioDevice(
                    "53",
                    "Radeon High Definition Audio Controller Digital Stereo (HDMI)",
                    "sink",
                    False,
                ),
            ],
        )
        self.assertEqual(
            sources,
            [
                AudioDevice("44", "Ryzen HD Audio Controller Analog Stereo", "source", True),
                AudioDevice("61", "USB Condenser Microphone", "source", False),
            ],
        )

    def test_parse_pactl_short(self) -> None:
        out = "12\talsa_output.pci-00.analog-stereo\tPipeWire\ts32le 2ch 48000Hz\tRUNNING\n"
        devices = parse_pactl_short(out, "sink")
        self.assertEqual(
            devices,
            [AudioDevice("12", "alsa_output.pci-00.analog-stereo", "sink", False)],
        )

    def test_build_pw_record_cmd(self) -> None:
        mic_cmd = build_pw_record_cmd()
        self.assertNotIn("-P", mic_cmd)
        self.assertNotIn("--target", mic_cmd)
        self.assertEqual(mic_cmd[-1], "-")

        sink_cmd = build_pw_record_cmd(target="45", capture_sink=True)
        self.assertIn("-P", sink_cmd)
        self.assertIn("stream.capture.sink=true", sink_cmd)
        self.assertIn("--target", sink_cmd)
        self.assertIn("45", sink_cmd)
        self.assertEqual(sink_cmd[-1], "-")


class SubtitlesTranscriptTests(unittest.TestCase):
    def test_format_srt_timestamp(self) -> None:
        self.assertEqual(format_srt_timestamp(-1.0), "00:00:00,000")
        self.assertEqual(format_srt_timestamp(3723.456), "01:02:03,456")

    def test_partial_commit_replace_and_rolling_lines(self) -> None:
        tr = SubtitlesTranscript()
        tr.reset(now=0.0)

        tr.on_commit("system", "Всем привет", speaker="Система", words=[{"start": 0.2, "end": 1.1}])
        tr.on_commit("mic", "Привет коллеги", speaker="Я", words=[{"start": 1.5, "end": 2.6}])
        tr.on_commit("system", "Начинаем синк", speaker="Система", elapsed=4.0)
        tr.on_partial("mic", "Сейчас расшарю экран", speaker="Я")

        lines = tr.render_all_lines(show_speakers=True).splitlines()
        self.assertEqual(
            lines,
            [
                "[Система] Всем привет",
                "[Я] Привет коллеги",
                "[Система] Начинаем синк",
                "[Я] Сейчас расшарю экран",
            ],
        )

        # replace after commits on same channel must not duplicate history
        tr.on_replace("system", "Старый полный текст", speaker="Система", elapsed=5.0)
        self.assertEqual(len(tr.cues()), 3)

        # replace on empty channel records initial cue
        tr.on_replace("other", "Первая фраза", speaker="", elapsed=2.0)
        self.assertEqual(len(tr.cues()), 4)

        txt_no_spk = tr.format_export(style="cues", include_speakers=False)
        self.assertTrue(txt_no_spk.startswith("Всем привет\nПривет коллеги"))
        self.assertNotIn("[Система]", txt_no_spk)

        srt = tr.format_srt(show_speakers=True)
        self.assertIn("1\n00:00:00,200 --> 00:00:01,100\n[Система] Всем привет\n", srt)
        self.assertIn("2\n00:00:01,500 --> 00:00:02,600\n[Я] Привет коллеги\n", srt)

    def test_format_export_styles_and_render_all_lines(self) -> None:
        from tyni_gui.subtitles_model import format_short_timestamp

        self.assertEqual(format_short_timestamp(-5.0), "00:00:00")
        self.assertEqual(format_short_timestamp(3725.9), "01:02:05")

        tr = SubtitlesTranscript()
        tr.reset(now=0.0)

        c1 = tr.on_commit("system", "Hello everyone", speaker="Система", words=[{"start": 0.0, "end": 1.0}])
        c2 = tr.on_commit("system", "Let us start", speaker="Система", words=[{"start": 1.5, "end": 2.5}])
        c3 = tr.on_commit("mic", "Sounds good", speaker="Я", words=[{"start": 3.0, "end": 4.0}])
        c4 = tr.on_commit("mic", "After a pause", speaker="Я", words=[{"start": 8.0, "end": 9.0}])
        assert c1 and c2 and c3 and c4
        tr.set_translation(c1.cue_id, "Всем привет")
        tr.set_translation(c2.cue_id, "Давайте начнём")
        tr.set_translation(c3.cue_id, "Отлично")
        tr.set_translation(c4.cue_id, "После паузы")
        tr.on_partial("mic", "One more", speaker="Я")

        rendered = tr.render_all_lines(show_speakers=True, display_mode="off")
        self.assertIn("[Система] Hello everyone", rendered)
        self.assertIn("[Я] After a pause", rendered)
        self.assertIn("[Я] One more", rendered)

        # plain
        self.assertEqual(
            tr.format_export(style="plain", display_mode="off"),
            "Hello everyone Let us start Sounds good After a pause",
        )
        self.assertEqual(
            tr.format_export(style="plain", display_mode="translated_only", include_translation=True),
            "Всем привет Давайте начнём Отлично После паузы",
        )
        self.assertEqual(
            tr.format_export(style="plain", display_mode="both", include_translation=True),
            "Hello everyone Let us start Sounds good After a pause\n\nВсем привет Давайте начнём Отлично После паузы",
        )
        self.assertEqual(
            tr.format_export(style="plain", display_mode="both", include_translation=False),
            "Hello everyone Let us start Sounds good After a pause",
        )

        # formatted (groups same speaker unless gap >= 3.0s)
        formatted = tr.format_export(
            style="formatted",
            display_mode="both",
            include_speakers=True,
            include_timestamps=True,
            include_translation=True,
        )
        paras = formatted.split("\n\n")
        self.assertEqual(len(paras), 3)
        self.assertEqual(paras[0], "[00:00:00] [Система] Hello everyone Let us start\n↳ Всем привет Давайте начнём")
        self.assertEqual(paras[1], "[00:00:03] [Я] Sounds good\n↳ Отлично")
        self.assertEqual(paras[2], "[00:00:08] [Я] After a pause\n↳ После паузы")

        formatted_clean = tr.format_export(
            style="formatted",
            display_mode="off",
            include_speakers=False,
            include_timestamps=False,
        )
        self.assertEqual(formatted_clean.split("\n\n")[0], "Hello everyone Let us start")

        # cues
        cues_ts = tr.format_export(
            style="cues",
            display_mode="both",
            include_speakers=True,
            include_timestamps=True,
            include_translation=True,
        )
        self.assertIn("[00:00:00] [Система] Hello everyone\n↳ Всем привет", cues_ts)
        self.assertIn("[00:00:08] [Я] After a pause\n↳ После паузы", cues_ts)

        # SRT without translation
        srt_no_tx = tr.format_srt(show_speakers=False, display_mode="both", include_translation=False)
        self.assertIn("Hello everyone", srt_no_tx)
        self.assertNotIn("Всем привет", srt_no_tx)


class ConfigAndHistoryStage3Tests(unittest.TestCase):
    def test_subtitles_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.toml"
            cfg = AppConfig()
            cfg.subtitles.source = "both"
            cfg.subtitles.lang = "en"
            cfg.subtitles.font_size = 24
            cfg.subtitles.opacity = 0.65
            cfg.subtitles.show_speaker_labels = False
            cfg.subtitles.window_width = 920
            cfg.subtitles.window_height = 340
            cfg.subtitles.export_style = "formatted"
            cfg.subtitles.export_include_speakers = False
            cfg.subtitles.export_include_timestamps = True
            cfg.subtitles.export_include_translation = False
            cfg.save(p)

            loaded = AppConfig.load(p)
            self.assertEqual(loaded.subtitles.source, "both")
            self.assertEqual(loaded.subtitles.lang, "en")
            self.assertEqual(loaded.subtitles.font_size, 24)
            self.assertAlmostEqual(loaded.subtitles.opacity, 0.65, places=2)
            self.assertFalse(loaded.subtitles.show_speaker_labels)
            self.assertEqual(loaded.subtitles.window_width, 920)
            self.assertEqual(loaded.subtitles.window_height, 340)
            self.assertEqual(loaded.subtitles.export_style, "formatted")
            self.assertFalse(loaded.subtitles.export_include_speakers)
            self.assertTrue(loaded.subtitles.export_include_timestamps)
            self.assertFalse(loaded.subtitles.export_include_translation)

    def test_exclude_langs_roundtrip(self) -> None:
        from tyni_gui.config import format_lang_list, parse_lang_list

        self.assertEqual(parse_lang_list(""), [])
        self.assertEqual(parse_lang_list("uk, be; PL  uk"), ["uk", "be", "pl"])
        self.assertEqual(format_lang_list(["uk", "be"]), "uk, be")

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.toml"
            cfg = AppConfig()
            self.assertEqual(cfg.dictation.exclude_langs, [])
            cfg.dictation.exclude_langs = ["uk", "be"]
            cfg.save(p)

            loaded = AppConfig.load(p)
            self.assertEqual(loaded.dictation.exclude_langs, ["uk", "be"])

    def test_history_search_and_remove_entry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "history.json"
            h = HistoryStore(path=p, enabled=True, limit=30)
            h.add("Привет Kubernetes", lang="ru", mode="popup")
            h.add("Hello World", lang="en", mode="instant")

            self.assertEqual(len(h.search("")), 2)
            self.assertEqual(len(h.search("kubernetes")), 1)
            self.assertEqual(len(h.search("instant")), 1)
            self.assertEqual(len(h.search("ru")), 1)

            items = h.list()
            self.assertTrue(h.remove_entry(items[0].ts, items[0].text))
            self.assertEqual(len(h.list()), 1)
            self.assertEqual(h.list()[0].text, "Привет Kubernetes")

            self.assertFalse(h.remove_entry(0.0, "missing"))
            rem = h.list()[0]
            self.assertTrue(h.remove_entry(rem.ts, rem.text))
            self.assertFalse(p.exists())


class TrayDbusMenuTests(unittest.TestCase):
    def test_about_to_show_returns_false_and_get_layout_honors_parent_id(self) -> None:
        from gi.repository import GLib
        from tyni_gui.tray import StatusNotifierTray

        captured: list[GLib.Variant] = []

        class FakeInvocation:
            def return_value(self, val: GLib.Variant) -> None:
                captured.append(val)

        tray = StatusNotifierTray(
            on_popup=lambda: None,
            on_instant=lambda: None,
            on_stop=lambda: None,
        )

        inv = FakeInvocation()
        tray._on_menu_method(None, None, "/MenuBar", "com.canonical.dbusmenu", "AboutToShow", GLib.Variant("(i)", (0,)), inv)
        self.assertEqual(captured[-1].unpack(), (False,))

        tray._on_menu_method(
            None,
            None,
            "/MenuBar",
            "com.canonical.dbusmenu",
            "GetLayout",
            GLib.Variant("(iias)", (0, -1, [])),
            inv,
        )
        _rev, root_node = captured[-1].unpack()
        self.assertEqual(root_node[0], 0)
        # Ensure children inside `av` are NOT double-wrapped as `v(v((ia{sv}av)))`
        root_variant = captured[-1].get_child_value(1)
        children_av = root_variant.get_child_value(2)
        self.assertGreater(children_av.n_children(), 0)
        first_child_inner = children_av.get_child_value(0).get_variant()
        self.assertEqual(first_child_inner.get_type_string(), "(ia{sv}av)")

        tray._on_menu_method(
            None,
            None,
            "/MenuBar",
            "com.canonical.dbusmenu",
            "GetGroupProperties",
            GLib.Variant("(aias)", ([10, 14], [])),
            inv,
        )
        (group_props,) = captured[-1].unpack()
        props_by_id = {iid: props for iid, props in group_props}
        self.assertEqual(props_by_id[10]["label"], "Диктовка (popup)")
        self.assertEqual(props_by_id[14]["label"], "Живые субтитры")

        tray._on_menu_method(
            None,
            None,
            "/MenuBar",
            "com.canonical.dbusmenu",
            "GetLayout",
            GLib.Variant("(iias)", (50, -1, [])),
            inv,
        )
        _rev, sub_node = captured[-1].unpack()
        self.assertEqual(sub_node[0], 50)


class SubtitlesStatusTests(unittest.TestCase):
    def test_format_subtitles_status_single_and_dual_channel(self) -> None:
        from tyni_gui.subtitles_window import format_subtitles_status

        self.assertEqual(
            format_subtitles_status("system", "auto", {}),
            "● Система (auto)",
        )
        self.assertEqual(
            format_subtitles_status("system", "auto", {"system": "ru"}),
            "● Система (ru)",
        )
        self.assertEqual(
            format_subtitles_status("mic", "auto", {"system": "en", "mic": "ru"}),
            "● Микрофон (ru)",
        )
        self.assertEqual(
            format_subtitles_status("both", "auto", {"system": "ru", "mic": "en"}),
            "● Оба (Система: ru · Я: en)",
        )
        self.assertEqual(
            format_subtitles_status("both", "auto", {"system": "ru", "mic": "ru"}),
            "● Оба (ru)",
        )
        self.assertEqual(
            format_subtitles_status("both", "auto", {"system": "ru"}),
            "● Оба (ru)",
        )
        self.assertEqual(
            format_subtitles_status("both", "auto", {}),
            "● Оба (auto)",
        )


if __name__ == "__main__":
    unittest.main()
