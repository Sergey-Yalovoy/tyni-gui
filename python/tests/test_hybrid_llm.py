from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tyni_gui.config import AppConfig, LlmConfig
from tyni_gui.llm_polish import LlmPolishClient
from tyni_gui.sherpa_asr import SherpaAsrCancelledError, SherpaAsrClient, format_words_output
from tyni_gui.sherpa_asr_worker import split_audio_chunks, tokens_to_words


class SherpaAsrHelpersTests(unittest.TestCase):
    def test_tokens_to_words_groups_bpe_and_fallback(self) -> None:
        tokens = ["▁При", "вет", "▁мир", "!"]
        timestamps = [0.2, 0.35, 0.8, 1.1]
        durations = [0.15, 0.15, 0.2, 0.1]
        words = tokens_to_words(tokens, timestamps, durations, offset_secs=10.0, chunk_dur_secs=2.0)
        self.assertEqual(len(words), 2)
        self.assertEqual(words[0]["word"], "Привет")
        self.assertAlmostEqual(words[0]["start"], 10.2, places=2)
        self.assertEqual(words[1]["word"], "мир!")
        self.assertAlmostEqual(words[1]["start"], 10.8, places=2)

        fb = tokens_to_words([], [], None, offset_secs=1.0, chunk_dur_secs=2.0, fallback_text="One two")
        self.assertEqual([w["word"] for w in fb], ["One", "two"])
        self.assertAlmostEqual(fb[0]["start"], 1.0, places=2)
        self.assertAlmostEqual(fb[1]["end"], 3.0, places=2)

    def test_split_audio_chunks_short_and_long_at_pause(self) -> None:
        short = np.ones(16_000 * 5, dtype=np.float32) * 0.1
        chunks_short = split_audio_chunks(short, sample_rate=16_000, max_chunk_secs=22.0)
        self.assertEqual(len(chunks_short), 1)
        self.assertEqual(chunks_short[0][0], 0.0)

        long_sig = np.ones(16_000 * 35, dtype=np.float32) * 0.2
        # Place a quiet pause around 15.0s..15.4s inside [10s, 22s].
        long_sig[16_000 * 15 : int(16_000 * 15.4)] = 0.0
        chunks = split_audio_chunks(long_sig, sample_rate=16_000, max_chunk_secs=22.0, min_chunk_secs=10.0)
        self.assertEqual(len(chunks), 2)
        self.assertGreater(chunks[1][0], 14.9)
        self.assertLess(chunks[1][0], 15.5)
        self.assertEqual(sum(c.size for _, c in chunks), long_sig.size)

    def test_format_words_output_all_formats(self) -> None:
        words = [
            {"word": "Hello", "start": 0.1, "end": 0.5, "join": False},
            {"word": "world.", "start": 0.55, "end": 1.1, "join": False},
        ]
        self.assertEqual(format_words_output("txt", "Hello world.", words, 1.2, "en"), "Hello world.")
        srt = format_words_output("srt", "Hello world.", words, 1.2, "en")
        self.assertIn("1\n00:00:00,100 --> 00:00:01,100\nHello world.\n", srt)
        vtt = format_words_output("vtt", "Hello world.", words, 1.2, "en")
        self.assertTrue(vtt.startswith("WEBVTT\n"))
        self.assertIn("00:00:00.100 --> 00:00:01.100\nHello world.\n", vtt)
        js = json.loads(format_words_output("json", "Hello world.", words, 1.2, "en"))
        self.assertEqual(js["language"], "en")
        self.assertEqual(js["words"][0]["word"], "Hello")


class SherpaAsrClientTests(unittest.TestCase):
    def test_client_protocol_and_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            venv_bin = d / "venv" / "bin"
            venv_bin.mkdir(parents=True)
            (venv_bin / "python").symlink_to(sys.executable)

            fake_mod = d / "fake_sherpa_asr.py"
            fake_mod.write_text(
                "\n".join(
                    [
                        "import json, sys, time",
                        "for line in sys.stdin:",
                        "    req = json.loads(line)",
                        "    cmd = req.get('cmd')",
                        "    rid = req.get('id')",
                        "    if cmd == 'ping':",
                        "        print(json.dumps({'id': rid, 'ok': True, 'parakeet_v3_ready': True, 'gigaam_v3_ready': False}), flush=True)",
                        "    elif cmd == 'transcribe_pcm':",
                        "        print(json.dumps({'id': rid, 'ok': True, 'text': 'Чистовой текст', 'words': [], 'duration': 1.0, 'lang': 'ru'}), flush=True)",
                        "    elif cmd == 'transcribe_file':",
                        "        if req.get('engine') == 'sleep':",
                        "            time.sleep(20)",
                        "        print(json.dumps({'id': rid, 'type': 'progress', 'fraction': 0.5}), flush=True)",
                        "        print(json.dumps({'id': rid, 'ok': True, 'text': 'Файл готов', 'words': [{'word': 'Файл', 'start': 0.0, 'end': 0.5, 'join': False}], 'duration': 1.0, 'lang': 'ru'}), flush=True)",
                        "    elif cmd == 'quit':",
                        "        print(json.dumps({'id': rid, 'ok': True}), flush=True)",
                        "        break",
                    ]
                ),
                encoding="utf-8",
            )
            audio = d / "a.wav"
            audio.write_bytes(b"0")

            client = SherpaAsrClient(
                models_dir=d / "models",
                venv_dir=d / "venv",
                worker_module="fake_sherpa_asr",
            )
            old_pp = os.environ.get("PYTHONPATH")
            os.environ["PYTHONPATH"] = f"{d}:{old_pp}" if old_pp else str(d)
            try:
                st = client.status()
                self.assertTrue(st["parakeet_v3_ready"])
                self.assertFalse(st["gigaam_v3_ready"])

                r = client.transcribe_pcm("gigaam_v3", np.zeros(1600, dtype="<f4").tobytes())
                self.assertEqual(r["text"], "Чистовой текст")

                progs: list[float] = []
                rf = client.transcribe_file("parakeet_v3", audio, on_progress=progs.append)
                self.assertEqual(progs, [0.5])
                self.assertEqual(rf["text"], "Файл готов")

                cancel = threading.Event()
                timer = threading.Timer(0.15, cancel.set)
                timer.start()
                t0 = time.monotonic()
                try:
                    with self.assertRaises(SherpaAsrCancelledError):
                        client.transcribe_file("sleep", audio, cancel_event=cancel)
                finally:
                    timer.cancel()
                self.assertLess(time.monotonic() - t0, 1.5)
            finally:
                client.close()
                if old_pp is None:
                    os.environ.pop("PYTHONPATH", None)
                else:
                    os.environ["PYTHONPATH"] = old_pp


class LlmPolishAndConfigTests(unittest.TestCase):
    def test_openai_vllm_and_ollama_polish_and_test_connection(self) -> None:
        client = LlmPolishClient()

        class FakeResp:
            def __init__(self, status_code: int, payload: dict) -> None:
                self.status_code = status_code
                self._payload = payload
                self.text = json.dumps(payload)

            def json(self) -> dict:
                return self._payload

        cfg_vllm = LlmConfig(
            provider="openai",
            base_url="http://vllm.local:8000",
            api_key="tok",
            model="Qwen/Qwen2.5-7B-Instruct",
            preset="cleanup",
        )
        with mock.patch("requests.post", return_value=FakeResp(200, {"choices": [{"message": {"content": '"Готовый текст."'}}]})) as mp:
            out = client.polish("ну типа готовый текст", cfg_vllm)
            self.assertEqual(out, "Готовый текст.")
            self.assertEqual(mp.call_args.args[0], "http://vllm.local:8000/v1/chat/completions")
            self.assertEqual(mp.call_args.kwargs["headers"]["Authorization"], "Bearer tok")

        with mock.patch("requests.get", return_value=FakeResp(200, {"data": [{"id": "Qwen/Qwen2.5-7B-Instruct"}]})):
            ok, msg, models = client.test_connection(cfg_vllm)
            self.assertTrue(ok)
            self.assertEqual(models, ["Qwen/Qwen2.5-7B-Instruct"])
            self.assertIn("1", msg)

        cfg_ollama = LlmConfig(
            provider="ollama",
            base_url="http://127.0.0.1:11434",
            model="qwen2.5:3b",
            preset="business",
        )
        with mock.patch("requests.post", return_value=FakeResp(200, {"message": {"content": "Деловой текст."}})) as mp:
            out = client.polish("ну вот деловой текст", cfg_ollama)
            self.assertEqual(out, "Деловой текст.")
            self.assertEqual(mp.call_args.args[0], "http://127.0.0.1:11434/api/chat")

        with mock.patch("requests.get", return_value=FakeResp(200, {"models": [{"name": "qwen2.5:3b"}]})):
            ok, _msg, models = client.test_connection(cfg_ollama)
            self.assertTrue(ok)
            self.assertEqual(models, ["qwen2.5:3b"])

    def test_config_roundtrip_asr_refine_and_llm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.toml"
            cfg = AppConfig()
            cfg.dictation.auto_replace_threshold = 3
            cfg.asr_refine.popup_second_pass = "parakeet_v3"
            cfg.asr_refine.threads = 6
            cfg.llm.provider = "openai"
            cfg.llm.base_url = "http://127.0.0.1:8000/v1"
            cfg.llm.api_key = "secret"
            cfg.llm.model = "qwen-7b"
            cfg.llm.preset = "custom"
            cfg.llm.custom_prompt = "Исправь текст"
            cfg.llm.auto_polish_popup = True
            cfg.llm.timeout_secs = 30
            cfg.save(p)

            loaded = AppConfig.load(p)
            self.assertEqual(loaded.dictation.auto_replace_threshold, 3)
            self.assertEqual(loaded.asr_refine.popup_second_pass, "parakeet_v3")
            self.assertEqual(loaded.asr_refine.threads, 6)
            self.assertEqual(loaded.llm.provider, "openai")
            self.assertEqual(loaded.llm.base_url, "http://127.0.0.1:8000/v1")
            self.assertEqual(loaded.llm.api_key, "secret")
            self.assertEqual(loaded.llm.model, "qwen-7b")
            self.assertEqual(loaded.llm.preset, "custom")
            self.assertEqual(loaded.llm.custom_prompt, "Исправь текст")
            self.assertTrue(loaded.llm.auto_polish_popup)
            self.assertEqual(loaded.llm.timeout_secs, 30)


if __name__ == "__main__":
    unittest.main()
