"""Discover chat models and circuit-break individual fallback candidates."""
from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import re
import threading
import time


RETRYABLE_STATUSES = (500, 502, 503, 504)
_SIZE = re.compile(r"(?i)(?<![a-z0-9])(\d+(?:\.\d+)?)\s*b(?![a-z0-9])")


def _size(model):
    match = _SIZE.search(model)
    return float(match.group(1)) if match else None


def _family(model):
    match = _SIZE.search(model)
    return model[:match.start()].rstrip("-_/ .").casefold() if match else None


def retry_after_seconds(value):
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        try:
            return max(0.0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError):
            return None


def chat_models(payload):
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise ValueError("Model list response has no data array")
    models, seen = [], set()
    for item in data:
        if not isinstance(item, dict):
            continue
        model = item.get("id")
        if not isinstance(model, str) or not model or model in seen:
            continue
        if item.get("type", "chat") not in ("chat", "model"):
            continue
        kind = item.get("kind")
        if kind and kind != "chat":
            continue
        inputs = item.get("input_modalities", item.get("inputModalities"))
        outputs = item.get("output_modalities", item.get("outputModalities"))
        modalities = item.get("modalities")
        if isinstance(modalities, dict):
            if inputs is None:
                inputs = modalities.get("input")
            if outputs is None:
                outputs = modalities.get("output")
        if inputs is not None and "text" not in inputs:
            continue
        if outputs is not None and "text" not in outputs:
            continue
        seen.add(model)
        models.append(item)
    if not models:
        raise ValueError("Model list contains no text chat models")
    return models


def _vision(item):
    capabilities = item.get("capabilities")
    return bool(item.get("vision") or (isinstance(capabilities, dict) and capabilities.get("vision")))


def requires_vision(payload):
    messages = payload.get("messages") if isinstance(payload, dict) else None
    if not isinstance(messages, list):
        return False
    for message in messages:
        if not isinstance(message, dict) or not isinstance(message.get("content"), list):
            continue
        for part in message["content"]:
            if isinstance(part, dict) and part.get("type") == "image_url":
                return True
    return False


class ModelRouter:
    def __init__(self, api_base, client, refresh_seconds=300, backoff_seconds=60,
                 max_backoff_seconds=900, clock=None, aliases=None, api_key=None):
        if refresh_seconds < 0 or backoff_seconds < 0 or max_backoff_seconds < backoff_seconds:
            raise ValueError("Invalid model refresh/backoff budget")
        self.url = api_base.rstrip("/") + "/models"
        self.client = client
        self.aliases = aliases
        self.headers = {"User-Agent": "Index-Translate-Client/1.0"}
        if api_key:
            self.headers["Authorization"] = "Bearer " + api_key
        self.refresh_seconds = refresh_seconds
        self.backoff_seconds = backoff_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self.clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._models = []
        self._loaded = False
        self._last_attempt = self.clock()
        self._refresh_error = None
        self._circuits = {}
        self._successes = Counter()
        self._probing = set()
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self.refresh()
        if self.refresh_seconds:
            self._thread = threading.Thread(target=self._refresh_loop, name="index-model-refresh", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _refresh_loop(self):
        while not self._stop.wait(self.refresh_seconds):
            self.refresh_if_due()

    def refresh_if_due(self, now=None):
        now = self.clock() if now is None else now
        with self._lock:
            if self._last_attempt is not None and now - self._last_attempt < self.refresh_seconds:
                return False
            self._last_attempt = now
        return self.refresh(now)

    def refresh(self, now=None):
        try:
            response = self.client.get(self.url, headers=self.headers, timeout=10)
            if response.status_code != 200:
                raise RuntimeError("Model list returned HTTP " + str(response.status_code))
            models = chat_models(response.json())
            if self.aliases is not None:
                models = self.aliases.rewrite_models(models)
        except Exception as exc:
            with self._lock:
                self._refresh_error = type(exc).__name__ + ": " + str(exc)
            return False
        with self._lock:
            current = {item["id"] for item in self._models}
            for model in current - {item["id"] for item in models}:
                self._circuits.pop(model, None)
            self._models = models
            self._loaded = True
            self._last_attempt = self.clock() if now is None else now
            self._refresh_error = None
        return True

    def models(self):
        with self._lock:
            if self._loaded:
                return list(self._models)
        self.refresh_if_due()
        with self._lock:
            return list(self._models) if self._loaded else None

    def _candidates_locked(self, requested, require_vision):
        requested_size, requested_family = _size(requested), _family(requested)
        if requested_size is None or requested_family is None:
            return [requested]
        smaller = []
        for item in self._models:
            model = item["id"]
            size = _size(model)
            if model == requested or size is None or size >= requested_size or _family(model) != requested_family:
                continue
            if require_vision and not _vision(item):
                continue
            smaller.append((size, model))
        smaller.sort(key=lambda entry: (-entry[0], entry[1]))
        return [requested] + [model for _, model in smaller]

    def attempt_order(self, requested, require_vision=False, now=None):
        now = self.clock() if now is None else now
        with self._lock:
            eligible, next_retry = [], None
            for model in self._candidates_locked(requested, require_vision):
                retry_at = self._circuits.get(model, {}).get("retry_at", 0)
                if retry_at <= now:
                    eligible.append(model)
                else:
                    next_retry = retry_at if next_retry is None else min(next_retry, retry_at)
            return eligible, next_retry

    def reserve_probe(self, model, now=None):
        now = self.clock() if now is None else now
        with self._lock:
            circuit = self._circuits.get(model, {})
            if circuit.get("retry_at", 0) > now or model in self._probing:
                return False
            if model in self._circuits:
                self._probing.add(model)
            return True

    def release_probe(self, model):
        with self._lock:
            self._probing.discard(model)

    def record_success(self, model, now=None):
        now = self.clock() if now is None else now
        with self._lock:
            self._circuits.pop(model, None)
            self._probing.discard(model)
            self._successes[model] += 1

    def record_failure(self, model, retry_after=None, now=None):
        now = self.clock() if now is None else now
        with self._lock:
            self._successes[model] = 0
            failures = self._circuits.get(model, {}).get("failures", 0) + 1
            delay = min(self.backoff_seconds * (2 ** min(failures - 1, 30)), self.max_backoff_seconds)
            retry_after = retry_after_seconds(retry_after)
            if retry_after is not None:
                delay = max(delay, retry_after)
            self._circuits[model] = {"failures": failures, "retry_at": now + delay}
            self._probing.discard(model)
            return delay

    def snapshot(self):
        now = self.clock()
        with self._lock:
            return {
                "loaded": self._loaded,
                "refresh_in_seconds": max(0, self._last_attempt + self.refresh_seconds - now)
                if self._last_attempt is not None else 0,
                "refresh_error": self._refresh_error,
                "models": [item["id"] for item in self._models],
                "probing": sorted(self._probing),
                "successes": dict(sorted(self._successes.items())),
                "circuits": {
                    model: {"failures": state["failures"],
                            "retry_in_seconds": max(0, state["retry_at"] - now)}
                    for model, state in sorted(self._circuits.items())
                },
            }
