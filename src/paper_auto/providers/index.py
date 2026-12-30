"""Deployment-configured Index model routing and fsynced provider evidence."""

import hashlib
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field

from index_transport.admission import AdmissionGate
from index_transport.model_fallback import ModelRouter, _family, _size


class PolicyError(RuntimeError):
    pass


class ModelUnavailable(PolicyError):
    pass


class ReviewRejected(PolicyError):
    pass


class IndexModelPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    model_family: str
    preferred_size_b: float = Field(gt=0)
    fallback_sizes_b: list[float] = Field(default_factory=list)
    preview_sizes_b: list[float] = Field(default_factory=list)
    long_context_candidates: list[str] = Field(default_factory=list)
    preferred_model_id: str | None = None
    refresh_seconds: float = Field(default=300, gt=0)
    backoff_seconds: float = Field(default=60, ge=0)
    max_backoff_seconds: float = Field(default=900, ge=0)
    startup_timeout_seconds: float = Field(default=30, gt=0)


@dataclass(frozen=True)
class Route:
    model: str
    size_b: float
    role: str
    degraded: bool


@dataclass
class Translation:
    id: str
    target: str
    provenance: dict | None = None


@dataclass(frozen=True)
class ReviewRequest:
    segment_id: str
    source: str
    target: str
    errors: list[str]
    anchors: dict[str, str] | None = None


@dataclass(frozen=True)
class ReviewResponse:
    segment_id: str
    decision: str
    target: str
    issues: list[str]
    actual_model: str | None
    latency_ms: int
    normalization: dict | None = None


@dataclass
class ReviewBudget:
    maximum_segments: int = int(os.environ.get("PAPER_AUTO_REVIEW_MAX_SEGMENTS", "200"))
    maximum_characters: int = int(os.environ.get("PAPER_AUTO_REVIEW_MAX_CHARACTERS", "120000"))
    reviewed: set[str] = field(default_factory=set)
    characters: int = 0

    def admit(self, request: ReviewRequest) -> None:
        if request.segment_id in self.reviewed:
            raise PolicyError("segment_already_reviewed")
        if len(self.reviewed) >= self.maximum_segments:
            raise PolicyError("review_budget_exceeded")
        if self.characters + len(request.source) > self.maximum_characters:
            raise PolicyError("review_budget_exceeded")
        self.reviewed.add(request.segment_id)
        self.characters += len(request.source)


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".part")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":")).encode()).hexdigest()


def is_preferred_model(model: str | None, policy: IndexModelPolicy) -> bool:
    return bool(model and _size(model) == policy.preferred_size_b
                and _family(model) == policy.model_family.casefold())


def redo_delay_seconds(generation: int) -> int:
    return min(60 * 2 ** min(max(generation, 1) - 1, 4), 900)


class IndexProvider:
    """One independent fsynced batch event precedes every Translation return."""

    def __init__(
        self, bridge_url: str, policy: IndexModelPolicy, *, client: httpx.Client | None = None,
        work_dir: Path | None = None, token: str | None = None,
        admission: AdmissionGate | None = None, clock=time.monotonic,
        max_workers: int = 16,
        read_timeout: float = 120,
    ):
        if isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers < 1:
            raise ValueError("max_workers must be a positive integer")
        if not bridge_url.startswith(("http://", "https://")):
            raise ValueError("Index bridge URL must be HTTP(S)")
        self.bridge_url = bridge_url.rstrip("/")
        self.policy = policy
        self.work_dir = Path(work_dir) if work_dir else None
        pool_limit = max(32, max_workers * 2)
        self.client = client or httpx.Client(
            timeout=httpx.Timeout(30, read=read_timeout),
            limits=httpx.Limits(max_connections=pool_limit, max_keepalive_connections=pool_limit),
            trust_env=False,
        )
        self.owns_client = client is None
        self.max_workers = max_workers
        self.clock = clock
        self.router = ModelRouter(
            self.bridge_url.removesuffix("/v1"), self.client, refresh_seconds=policy.refresh_seconds,
            backoff_seconds=policy.backoff_seconds,
            max_backoff_seconds=max(policy.backoff_seconds, policy.max_backoff_seconds),
            clock=clock,
        )
        default_qps = max(1.0, float(os.environ.get("PAPER_AUTO_INDEX_QPS", "15")))
        default_backoff = max(0.0, float(os.environ.get("PAPER_AUTO_INDEX_CLIENT_BACKOFF", "2")))
        self.admission = admission or AdmissionGate(
            max_workers, 1, default_qps, default_backoff, 3
        )
        self._native_long = False
        self._paper_glossary_cache: dict[str, str] | None = None
        try:
            self.router.start()
            self._wait_for_catalog()
        except ModelUnavailable:
            self.router.stop()
            if self.owns_client:
                self.client.close()
            raise

    def _wait_for_catalog(self) -> None:
        started = time.monotonic()
        while not self._loaded(self.router):
            remaining = self.policy.startup_timeout_seconds - (time.monotonic() - started)
            if remaining <= 0:
                raise ModelUnavailable("catalog_startup_timeout")
            time.sleep(min(1, remaining))
            if time.monotonic() - started < self.policy.startup_timeout_seconds:
                self.router.refresh()

    @staticmethod
    def _loaded(router: ModelRouter) -> bool:
        with router._lock:
            return router._loaded

    def close(self) -> None:
        self.router.stop()
        if self.owns_client:
            self.client.close()

    def __enter__(self) -> "IndexProvider":
        return self

    def __exit__(self, *_):
        self.close()

    def _resolve(self, size: float) -> str | None:
        candidates = [
            row for row in self.router.models() or []
            if _family(row["id"]) == self.policy.model_family.casefold()
            and _size(row["id"]) == size
        ]
        preferred = self.policy.preferred_model_id
        if len(candidates) > 1:
            if preferred not in {row["id"] for row in candidates}:
                raise PolicyError("model_catalog_ambiguous")
            candidates = [row for row in candidates if row["id"] == preferred]
        if not candidates:
            return None
        return candidates[0]["id"]

    def route(self, mode: str) -> Route | None:
        if mode not in {"quality", "primary", "preview"}:
            raise ValueError("Unknown model policy")
        preferred = self._resolve(self.policy.preferred_size_b)
        if preferred:
            eligible, _ = self.router.attempt_order(preferred)
            if preferred in eligible:
                return Route(preferred, self.policy.preferred_size_b, "preferred", False)
        if mode == "primary":
            return None
        sizes = (self.policy.preview_sizes_b if mode == "preview"
                 else self.policy.fallback_sizes_b)
        for size in sizes:
            if mode == "preview" and size == self.policy.preferred_size_b:
                continue
            model = self._resolve(size)
            if model:
                eligible, _ = self.router.attempt_order(model)
                if eligible:
                    return Route(model, size, "preview" if mode == "preview" else "fallback", True)
        return None

    def catalog_snapshot(self) -> dict:
        return {"policy": self.policy.model_dump(mode="json"), **self.router.snapshot()}

    def _with_paper_glossary(self, context):
        if getattr(context, "paper_glossary", None) is not None or self.work_dir is None:
            return context
        if self._paper_glossary_cache is None:
            gp = self.work_dir / "paper-glossary.json"
            if gp.is_file():
                try:
                    loaded_g = json.loads(gp.read_text(encoding="utf-8"))
                    terms = loaded_g.get("terms") if isinstance(loaded_g, dict) else None
                    self._paper_glossary_cache = terms if isinstance(terms, dict) else {}
                except Exception:
                    self._paper_glossary_cache = {}
            else:
                self._paper_glossary_cache = {}
        if not self._paper_glossary_cache:
            return context
        from types import SimpleNamespace
        attrs = {}
        for attr in dir(context):
            if attr.startswith("_"):
                continue
            try:
                val = getattr(context, attr)
            except Exception:
                continue
            if not callable(val):
                attrs[attr] = val
        attrs["paper_glossary"] = self._paper_glossary_cache
        return SimpleNamespace(**attrs)

    def enable_native_long(self, probe_passed: bool) -> bool:
        candidates = set(self.policy.long_context_candidates)
        advertised = {row["id"] for row in self.router.models() or []}
        self._native_long = bool(probe_passed and candidates & advertised)
        return self._native_long

    def translate_text(self, text: str) -> str:
        translated = self.translate([_Segment("single", text)])
        return translated[0].target

    def translate(self, segments: Iterable, context=None) -> list[Translation]:
        segments = list(segments)
        if not segments:
            return []
        mode = getattr(context, "model_policy", "quality") if context else "quality"
        batch_id = uuid4().hex
        if len(segments) == 1:
            rows = [self._translate_one(segments[0], mode, batch_id, context)]
        else:
            with ThreadPoolExecutor(
                max_workers=min(self.max_workers, len(segments)),
                thread_name_prefix="index-translate",
            ) as executor:
                futures = [
                    executor.submit(self._translate_one, segment, mode, batch_id, context)
                    for segment in segments
                ]
                rows = [future.result() for future in futures]
        event = {
            "schema_version": "1.0", "batch_id": batch_id,
            "status": "succeeded" if all(row["status"] == "succeeded" for row in rows) else "failed",
            "requested_model": [row["requested_model"] for row in rows],
            "actual_model": [row["actual_model"] for row in rows],
            "occurrences": rows, "created_at": utc_now(),
        }
        if self.work_dir:
            atomic_json(self.work_dir / "model-events" / f"{batch_id}.json", event)
        if event["status"] != "succeeded":
            failed_row = next((row for row in rows if row.get("status") != "succeeded"), None)
            if failed_row is None:
                raise ModelUnavailable("unknown_route_reason")
            reason = str(failed_row.get("route_reason") or "unknown_route_reason")
            details = []
            if failed_row.get("http_status") is not None:
                details.append(f"status={failed_row['http_status']}")
            if failed_row.get("requested_model"):
                details.append(f"model={failed_row['requested_model']}")
            if failed_row.get("latency_ms"):
                details.append(f"latency_ms={failed_row['latency_ms']}")
            suffix = f" ({', '.join(details)})" if details else ""
            raise ModelUnavailable(f"{reason}{suffix}")
        return [Translation(segment.id, row["target"], row) for segment, row in zip(segments, rows, strict=True)]

    def _translate_one(self, segment, mode: str, batch_id: str, context=None) -> dict:
        started = self.clock()
        route = self.route(mode)
        if route is None and mode == "primary":
            # A catalog miss is permanent for this call. An open circuit
            # has a retry time. Wait outside the request admission gate.
            preferred = self._resolve(self.policy.preferred_size_b)
            circuits = self.router.snapshot()["circuits"]
            if preferred and preferred in circuits:
                delay = circuits[preferred]["retry_in_seconds"]
                if 0 < delay <= self.policy.max_backoff_seconds:
                    time.sleep(delay)
                route = self.route(mode)
        if route is None:
            row = {"occurrence_id": getattr(segment, "occurrence_id", segment.id),
                   "segment_id": segment.id, "requested_model": self.policy.preferred_model_id,
                   "actual_model": None, "route_reason": "primary_unavailable" if mode == "primary" else "models_unavailable",
                   "status": "unavailable", "target": None, "quality_flags": ["model_unverified"],
                   "latency_ms": 0}
            return row
        return self._request_route(segment, mode, batch_id, context, route, started)

    def _wait_for_bridge(self, model: str) -> None:
        """Do not spend the remaining attempts while the shared circuit is open."""
        remaining = self.policy.max_backoff_seconds
        while remaining > 0:
            try:
                response = self.client.get(
                    self.bridge_url.removesuffix("/v1") + "/admission", timeout=5
                )
                if not response.is_success:
                    return
                state = response.json()["models"]
                circuit = state.get("circuits", {}).get(model, {})
                delay = float(circuit.get("retry_in_seconds", 0))
                if model in state.get("probing", []):
                    delay = max(1.0, delay)
            except (httpx.HTTPError, TypeError, ValueError, KeyError, AttributeError):
                return
            if delay <= 0:
                return
            time.sleep(min(delay, remaining))
            remaining -= delay

    def _request_route(
        self, segment: object, mode: str, batch_id: str, context: object,
        route: Route, started: float,
    ) -> dict:
        status, retry_after = 502, None
        last_http_status: int | None = None
        try:
            payload = None
            raw_target = None
            actual = None
            max_attempts = 6 if mode == "primary" else 5
            for attempt in range(max_attempts):
                if attempt:
                    time.sleep(min(16.0, 2.0 * (2 ** (attempt - 1))))
                    if mode == "primary":
                        self._wait_for_bridge(route.model)
                self.admission.enter()
                upstream_started = time.monotonic()
                status, retry_after = 502, None
                try:
                    response = self.client.post(
                        self.bridge_url + "/v1/chat/completions",
                        headers={"X-Index-Route": "exact"},
                        json={"model": route.model, "messages": [
                            {"role": "user", "content": _translation_prompt(segment, self._with_paper_glossary(context))}
                        ], "temperature": 0.0, "stream": False},
                    )
                    status = response.status_code
                    last_http_status = status
                    retry_after = response.headers.get("Retry-After")
                    if mode == "primary" and status in {429, 500, 502, 503, 504} and attempt < max_attempts - 1:
                        continue
                except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError):
                    if attempt == max_attempts - 1:
                        raise
                    continue
                finally:
                    self.admission.leave(status, retry_after, time.monotonic() - upstream_started)
                if not response.is_success:
                    raise httpx.HTTPStatusError(
                        "Index bridge error", request=httpx.Request("POST", self.bridge_url),
                        response=response,
                    )
                payload = response.json()
                actual = payload.get("model") if isinstance(payload.get("model"), str) and payload.get("model") else None
                if actual and actual != route.model:
                    raise ValueError("Unexpected upstream translation model")
                try:
                    raw_target = _completion_target(payload, segment.source)
                except ValueError as exc:
                    if str(exc) in {"Degenerate thinking output", "Hallucinated refusal output"} and attempt < 2:
                        continue
                    raise
                break
            status, retry_after = response.status_code, response.headers.get("Retry-After")
            assert raw_target is not None
            target = _space_identifiers(segment.source, raw_target)
            evidence = {"batch_id": batch_id, "model": actual}
            if target != raw_target:
                evidence["raw_target_sha256"] = hashlib.sha256(raw_target.encode()).hexdigest()
                evidence["formatting"] = "identifier_spacing"
            quality = ["degraded_model"] if route.degraded else []
            if not actual:
                quality.append("model_unverified")
            row = {
                "occurrence_id": getattr(segment, "occurrence_id", segment.id),
                "segment_id": segment.id, "source_sha256": hashlib.sha256(segment.source.encode()).hexdigest(),
                "target_sha256": hashlib.sha256(target.encode()).hexdigest(),
                "target": target, "provider": "index", "requested_model": route.model,
                "actual_model": actual, "route_reason": "primary_unavailable" if route.degraded else "preferred_available",
                "quality_flags": quality, "status": "succeeded", "validation_status": "manual_review" if not actual else "passed",
                "latency_ms": int((self.clock() - started) * 1000), "model_event": evidence,
            }
            self.router.record_success(route.model)
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            self.router.record_failure(route.model, retry_after)
            http_status = (
                exc.response.status_code
                if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None
                else last_http_status
            )
            row = {"occurrence_id": getattr(segment, "occurrence_id", segment.id),
                   "segment_id": segment.id, "requested_model": route.model, "actual_model": None,
                   "route_reason": type(exc).__name__, "status": "failed", "target": None,
                   "quality_flags": ["model_unverified"],
                   "latency_ms": int((self.clock() - started) * 1000)}
            if http_status is not None:
                row["http_status"] = http_status

        # A fallback needs a fresh FIFO ticket. Never wait while holding the previous one.
        if row["status"] == "failed" and mode == "quality" and not route.degraded:
            fallback = self.route(mode)
            if fallback and fallback.degraded and fallback.model != route.model:
                return self._request_route(segment, mode, batch_id, context, fallback, started)
        return row

    def provenance(self) -> str:
        return "index"


class _Segment:
    def __init__(self, id: str, source: str):
        self.id, self.source = id, source


def _translation_prompt(segment, context) -> str:
    """Build the actual translation instruction; raw source alone is not a prompt."""
    reference_ids = getattr(context, "reference_segment_ids", frozenset())
    if segment.id in reference_ids:
        return segment.source
    domain = getattr(context, "domain", None)
    instruction = getattr(domain, "prompt", None) or (
        "Translate the supplied academic segment into Simplified Chinese. "
        "Preserve scientific meaning, numerical values, units, formulas, placeholders, "
        "identifiers, URLs, and DOIs exactly."
    )
    source_language = getattr(context, "source_language", "en")
    target_language = getattr(context, "target_language", "zh-CN")
    anchor_order = re.findall(r"\{v\d+\}", segment.source)
    try:
        from paperlocale.contracts import protected_counts
    except ImportError:
        formula_counts = {marker: anchor_order.count(marker)
                          for marker in dict.fromkeys(anchor_order)}
        required_markers = {"formula": formula_counts} if formula_counts else {}
    else:
        required_markers = {
            category: dict(values)
            for category, values in protected_counts(
                segment.source, domain=domain if getattr(domain, "pack_id", None) else None
            ).items()
            if values
        }
    marker_instruction = (
        "\n\nRequired protected source markers and counts: "
        + json.dumps(required_markers, ensure_ascii=False, sort_keys=True)
        + "\nRequired source anchor sequence: "
        + json.dumps(anchor_order, ensure_ascii=False)
        + "\nPreserve every abbreviation, identifier, formula, URL, DOI and anchor exactly "
          "the listed number of times. Numeric values may use equivalent notation such as "
          "10,000/1万 or 1940s/20世纪40年代, but must retain their value and qualifiers. "
          "Units may use equivalent notation but must remain paired."
    )
    anchors = getattr(context, "anchor_text", None) or {}
    # PaperLocale provides a document map. Other callers can pass a flat marker map.
    if isinstance(anchors, dict) and any(isinstance(v, dict) for v in anchors.values()):
        anchors = anchors.get(segment.id, {})
    if isinstance(anchors, dict) and anchors:
        marker_instruction += "\nFixed anchor text: " + json.dumps(anchors, ensure_ascii=False)
    paper_glossary = getattr(context, "paper_glossary", None)
    if isinstance(paper_glossary, dict) and paper_glossary:
        src_cf = segment.source.casefold()
        matched_terms = {
            term: target for term, target in paper_glossary.items()
            if term and term.casefold() in src_cf
        }
        if matched_terms:
            marker_instruction += "\nPreferred paper terminology (use consistently): " + json.dumps(
                matched_terms, ensure_ascii=False, sort_keys=True
            )
    repair = getattr(context, "repair_feedback", None) or {}
    feedback = repair.get(segment.id) if isinstance(repair, dict) else None
    if feedback is None and "previous_target" in repair:
        feedback = repair
    if isinstance(feedback, dict):
        previous_target = feedback.get("previous_target")
        validation_errors = feedback.get("validation_errors") or []
    elif isinstance(feedback, (tuple, list)) and len(feedback) == 2:
        previous_target, validation_errors = feedback
    else:
        previous_target = None
        validation_errors = []
    repair_instruction = ""
    if previous_target is not None or validation_errors:
        anchor_evidence = ""
        if isinstance(anchors, dict) and anchors:
            anchor_evidence = (
                "\nFixed anchor text and source order: "
                + json.dumps({"anchors": anchors, "order": re.findall(r"\{v\d+\}", segment.source)},
                             ensure_ascii=False)
            )
        repair_instruction = (
            "\n\nThis is a directed repair of the previous translation. "
            "The source segment is authoritative. Reproduce every required marker exactly "
            "the listed number of times and preserve the source anchor sequence exactly; "
            "do not preserve errors in the previous target. Preserve the source anchor order "
            "and exact anchor text; do not rename, duplicate, drop, or reorder anchors. "
            "Correct the listed validation failures without changing scientific meaning, "
            "numbers, units, formulas, identifiers, URLs, or DOIs.\n"
            f"Previous target:\n{previous_target or ''}\n"
            f"Validation errors:\n{json.dumps(list(validation_errors), ensure_ascii=False)}"
            f"{anchor_evidence}"
        )
    return (
        f"{instruction}\n\nSource language: {source_language}\n"
        f"Target language: {target_language}"
        f"{marker_instruction}{repair_instruction}\n\n"
        "Return only the complete translated segment, with no explanation or Markdown. "
        "Keep programming source code snippets and raw literal character tables verbatim.\n\n"
        f"Source segment:\n{segment.source}"
    )


def _space_identifiers(source: str, target: str) -> str:
    """Keep translated punctuation outside literal source URLs and DOIs."""
    from ..quality.scientific import DOI_RE, URL_RE

    offsets = set()
    for pattern in (URL_RE, DOI_RE):
        originals = {value.rstrip(".,;)") for value in pattern.findall(source)}
        for match in pattern.finditer(target):
            value = match.group()
            if value.rstrip(".,;)") in originals:
                continue
            for boundary in re.finditer("[。，；：（）]", value):
                if value[:boundary.start()] in originals:
                    offsets.add(match.start() + boundary.start())
                    break
    for offset in sorted(offsets, reverse=True):
        target = target[:offset] + " " + target[offset:]
    return target


_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_THINK_TAG_RE = re.compile(r"</?think>", re.IGNORECASE)
_PLACEHOLDER_STRIP_RE = re.compile(r"\{v\d+\}|</?b\d+>")
_HALLUCINATED_REFUSAL_RE = re.compile(
    r"(?:"
    r"无法翻译.{0,12}(?:源段|源文|源文本|原文|输入|内容).{0,8}(?:为空|不存在|缺失|无内容)"
    r"|(?:源段|源文|源文本|原文|输入).{0,6}为空.{0,12}无法翻译"
    r"|没有(?:提供|可翻译|需要翻译)的?(?:源段|源文|原文|文本|内容)"
    r"|请提供(?:需要|待)翻译的?(?:源段|源文|原文|文本|内容)"
    r"|cannot\s+translate.{0,24}\bempty\b"
    r"|\bsource\s+(?:segment|text)\s+is\s+empty\b"
    r")",
    re.IGNORECASE,
)


def _completion_target(payload: dict, source: str = "") -> str:
    choices = payload.get("choices")
    if not isinstance(choices, list) or len(choices) != 1:
        raise ValueError("Invalid completion choices")
    content = choices[0].get("message", {}).get("content")
    if not isinstance(content, str) or not content:
        raise ValueError("Completion has no text")
    cleaned = content
    if _THINK_TAG_RE.search(content) and not _THINK_TAG_RE.search(source or ""):
        cleaned = _THINK_BLOCK_RE.sub("", content).strip()
        if not cleaned or _THINK_TAG_RE.search(cleaned):
            raise ValueError("Degenerate thinking output")
    plain_source = _PLACEHOLDER_STRIP_RE.sub("", source or "").strip()
    if (
        re.search(r"[A-Za-z0-9]", plain_source)
        and _HALLUCINATED_REFUSAL_RE.search(cleaned)
        and not _HALLUCINATED_REFUSAL_RE.search(source or "")
    ):
        raise ValueError("Hallucinated refusal output")
    return cleaned


def redo_eligible(translations: Iterable[dict], policy: IndexModelPolicy) -> bool:
    rows = list(translations)
    return bool(rows) and all(
        row.get("actual_model") and is_preferred_model(row["actual_model"], policy)
        and row.get("validation_status") == "passed"
        and "model_unverified" not in row.get("quality_flags", [])
        for row in rows
    )
