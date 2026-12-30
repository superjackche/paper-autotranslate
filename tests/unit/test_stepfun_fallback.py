"""Semantic-fallback tests for the patched StepFun reviewer.

The reviewer lives inside the paper-v5 app image, so run this test in the
built job and API images:

    podman run --rm -v "$PWD/paper-v5/tests:/tests:ro" \
      --entrypoint /app/.venv/bin/python \
      localhost/paper-auto-v5-app:<image> /tests/test_stepfun_fallback.py
"""

import json
import unittest

try:
    import httpx

    from paper_auto.providers.index import ReviewBudget, ReviewRequest
    from paper_auto.providers.stepfun import StepFunReviewer
except ModuleNotFoundError as exc:  # Host python is not inside the app image.
    raise unittest.SkipTest(f"run inside the paper-v5 app image: {exc}") from exc


class SemanticFallbackTest(unittest.TestCase):
    def test_primary_semantic_failure_uses_combined_errors_on_fallback(self):
        calls = {"primary": [], "fallback": []}

        def answer(segment_id, target):
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps({
                    "segment_id": segment_id,
                    "decision": "revise",
                    "target": target,
                    "issues": ["test"],
                }, ensure_ascii=False)}}]},
            )

        def handler(request):
            payload = json.loads(request.read())["messages"][1]["content"]
            body = json.loads(payload)
            if request.url.host == "primary.test":
                calls["primary"].append(body)
                return answer(body["segment_id"], "我们测量。")
            calls["fallback"].append(body)
            if len(calls["fallback"]) == 1:
                return answer(body["segment_id"], "我们测量 NOT m BAD。")
            return answer(body["segment_id"], "我们测量 NOT m。")

        def validator(target):
            errors = []
            if "NOT" not in target:
                errors.append("语义错误 NOT 缺失")
            if "m" not in target:
                errors.append("语义错误 m 缺失")
            if "BAD" in target:
                errors.append("语义错误 禁止 BAD")
            return errors

        client = httpx.Client(transport=httpx.MockTransport(handler))
        reviewer = StepFunReviewer(
            "https://primary.test/v1", "primary-key",
            fallback_base_url="https://fallback.test/v1",
            fallback_api_key="fallback-key",
            fallback_model="fallback-model",
            client=client,
        )
        request = ReviewRequest(
            "s1", "We do NOT measure m.", "我们测量。", ["seed_original_error"],
        )
        response = reviewer.review_or_block(request, ReviewBudget(), validator)

        self.assertEqual(response.target, "我们测量 NOT m。")
        self.assertEqual(len(calls["primary"]), 2)
        self.assertEqual(len(calls["fallback"]), 2)
        self.assertEqual(calls["fallback"][0]["errors"], [
            "seed_original_error", "语义错误 NOT 缺失", "语义错误 m 缺失",
        ])
        self.assertEqual(calls["fallback"][1]["errors"], [
            "seed_original_error", "语义错误 NOT 缺失", "语义错误 m 缺失", "语义错误 禁止 BAD",
        ])


if __name__ == "__main__":
    unittest.main()
