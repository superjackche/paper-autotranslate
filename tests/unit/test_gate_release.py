from pathlib import Path

import pytest

from paper_auto.providers.index import ModelUnavailable
from tests.unit.test_provider_router import MODELS, SEGMENT, provider


def test_quality_fallback_releases_only_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    index, client = provider(tmp_path, failure=MODELS[0])
    gate = index.admission
    gate.limit = gate.maximum = 1
    gate.backoff = gate.interval = 0
    enter = gate.enter

    def checked_enter() -> float:
        assert gate.active == 0, "fallback would deadlock at capacity"
        return enter()

    monkeypatch.setattr(gate, "enter", checked_enter)
    monkeypatch.setattr("paper_auto.providers.index.time.sleep", lambda _: None)
    with index:
        row = index._translate_one(SEGMENT, "quality", "gate")
    assert gate.completed == gate.admitted == 2
    assert gate.active == 0
    assert client.calls[-1] == MODELS[1]
    assert row["quality_flags"] == ["degraded_model"]


def test_babeldoc_respects_primary(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from paper_auto.engines.babeldoc import make_translator

    index, client = provider(tmp_path, models=MODELS[1:])
    with index:
        adapter = make_translator(index, tmp_path, set(), MODELS[0],
                                  SimpleNamespace(model_policy="primary"))
        with pytest.raises(ModelUnavailable, match="primary_unavailable"):
            adapter.do_translate("Scientific sentence.")
    assert not client.calls


def test_primary_refuses_wrong_upstream_model(tmp_path: Path) -> None:
    index, client = provider(tmp_path, actual=MODELS[1])
    with index:
        row = index._translate_one(SEGMENT, "primary", "pin")
    assert row["status"] == "failed"
    assert row["target"] is None
    assert client.calls == [MODELS[0]]


def test_repeated_babeldoc_text_uses_one_translation(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from paper_auto.engines.babeldoc import make_translator

    index, client = provider(tmp_path)
    index.admission.interval = 0
    with index, ThreadPoolExecutor(4) as pool:
        adapter = make_translator(index, tmp_path, set(), MODELS[0])
        targets = list(pool.map(adapter.do_translate, ["Scientific sentence."] * 8))
    assert len(set(targets)) == 1
    assert client.calls == [MODELS[0]]


def test_primary_waits_for_shared_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    index, client = provider(tmp_path, failure=MODELS[0])
    index.admission.backoff = index.admission.interval = 0
    snapshots = iter([
        {"circuits": {MODELS[0]: {"retry_in_seconds": 118}}},
        {"probing": [MODELS[0]]},
        {},
    ])
    delays = []

    def snapshot(url: str, **kwargs: object) -> httpx.Response:
        assert url.endswith("/admission")
        state = next(snapshots)
        if not state:
            client.failure = None
        return httpx.Response(200, json={"models": state})

    def wait(seconds: float) -> None:
        assert index.admission.active == 0
        delays.append(seconds)

    monkeypatch.setattr(client, "get", snapshot)
    monkeypatch.setattr("paper_auto.providers.index.time.sleep", wait)
    with index:
        row = index._translate_one(SEGMENT, "primary", "retry")
    assert row["status"] == "succeeded"
    assert client.calls == [MODELS[0], MODELS[0]]
    assert 118 in delays
    assert index.admission.completed == index.admission.admitted == 2
