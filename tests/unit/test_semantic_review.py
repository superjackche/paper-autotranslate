from __future__ import annotations

import json
import httpx
from paper_auto.providers.stepfun import StepFunReviewer


def _mock_reviewer(response_payload: dict | None, status_code: int = 200) -> StepFunReviewer:
    def handler(request: httpx.Request) -> httpx.Response:
        if status_code != 200:
            return httpx.Response(status_code, json={"error": "upstream"})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(response_payload, ensure_ascii=False)}}]},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return StepFunReviewer("http://mock.local/v1", "k", model="step-5", client=client)


def test_semantic_review_accepts_valid_patch_and_rejects_broken_anchors() -> None:
    rev = _mock_reviewer(
        {
            "patches": [
                {
                    "id": "s1",
                    "target": "在训练期间，我们采用了值为{v0}的标签平滑技术。这会损害困惑度（使困惑度升高），但能够提升准确率。",
                    "reason": "fix polarity inversion",
                },
                {
                    "id": "s2",
                    "target": "漏掉了占位符的错误补丁。",
                    "reason": "bad patch dropping {v0}",
                },
                {
                    "id": "s3",
                    "target": "修复了圆点列表项。",
                    "reason": "bullet item",
                },
            ]
        }
    )
    items = [
        {"id": "s1", "source": "Label smoothing {v0}. This hurts perplexity.", "target": "标签平滑{v0}。这会降低困惑度。"},
        {"id": "s2", "source": "Value {v0} is large.", "target": "值{v0}很大。"},
        {"id": "s3", "source": "• First bullet item.", "target": "• 第一条。"},
    ]
    patches = rev.review_semantic_batch(items)
    assert "s1" in patches and "损害困惑度" in patches["s1"]
    assert "s2" not in patches  # rejected because {v0} was dropped
    assert patches["s3"].startswith("• ")  # leading bullet preserved


def test_semantic_review_gracefully_returns_empty_on_http_error() -> None:
    rev = _mock_reviewer(None, status_code=503)
    patches = rev.review_semantic_batch([{"id": "s1", "source": "Hello world.", "target": "你好世界。"}])
    assert patches == {}


def test_default_reviewer_accepts_direct_api_key_env(monkeypatch) -> None:
    from paper_auto.job_runner import JobRuntime

    monkeypatch.delenv("PAPER_AUTO_STEPFUN_KEY_FILE", raising=False)
    monkeypatch.delenv("PAPER_AUTO_STEPFUN_FALLBACK_BASE_URL", raising=False)
    monkeypatch.delenv("PAPER_AUTO_STEPFUN_FALLBACK_KEY_FILE", raising=False)
    monkeypatch.delenv("PAPER_AUTO_STEPFUN_FALLBACK_API_KEY", raising=False)
    monkeypatch.setenv("PAPER_AUTO_STEPFUN_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setenv("PAPER_AUTO_STEPFUN_API_KEY", "sk-test-direct-key")
    monkeypatch.setenv("PAPER_AUTO_STEPFUN_MODEL", "gpt-4o-mini")
    reviewer = JobRuntime._default_reviewer(None)
    assert reviewer is not None
    assert reviewer._primary.api_key == "sk-test-direct-key"
    assert reviewer._primary.model == "gpt-4o-mini"
