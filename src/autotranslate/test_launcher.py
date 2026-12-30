import json
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch


class LauncherTests(unittest.TestCase):
    def test_explicit_memory_budget_reaches_independent_unit(self):
        cfg = json.loads((Path(__file__).parents[2] / "examples/autotranslate.json").read_text())
        cfg["job_memory_max_bytes"] = 4294967296
        with patch("sys.argv", ["launch_job.py", "a" * 64]), patch("pathlib.Path.read_text", return_value=json.dumps(cfg)), patch("subprocess.run") as execute:
            runpy.run_path(str(Path(__file__).with_name("launch_job.py")), run_name="__main__")
        command = execute.call_args.args[0]
        self.assertIn("--property=MemoryMax=4294967296", command)
        self.assertIn("--property=Restart=no", command)
        self.assertIn("--property=LoadCredential=paddle_token:" + cfg["job_paddle_token_file"], command)
        self.assertIn("--property=LoadCredential=ocr_gateway_token:" + cfg["job_ocr_gateway_token_file"], command)
        self.assertIn("--setenv=OMP_NUM_THREADS=2", command)
        self.assertTrue(execute.call_args.kwargs["check"])

    def test_missing_memory_budget_does_not_launch_with_implicit_default(self):
        cfg = json.loads((Path(__file__).parents[2] / "examples/autotranslate.json").read_text())
        del cfg["job_memory_max_bytes"]
        with patch("sys.argv", ["launch_job.py", "a" * 64]), patch("pathlib.Path.read_text", return_value=json.dumps(cfg)), patch("subprocess.run") as execute:
            with self.assertRaises(KeyError):
                runpy.run_path(str(Path(__file__).with_name("launch_job.py")), run_name="__main__")
        execute.assert_not_called()
