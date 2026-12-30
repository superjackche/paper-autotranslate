from types import SimpleNamespace
from tests.unit.test_provider_router import provider, SEGMENT, MODELS


def test_primary_circuit_recovers(tmp_path, monkeypatch):
    index, client = provider(tmp_path)
    clock = [0.0]
    index.clock = index.router.clock = lambda: clock[0]
    monkeypatch.setattr("paper_auto.providers.index.time.sleep",
                        lambda delay: clock.__setitem__(0, clock[0]+delay))
    with index:
        index.router.record_failure(MODELS[0])
        index.translate([SEGMENT], SimpleNamespace(model_policy='primary'))
    assert clock[0] == index.policy.backoff_seconds
    assert client.calls == [MODELS[0]]
