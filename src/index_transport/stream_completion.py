"""Use the installed OpenAI SDK to collect SSE for non-streaming PDF clients."""
import inspect
from openai import APIStatusError, APITimeoutError, InternalServerError


def collect_completion(client, payload):
    parameters = inspect.signature(client.chat.completions.stream).parameters
    known = {k:v for k,v in payload.items() if k in parameters and not k.startswith('extra_') and k != 'timeout'}
    extra = {k:v for k,v in payload.items() if k not in known and k != 'stream'}
    try:
        with client.chat.completions.stream(**known, extra_body=extra) as events:
            result = events.get_final_completion()
        if not result.choices or any(choice.finish_reason is None for choice in result.choices):
            raise ValueError('Upstream stream ended without a completion finish reason')
        return 200, result.model_dump_json(exclude_none=True).encode(), None
    except APIStatusError as exc:
        return exc.status_code, exc.response.content, exc.response.headers.get('Retry-After')
    except (APITimeoutError, InternalServerError):
        return 502, b'{"error":"Upstream request failed"}', None
