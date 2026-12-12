"""One small interface for any LLM, plus an offline mock.

The LLM never decides anything and never writes SQL. It only:
  * turns a statement question into JSON (validated by our code), and
  * writes a two-sentence explanation + label for a flag the rules already raised.
"""
import json
from pathlib import Path
from typing import Protocol

import httpx

from app.config import settings

STATEMENT_QUERY = "statement_query"
FLAG_EXPLANATION = "flag_explanation"

_MOCK_FILE = Path(__file__).with_name("mock_llm_responses.json")


class LLM(Protocol):
    def complete_json(self, purpose: str, system: str, user: str) -> str:
        """Return the model's raw text, which should be a JSON object."""
        ...


class MockLLM:
    """Returns fixed JSON. Statement questions are looked up by exact text;
    anything else gets `default` for that purpose."""

    def __init__(self, statement_answers: dict[str, str] | None = None, defaults: dict[str, str] | None = None):
        if statement_answers is None:
            statement_answers = {
                q: json.dumps(v) for q, v in json.loads(_MOCK_FILE.read_text(encoding="utf-8")).items()
            }
        self.statement_answers = statement_answers
        self.defaults = {
            STATEMENT_QUERY: '{"type": null}',
            FLAG_EXPLANATION: (
                '{"explanation": "The transfer matched a fraud rule. '
                'Nothing else in the recent history stands out.", "label": "review"}'
            ),
            **(defaults or {}),
        }
        self.calls: list[tuple[str, str, str]] = []

    def complete_json(self, purpose: str, system: str, user: str) -> str:
        self.calls.append((purpose, system, user))
        if purpose == STATEMENT_QUERY and user.strip() in self.statement_answers:
            return self.statement_answers[user.strip()]
        return self.defaults[purpose]


class OpenAICompatibleLLM:
    """Any provider that speaks the OpenAI chat-completions API."""

    def __init__(self, base_url: str, api_key: str, model: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model

    def complete_json(self, purpose: str, system: str, user: str) -> str:
        resp = httpx.post(
            f"{self.base_url}/chat/completions",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={
                "model": self.model,
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            },
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]


def make_llm() -> LLM:
    if settings.llm_provider == "openai":
        return OpenAICompatibleLLM(settings.llm_base_url, settings.llm_api_key, settings.llm_model)
    return MockLLM()
