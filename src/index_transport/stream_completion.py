"""Use the installed OpenAI SDK to collect SSE for non-streaming PDF clients."""
import inspect
import os
import re
import time

import httpx

_DEGENERATE_REPEAT_RE = re.compile(r"(.{2,40}?)\1{7,}", re.S)


def _has_degenerate_repetition(text: str) -> bool:
    if len(text) < 240:
        return False
    tail = text[-400:]
    if _DEGENERATE_REPEAT_RE.search(tail):
        return True
    if len(tail) >= 240 and len(set(tail[-240:])) <= 4:
        return True
    return False


def collect_completion(client, payload):
    from openai import APIStatusError, APITimeoutError, InternalServerError
    idle_timeout = float(os.environ.get("INDEX_STREAM_IDLE_TIMEOUT", "25"))
    max_seconds = float(os.environ.get("INDEX_STREAM_MAX_SECONDS", "75"))
    default_max_tokens = int(os.environ.get("INDEX_STREAM_DEFAULT_MAX_TOKENS", "4096"))

    effective_payload = dict(payload)
    if default_max_tokens > 0 and "max_tokens" not in effective_payload and "max_completion_tokens" not in effective_payload:
        effective_payload["max_tokens"] = default_max_tokens

    stream_client = client
    if idle_timeout > 0 and hasattr(client, "with_options"):
        stream_client = client.with_options(
            timeout=httpx.Timeout(connect=10.0, read=idle_timeout, write=30.0, pool=10.0)
        )

    parameters = inspect.signature(stream_client.chat.completions.stream).parameters
    known = {
        k: v for k, v in effective_payload.items()
        if k in parameters and not k.startswith("extra_") and k != "timeout"
    }
    extra = {k: v for k, v in effective_payload.items() if k not in known and k != "stream"}

    started = time.monotonic()
    chunks = []
    char_count = 0
    try:
        with stream_client.chat.completions.stream(**known, extra_body=extra) as events:
            for event in events:
                if max_seconds > 0 and (time.monotonic() - started) > max_seconds:
                    return 502, b'{"error":"Upstream stream exceeded max duration"}', None
                delta = getattr(event, "delta", None)
                if isinstance(delta, str) and delta:
                    chunks.append(delta)
                    char_count += len(delta)
                    if char_count >= 240 and (len(chunks) % 16 == 0):
                        if _has_degenerate_repetition("".join(chunks[-120:])):
                            return 502, b'{"error":"Upstream stream degenerate repetition"}', None
            result = events.get_final_completion()
        if not result.choices or any(choice.finish_reason is None for choice in result.choices):
            raise ValueError("Upstream stream ended without a completion finish reason")
        return 200, result.model_dump_json(exclude_none=True).encode(), None
    except APIStatusError as exc:
        return exc.status_code, exc.response.content, exc.response.headers.get("Retry-After")
    except (APITimeoutError, InternalServerError, httpx.TimeoutException):
        return 502, b'{"error":"Upstream request failed"}', None
