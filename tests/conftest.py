import pytest


@pytest.fixture(autouse=True)
def _no_real_call_budget(monkeypatch):
    """The monthly call cap reads the repo's real ledger; a busy month must not fail unrelated tests (25 Nov 2026)."""
    from engine import llm
    monkeypatch.setattr(llm, "month_calls", lambda *a, **k: 0)


@pytest.fixture(autouse=True)
def _scratch_state(tmp_path, monkeypatch):
    """Tests never write the repo's real state: CI committed thousands of 2099-* test lines into state/log.jsonl
    (3 Dec 2026). Tests that need their own state dir still set config.STATE themselves."""
    from engine import config
    monkeypatch.setattr(config, "STATE", tmp_path / "_state")
