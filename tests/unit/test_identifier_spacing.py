import hashlib
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from paper_auto.quality.scientific import check_scientific
from tests.unit.test_provider_router import MODELS, provider


@pytest.mark.parametrize("key", ["https://example.org/10.1234/abc", "10.1234/abc"])
@pytest.mark.parametrize("suffix", ["。", "（访问）", "，详见", "/changed。", ".html。"])
def test_preserve_literal_identifier(
    tmp_path: Path, key: str, suffix: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = f"See {key}."
    raw = f"参见 {key}{suffix}"
    index, client = provider(tmp_path)

    def post(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "model": MODELS[0], "choices": [{"message": {"content": raw}}],
        })

    monkeypatch.setattr(client, "post", post)
    with index:
        row = index.translate([SimpleNamespace(id="s", source=source)],
                              SimpleNamespace(model_policy="primary"))[0]
    errors = check_scientific(source, row.target, protected=[]).errors
    if suffix.startswith(("/", ".")):
        assert row.target == raw
        assert errors
    else:
        assert row.target == f"参见 {key} {suffix}"
        assert not errors
        assert row.provenance["model_event"]["raw_target_sha256"] == hashlib.sha256(
            raw.encode()
        ).hexdigest()
    assert row.provenance["target_sha256"] == hashlib.sha256(row.target.encode()).hexdigest()
