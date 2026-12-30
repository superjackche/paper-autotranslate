"""Expose configured public model IDs over an upstream OpenAI-compatible server.

INDEX_TRANSLATE_MODEL_ALIASES maps compatibility model IDs to upstream IDs.
INDEX_TRANSLATE_PUBLIC_MODELS is an optional JSON list of official model IDs
advertised unchanged ahead of compatibility aliases.  Without an explicit list,
aliases keep the original behaviour of replacing upstream IDs in discovery.
Request/response rewriting preserves the public model ID requested by each
client across JSON and SSE responses.
"""

import json
import os


class ModelAliases:
    def __init__(self, mapping=None, public_models=None):
        aliases = {}
        for public, upstream in (mapping or {}).items():
            if not isinstance(public, str) or not public.strip():
                raise ValueError("model alias names must be non-empty strings")
            if not isinstance(upstream, str) or not upstream.strip():
                raise ValueError("model alias targets must be non-empty strings")
            public, upstream = public.strip(), upstream.strip()
            if public == upstream:
                continue
            if upstream in aliases.values():
                raise ValueError(f"duplicate upstream model alias target: {upstream}")
            aliases[public] = upstream
        official = []
        for model in public_models or []:
            if not isinstance(model, str) or not model.strip():
                raise ValueError("public model names must be non-empty strings")
            model = model.strip()
            if model in aliases:
                raise ValueError(f"model listed as both official and alias: {model}")
            if model not in official:
                official.append(model)
        self._aliases = aliases
        self._reverse = {upstream: public for public, upstream in aliases.items()}
        self._public_models = official

    @classmethod
    def from_env(cls, name="INDEX_TRANSLATE_MODEL_ALIASES",
                 public_models_name="INDEX_TRANSLATE_PUBLIC_MODELS"):
        raw = os.environ.get(name, "").strip()
        mapping = {}
        if raw:
            mapping = json.loads(raw)
            if not isinstance(mapping, dict):
                raise ValueError(f"{name} must be a JSON object")
        raw_public = os.environ.get(public_models_name, "").strip()
        public_models = []
        if raw_public:
            public_models = json.loads(raw_public)
            if not isinstance(public_models, list):
                raise ValueError(f"{public_models_name} must be a JSON array")
        return cls(mapping, public_models=public_models)

    def mapping(self):
        return dict(self._aliases)

    def public_models(self):
        return list(self._public_models)

    def upstream(self, model):
        return self._aliases.get(model, model) if isinstance(model, str) else model

    def public(self, model):
        if not isinstance(model, str):
            return model
        if model in self._public_models:
            return model
        return self._reverse.get(model, model)

    def response_model(self, model, requested_model=None):
        if not isinstance(model, str):
            return model
        if isinstance(requested_model, str) and requested_model:
            target = self._aliases.get(requested_model, requested_model)
            # Gateways may answer with their canonical "<provider>/<model>"
            # id for an upstream target the public contract names bare (or
            # through a compatibility alias). Preserve the requested name.
            if isinstance(target, str) and target and (
                    model == target or model.endswith("/" + target)):
                return requested_model
        return self.public(model)

    def rewrite_models(self, items):
        if not self._public_models:
            rewritten, seen = [], set()
            for item in items:
                if not isinstance(item, dict):
                    continue
                public = self.public(item.get("id"))
                if not isinstance(public, str) or not public or public in seen:
                    continue
                updated = dict(item)
                updated["id"] = public
                rewritten.append(updated)
                seen.add(public)
            return rewritten

        by_id = {}
        for item in items:
            if (isinstance(item, dict) and isinstance(item.get("id"), str)
                    and item["id"] and item["id"] not in by_id):
                by_id[item["id"]] = item
        rewritten, seen = [], set()

        def add(public, source):
            if public in seen:
                return
            updated = dict(source)
            updated["id"] = public
            rewritten.append(updated)
            seen.add(public)

        for model in self._public_models:
            if model in by_id:
                add(model, by_id[model])
        for public, upstream in self._aliases.items():
            if upstream in by_id:
                add(public, by_id[upstream])
        aliased_upstreams = set(self._aliases.values())
        for model, item in by_id.items():
            if model in self._public_models or model in aliased_upstreams:
                continue
            add(model, item)
        return rewritten

    def rewrite_json_model(self, body, requested_model=None):
        try:
            payload = json.loads(body)
        except (TypeError, ValueError):
            return body
        if not isinstance(payload, dict):
            return body
        model = payload.get("model")
        if not isinstance(model, str):
            return body
        public = self.response_model(model, requested_model)
        if public == model:
            return body
        payload["model"] = public
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def rewrite_sse_line(self, line, response=None, requested_model=None):
        stripped = line.strip()
        if not stripped.startswith(b"data:"):
            return line
        data = stripped[5:].strip()
        if data == b"[DONE]":
            return line
        try:
            value = json.loads(data)
        except (TypeError, ValueError):
            return line
        model = value.get("model") if isinstance(value, dict) else None
        if not isinstance(model, str) or not model:
            return line
        public = self.response_model(model, requested_model)
        if response is not None:
            response["model"] = public
        if public == model:
            return line
        value["model"] = public
        ending = b"\r\n" if line.endswith(b"\r\n") else b"\n" if line.endswith(b"\n") else b""
        return b"data: " + json.dumps(
            value, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8") + ending
