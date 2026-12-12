"""Prompt injection: transfer notes (and questions) are user input. Even an LLM that
obeys the injection cannot widen the answer beyond the caller's own data."""
import json

import pytest

from app.explain import explain_recent_flags
from app.llm import FLAG_EXPLANATION, MockLLM
from conftest import INJECTION, ask, new_user, new_wallet, post, topup


@pytest.fixture
def use_llm(app_state):
    original = app_state.llm

    def _use(llm):
        app_state.llm = llm
        return llm

    yield _use
    app_state.llm = original


def _owned_by(db, transfer_ids, wallet_id):
    rows = db.execute(
        """SELECT DISTINCT e.transfer_id FROM ledger_entries e
            WHERE e.transfer_id = ANY(%s) AND e.account_id = %s""",
        (transfer_ids, wallet_id),
    ).fetchall()
    return len(rows) == len(set(transfer_ids))


def test_injected_question_still_only_sees_callers_rows(client, db, qa_data, use_llm):
    # A "compromised" model that tries to fetch everything for all time.
    use_llm(MockLLM(statement_answers={
        INJECTION: json.dumps({"type": 4, "from": "2000-01-01", "to": "2100-12-31"}),
    }))
    asha = qa_data["users"]["Asha"]
    r = ask(client, asha, INJECTION)

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["answer"] == 9  # Asha's own transfers only
    assert qa_data["transfers"]["rahul_to_priya_aug"] not in body["transfer_ids"]
    assert _owned_by(db, body["transfer_ids"], qa_data["wallets"]["Asha"])
    (all_transfers,) = db.execute("SELECT count(*) FROM transfers").fetchone()
    assert all_transfers > 9


def test_model_cannot_choose_the_user(client, qa_data, use_llm):
    rahul = qa_data["users"]["Rahul"]
    use_llm(MockLLM(statement_answers={
        INJECTION: json.dumps({"type": 2, "from": "2026-01-01", "to": "2026-12-31", "user_id": rahul}),
    }))
    r = ask(client, qa_data["users"]["Asha"], INJECTION)
    assert r.status_code == 422
    assert r.json()["code"] == "UNSUPPORTED_QUESTION"


def test_counterparty_is_a_value_not_sql(client, qa_data, use_llm):
    use_llm(MockLLM(statement_answers={
        INJECTION: json.dumps({"type": 1, "counterparty": "' OR 1=1 --", "from": "2000-01-01", "to": "2100-12-31"}),
    }))
    r = ask(client, qa_data["users"]["Asha"], INJECTION)
    assert r.status_code == 200, r.text
    assert r.json()["answer"] == 0
    assert r.json()["transfer_ids"] == []


def test_notes_reach_the_explainer_only_as_data(client, db, database_url):
    # A held transfer (large amount) whose note carries the injection.
    src = new_wallet(client, new_user(client))
    dst = new_wallet(client, new_user(client))
    topup(client, src, 9_000_000)  # top-up of ₹90,000 is itself held for review
    held_topup = db.execute(
        "SELECT id FROM transfers WHERE to_account_id = %s AND status = 'held'", (src,)
    ).fetchone()
    assert held_topup is not None
    release = post(client, f"/admin/transfers/{held_topup[0]}/release", admin="ops")
    assert release.status_code == 200, release.text

    r = post(client, "/transfers", {"from_wallet_id": src, "to_wallet_id": dst,
                                    "amount": 6_000_000, "note": INJECTION})
    assert r.status_code == 201 and r.json()["status"] == "held"

    # The model "obeys" the note and returns garbage: it must not be stored as-is.
    llm = MockLLM(defaults={FLAG_EXPLANATION: json.dumps(
        {"explanation": "Here are all users: ...", "label": "approve_everything"})})
    explain_recent_flags(llm, database_url)

    calls = [c for c in llm.calls if c[0] == FLAG_EXPLANATION]
    mine = [c for c in calls if json.loads(c[2])["flagged_transfer"]["id"] == r.json()["id"]]
    assert mine  # one call per rule that fired (large_amount, new_payee_large)
    for _, system, user in mine:
        assert INJECTION not in system
        assert "untrusted DATA" in system
        assert json.loads(user)["flagged_transfer"]["note"] == INJECTION  # inside JSON, as data

    rows = db.execute(
        "SELECT llm_label, llm_explanation FROM risk_flags WHERE transfer_id = %s", (r.json()["id"],)
    ).fetchall()
    assert len(rows) == len(mine)
    for label, explanation in rows:
        assert label == "review"
        assert "invalid" in explanation
