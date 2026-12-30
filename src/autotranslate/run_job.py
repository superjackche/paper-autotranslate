"""Run one immutable source/profile and retain each attempt's receipt."""
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

import fitz
import toml
from core import atomic_bytes, atomic_json, digest, validate_pdf


def observed_models(path):
    if not path.exists():
        return None
    models = set()
    for line in path.read_text().splitlines():
        entry = json.loads(line)
        model = entry.get("model") if isinstance(entry, dict) else None
        if not isinstance(model, str) or not model:
            raise ValueError("Invalid observed model record")
        models.add(model)
    return sorted(models)


def run(settings_path: str, job_id: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{64}", job_id):
        raise ValueError("Invalid job identity")
    runtime = json.loads(Path(settings_path).read_text())
    root = Path(runtime["state_dir"])
    folder = root / "jobs" / job_id
    manifest = json.loads((folder / "job.json").read_text())
    cfg = manifest["settings"]
    with sqlite3.connect(root / "queue.sqlite") as db:
        row = db.execute("SELECT attempts FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None or row[0] < 1:
        raise ValueError("No allocated translation attempt")
    attempt = row[0]
    receipt = folder / ("result-" + str(attempt) + ".json")
    if receipt.exists():
        return
    started = time.time()
    try:
        source = folder / "source.pdf"
        if digest(source.read_bytes()) != manifest["source_sha256"]:
            raise ValueError("Source snapshot changed")
        if cfg.get("paddle_config_sha256") and (
            digest(Path(cfg["paddle_config"]).read_bytes()) != cfg["paddle_config_sha256"]
        ):
            raise ValueError("OCR profile changed after this document was queued")
        # Keep every attempt's files apart, including files left by a killed engine.
        attempt_dir = folder / "attempts" / f"{attempt:06d}"
        attempt_dir.mkdir(parents=True, exist_ok=False)
        engine_path = attempt_dir / "engine.toml"
        engine = {"openai": True, "siliconflowfree": False,
                  "translation": {"lang_in": cfg["language_in"], "lang_out": cfg["language_out"],
                                  "qps": runtime["qps"], "pool_max_workers": runtime["workers"]},
                  "pdf": {"watermark_output_mode": "no_watermark", "no_mono": False,
                          "no_dual": False, "auto_enable_ocr_workaround": True},
                  "openai_detail": {"openai_model": cfg["model"], "openai_base_url": cfg["model_base"],
                                    "openai_api_key": "index", "openai_temperature": "0",
                                    "openai_send_temprature": True}}
        atomic_bytes(engine_path, toml.dumps(engine).encode())
        output = attempt_dir / "output"
        output.mkdir()
        command = [cfg["pdf_command"], str(source), "--openai", "--config-file", str(engine_path),
                   "--qps", str(runtime["qps"]), "--pool-max-workers", str(runtime["workers"]),
                   "--output", str(output), "--lang-in", cfg["language_in"], "--lang-out", cfg["language_out"],
                   "--watermark-output-mode", "no_watermark", "--auto-enable-ocr-workaround"]
        if manifest.get("redo_generation", 0):
            command.append("--ignore-cache")
        model_log = folder / ("models-" + str(attempt) + ".jsonl")
        model_log.unlink(missing_ok=True)
        env = dict(os.environ, HOME=str(root), ZOTERO_PADDLE_CONFIG=cfg["paddle_config"], PYTHONUNBUFFERED="1",
                   ZOTERO_TRANSLATION_MODEL_LOG=str(model_log),
                   PADDLEOCR_TOKEN_FILE=str(Path(os.environ["CREDENTIALS_DIRECTORY"]) / "paddle_token"))
        with (folder / ("attempt-" + str(attempt) + ".log")).open("ab") as log:
            result = subprocess.run(command, cwd=folder, env=env, stdout=log, stderr=subprocess.STDOUT)
        if result.returncode:
            raise RuntimeError("Translation engine exited " + str(result.returncode) + "; see retained task log")
        outputs = {}
        for kind in ("mono", "dual"):
            matches = list(output.glob("*" + kind + ".pdf"))
            if len(matches) != 1:
                raise ValueError("Expected exactly one " + kind + " output")
            path = matches[0]
            data = path.read_bytes()
            validate_pdf(data)
            with fitz.open(path) as pdf:
                pages = len(pdf)
                chinese = sum("\u4e00" <= c <= "\u9fff" for page in pdf for c in page.get_text())
            if kind == "mono" and (pages != manifest["source_pages"] or not chinese):
                raise ValueError("Mono output failed page-count/Chinese-text check")
            if kind == "dual" and pages != manifest["source_pages"]:
                raise ValueError("Dual output failed page-count check")
            outputs[kind] = {"filename": str(path.relative_to(folder)), "sha256": digest(data),
                             "bytes": len(data), "pages": pages, "mtime": int(path.stat().st_mtime * 1000)}
        atomic_json(receipt, {"success": True, "outputs": outputs, "seconds": time.time() - started,
                              "source_sha256": manifest["source_sha256"], "profile": manifest["profile"],
                              "attempt": attempt, "models": observed_models(model_log)})
    except Exception as exc:
        atomic_json(receipt, {"success": False, "error": str(exc), "seconds": time.time() - started})
        raise


if __name__ == "__main__":
    run(*sys.argv[1:])
