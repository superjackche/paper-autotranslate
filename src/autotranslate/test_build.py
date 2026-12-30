import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from build import build


class PluginBuildTests(unittest.TestCase):
    def test_generic_package_has_no_personal_backend_or_update_url(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "plugin.xpi"
            build(output)
            with zipfile.ZipFile(output) as archive:
                manifest = json.loads(archive.read("manifest.json"))
                bootstrap = archive.read("bootstrap.js").decode()
                self.assertEqual(manifest["version"], "0.3.3")
                self.assertEqual(manifest["applications"]["zotero"]["id"], "paper-autotranslate@superjackche.github.io")
                self.assertNotIn("B450M", archive.read("queue.js").decode())
                self.assertNotIn("B450M", manifest["description"])
                self.assertNotIn("update_url", manifest["applications"]["zotero"])
                self.assertIn('const DEFAULT_BACKEND = "";', bootstrap)
                self.assertIn('const DEFAULT_PREFETCH = null;', bootstrap)
                self.assertNotIn(".ts.net:8451", bootstrap)
                self.assertIn('Zotero.Prefs.get(PREFIX + "url", true)', bootstrap)

    def test_explicit_deployment_values_are_injected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = {"default_backend": "https://translation.example.ts.net:8451",
                        "update_url": "https://translation.example.ts.net:8451/updates.json"}
            config = root / "deployment.json"
            config.write_text(json.dumps(settings))
            output = root / "plugin.xpi"
            build(output, config)
            with zipfile.ZipFile(output) as archive:
                manifest = json.loads(archive.read("manifest.json"))
                self.assertEqual(manifest["applications"]["zotero"]["update_url"], settings["update_url"])
                self.assertIn(("const DEFAULT_BACKEND = " + json.dumps(settings["default_backend"]) + ";").encode(), archive.read("bootstrap.js"))

    def test_same_inputs_produce_identical_archive_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            a, b = Path(directory) / "a.xpi", Path(directory) / "b.xpi"
            build(a)
            build(b)
            self.assertEqual(a.read_bytes(), b.read_bytes())

    def test_prefetch_budget_is_explicit_and_preserved_in_personal_package(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = {"default_backend":"https://translation.example.ts.net", "update_url":"https://translation.example.ts.net/updates.json",
                        "prefetch":{"enabled":True,"recentLimit":10,"minFreeBytes":3221225472}}
            config = root/"deployment.json";config.write_text(json.dumps(settings))
            output = root/"plugin.xpi"
            build(output, config)
            with zipfile.ZipFile(output) as archive:
                self.assertIn(("const DEFAULT_PREFETCH = " + json.dumps(settings["prefetch"]) + ";").encode(), archive.read("bootstrap.js"))
            del settings["prefetch"]["minFreeBytes"]
            config.write_text(json.dumps(settings))
            with self.assertRaises(ValueError):build(root/"invalid.xpi", config)

    def test_incomplete_deployment_config_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "deployment.json"
            config.write_text('{"default_backend":"https://translation.example.ts.net"}')
            with self.assertRaises(KeyError):
                build(root / "plugin.xpi", config)


if __name__ == "__main__":
    unittest.main()
