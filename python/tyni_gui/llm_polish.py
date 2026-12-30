"""LLM text post-polishing via OpenAI-compatible vLLM API or local Ollama."""

from __future__ import annotations

from typing import Any

from .config import LlmConfig

LLM_PROVIDER_OPTIONS: list[tuple[str, str]] = [
    ("off", "Выключена"),
    ("openai", "vLLM / OpenAI-совместимый API"),
    ("ollama", "Ollama (локально)"),
]

LLM_PRESET_OPTIONS: list[tuple[str, str]] = [
    ("cleanup", "Очистка речи (паразиты, пунктуация, падежи)"),
    ("business", "Деловой стиль (чётко и структурировано)"),
    ("custom", "Свой промпт"),
]

_PRESET_PROMPTS: dict[str, str] = {
    "cleanup": (
        "Ты редактор голосовой диктовки. Исправь ошибки распознавания, пунктуацию и согласование слов, "
        "аккуратно убери слова-паразиты (э-э, ну, типа, вот, как бы, собственно), сохрани смысл, язык и тон автора. "
        "Верни ТОЛЬКО готовый текст без пояснений и кавычек."
    ),
    "business": (
        "Ты редактор деловой переписки. Преврати голосовую заметку в чёткий, грамотный и лаконичный текст "
        "без слов-паразитов, сохранив все факты, числа, имена и исходный язык. "
        "Верни ТОЛЬКО готовый текст без пояснений и кавычек."
    ),
}


def resolve_system_prompt(cfg: LlmConfig) -> str:
    if cfg.preset == "custom" and cfg.custom_prompt.strip():
        return cfg.custom_prompt.strip()
    return _PRESET_PROMPTS.get(cfg.preset, _PRESET_PROMPTS["cleanup"])


def _openai_v1_base(base_url: str) -> str:
    u = (base_url or "http://127.0.0.1:8000/v1").strip().rstrip("/")
    for suffix in ("/chat/completions", "/models"):
        if u.endswith(suffix):
            u = u[: -len(suffix)].rstrip("/")
    if not u.endswith("/v1"):
        u = f"{u}/v1"
    return u


def _clean_llm_output(raw: str, fallback: str) -> str:
    text = (raw or "").strip()
    if not text:
        return fallback
    # Strip a single pair of wrapping quotes if the model added them.
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        inner = text[1:-1].strip()
        if inner:
            return inner
    return text


class LlmPolishClient:
    """Stateless HTTP client for vLLM/OpenAI-compatible and Ollama chat APIs."""

    def polish(self, text: str, cfg: LlmConfig) -> str:
        import requests

        clean = (text or "").strip()
        if not clean or cfg.provider == "off":
            return text
        model = (cfg.model or "").strip()
        if not model:
            raise RuntimeError("Не указана модель LLM в Настройках")

        sys_prompt = resolve_system_prompt(cfg)
        timeout = (5, max(3, int(cfg.timeout_secs)))
        messages = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": clean},
        ]

        if cfg.provider == "openai":
            url = f"{_openai_v1_base(cfg.base_url)}/chat/completions"
            headers: dict[str, str] = {"Content-Type": "application/json"}
            if cfg.api_key and cfg.api_key.strip():
                headers["Authorization"] = f"Bearer {cfg.api_key.strip()}"
            resp = requests.post(
                url,
                headers=headers,
                json={"model": model, "messages": messages, "temperature": 0.2},
                timeout=timeout,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"vLLM/API HTTP {resp.status_code}: {resp.text[:160]}")
            data: dict[str, Any] = resp.json()
            choices = data.get("choices") or []
            if not choices:
                raise RuntimeError("LLM вернул пустой ответ")
            content = str((choices[0].get("message") or {}).get("content", ""))
            return _clean_llm_output(content, text)

        if cfg.provider == "ollama":
            url = f"{(cfg.base_url or 'http://127.0.0.1:11434').strip().rstrip('/')}/api/chat"
            resp = requests.post(
                url,
                json={
                    "model": model,
                    "messages": messages,
                    "stream": False,
                    "options": {"temperature": 0.2},
                },
                timeout=timeout,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"Ollama HTTP {resp.status_code}: {resp.text[:160]}")
            data = resp.json()
            content = str((data.get("message") or {}).get("content", ""))
            return _clean_llm_output(content, text)

        raise RuntimeError(f"Неизвестный провайдер LLM: {cfg.provider}")

    def test_connection(self, cfg: LlmConfig) -> tuple[bool, str, list[str]]:
        import requests

        timeout = (5, 10)
        if cfg.provider == "openai":
            url = f"{_openai_v1_base(cfg.base_url)}/models"
            headers: dict[str, str] = {}
            if cfg.api_key and cfg.api_key.strip():
                headers["Authorization"] = f"Bearer {cfg.api_key.strip()}"
            try:
                resp = requests.get(url, headers=headers, timeout=timeout)
                if resp.status_code != 200:
                    return False, f"HTTP {resp.status_code}: {resp.text[:100]}", []
                data = resp.json()
                models = [str(m.get("id", "")) for m in (data.get("data") or []) if m.get("id")]
                if models:
                    return True, f"Доступно моделей: {len(models)} ({', '.join(models[:3])})", models
                return True, "Соединение OK (список моделей пуст)", []
            except Exception as exc:
                return False, str(exc)[:100], []

        if cfg.provider == "ollama":
            url = f"{(cfg.base_url or 'http://127.0.0.1:11434').strip().rstrip('/')}/api/tags"
            try:
                resp = requests.get(url, timeout=timeout)
                if resp.status_code != 200:
                    return False, f"HTTP {resp.status_code}: {resp.text[:100]}", []
                data = resp.json()
                models = [str(m.get("name", "")) for m in (data.get("models") or []) if m.get("name")]
                if models:
                    return True, f"Доступно моделей: {len(models)} ({', '.join(models[:3])})", models
                return True, "Ollama OK (модели не загружены)", []
            except Exception as exc:
                return False, str(exc)[:100], []

        return False, "Выберите провайдер (vLLM или Ollama)", []
