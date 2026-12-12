"""Statement Q&A with the offline mock LLM: 10 sample questions with expected answers."""
import json
from pathlib import Path

import pytest

from conftest import ask

SAMPLES = json.loads((Path(__file__).parent / "sample_questions.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("sample", SAMPLES, ids=[s["question"] for s in SAMPLES])
def test_sample_question(client, qa_data, sample):
    r = ask(client, qa_data["users"]["Asha"], sample["question"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["answer"] == sample["answer"]
    assert body["unit"] == sample["unit"]
    assert sorted(body["transfer_ids"]) == sorted(qa_data["transfers"][t] for t in sample["transfers"])


def test_unsupported_question_is_refused(client, qa_data):
    r = ask(client, qa_data["users"]["Asha"], "What's the weather in Mumbai?")
    assert r.status_code == 422
    assert r.json()["code"] == "UNSUPPORTED_QUESTION"
    assert "four kinds" in r.json()["message"]
