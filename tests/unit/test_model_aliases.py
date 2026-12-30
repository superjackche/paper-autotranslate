import importlib.util
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[2] / "src" / "index_transport" / "model_aliases.py"
SPEC = importlib.util.spec_from_file_location("model_aliases", MODULE)
model_aliases = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(model_aliases)
ModelAliases = model_aliases.ModelAliases


class ModelAliasesTest(unittest.TestCase):
    def setUp(self):
        self.aliases = ModelAliases({"Index-Translate-35B-A3B": "hy-mt3-30b-a3b"})

    def test_routing_and_discovery(self):
        self.assertEqual(self.aliases.upstream("Index-Translate-35B-A3B"), "hy-mt3-30b-a3b")
        self.assertEqual(self.aliases.public("hy-mt3-30b-a3b"), "Index-Translate-35B-A3B")
        items = self.aliases.rewrite_models([
            {"id": "hy-mt3-30b-a3b", "owned_by": "llamacpp"},
            {"id": "Index-Translate-35B-A3B", "owned_by": "duplicate"},
        ])
        self.assertEqual(items, [{"id": "Index-Translate-35B-A3B", "owned_by": "llamacpp"}])

    def test_json_and_sse_rewrite(self):
        body = self.aliases.rewrite_json_model(
            json.dumps({"model": "hy-mt3-30b-a3b", "choices": []}).encode()
        )
        self.assertEqual(json.loads(body)["model"], "Index-Translate-35B-A3B")
        response = {}
        line = self.aliases.rewrite_sse_line(
            b'data: {"model":"hy-mt3-30b-a3b","choices":[{"delta":{}}]}\r\n', response
        )
        self.assertTrue(line.endswith(b"\r\n"))
        self.assertEqual(json.loads(line[6:])["model"], "Index-Translate-35B-A3B")
        self.assertEqual(response["model"], "Index-Translate-35B-A3B")

    def test_validation(self):
        with self.assertRaises(ValueError):
            ModelAliases({"a": "same", "b": "same"})
        with self.assertRaises(ValueError):
            ModelAliases({"": "x"})
        with self.assertRaises(ValueError):
            ModelAliases({"a": "b"}, public_models=["a"])

    def test_official_public_model_keeps_legacy_alias(self):
        aliases = ModelAliases(
            {"Index-Translate-35B-A3B": "hy-mt3-30b-a3b"},
            public_models=["hy-mt3-30b-a3b"],
        )
        self.assertEqual(aliases.upstream("hy-mt3-30b-a3b"), "hy-mt3-30b-a3b")
        self.assertEqual(aliases.upstream("Index-Translate-35B-A3B"), "hy-mt3-30b-a3b")
        self.assertEqual(aliases.public("hy-mt3-30b-a3b"), "hy-mt3-30b-a3b")
        items = aliases.rewrite_models([{"id": "hy-mt3-30b-a3b", "owned_by": "llamacpp"}])
        self.assertEqual(
            [item["id"] for item in items],
            ["hy-mt3-30b-a3b", "Index-Translate-35B-A3B"],
        )
        self.assertTrue(all(item["owned_by"] == "llamacpp" for item in items))

        upstream = json.dumps({"model": "hy-mt3-30b-a3b", "choices": []}).encode()
        native = aliases.rewrite_json_model(upstream, "hy-mt3-30b-a3b")
        self.assertEqual(json.loads(native)["model"], "hy-mt3-30b-a3b")
        legacy = aliases.rewrite_json_model(upstream, "Index-Translate-35B-A3B")
        self.assertEqual(json.loads(legacy)["model"], "Index-Translate-35B-A3B")
        unrelated = aliases.rewrite_json_model(upstream, "unknown-client-model")
        self.assertEqual(json.loads(unrelated)["model"], "hy-mt3-30b-a3b")

        response = {}
        line = aliases.rewrite_sse_line(
            b'data: {"model":"hy-mt3-30b-a3b","choices":[{"delta":{}}]}\n',
            response,
            "Index-Translate-35B-A3B",
        )
        self.assertEqual(json.loads(line[6:])["model"], "Index-Translate-35B-A3B")
        self.assertEqual(response["model"], "Index-Translate-35B-A3B")
        response = {}
        line = aliases.rewrite_sse_line(
            b'data: {"model":"hy-mt3-30b-a3b","choices":[{"delta":{}}]}\n',
            response,
            "hy-mt3-30b-a3b",
        )
        self.assertEqual(json.loads(line[6:])["model"], "hy-mt3-30b-a3b")
        self.assertEqual(response["model"], "hy-mt3-30b-a3b")

    def test_provider_qualified_response_keeps_requested_name(self):
        aliases = ModelAliases(
            {"Index-Translate-35B-A3B": "hy-mt3-30b-a3b"},
            public_models=["hy-mt3-30b-a3b"],
        )
        upstream = json.dumps({"model": "hy-mt3/hy-mt3-30b-a3b", "choices": []}).encode()
        for requested in ("hy-mt3-30b-a3b", "Index-Translate-35B-A3B"):
            body = aliases.rewrite_json_model(upstream, requested)
            self.assertEqual(json.loads(body)["model"], requested)
            response = {}
            line = aliases.rewrite_sse_line(
                b'data: {"model":"hy-mt3/hy-mt3-30b-a3b","choices":[{"delta":{}}]}\n',
                response, requested,
            )
            self.assertEqual(json.loads(line[6:])["model"], requested)
            self.assertEqual(response["model"], requested)

    def test_from_env_reads_official_models(self):
        env = {
            "INDEX_TRANSLATE_MODEL_ALIASES": '{"Index-Translate-35B-A3B":"hy-mt3-30b-a3b"}',
            "INDEX_TRANSLATE_PUBLIC_MODELS": '["hy-mt3-30b-a3b"]',
        }
        with patch.dict(os.environ, env, clear=False):
            aliases = ModelAliases.from_env()
        self.assertEqual(aliases.public_models(), ["hy-mt3-30b-a3b"])
        self.assertEqual(aliases.mapping(), {"Index-Translate-35B-A3B": "hy-mt3-30b-a3b"})


if __name__ == "__main__":
    unittest.main()
