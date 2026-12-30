import base64
import hashlib
import io
import json
import re
import sqlite3
import time
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

import fitz
import httpx

from core import Conflict, Deferred, Remote, RemoteRetry, Store, digest, pdf_from_zip
from service import handler
from worker import Worker, primary_status, probe_primary
from http.server import ThreadingHTTPServer


def pdf_bytes():
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((30, 40), "An English scientific paper. Method and results. " * 12)
        return doc.tobytes()


def archive(data, filename="source.pdf"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(filename, data)
    return buf.getvalue()


class FakeRemote:
    def __init__(self):
        self.data = pdf_bytes()
        self.md5 = hashlib.md5(self.data).hexdigest()
        self.items = {
            "PAPER222": {"key": "PAPER222", "itemType": "journalArticle", "title": "Public sample"},
            "SRCXYZ22": {"key": "SRCXYZ22", "itemType": "attachment", "parentItem": "PAPER222", "filename": "source.pdf", "linkMode": "imported_file", "contentType": "application/pdf"}
        }
        self.changes, self.version, self.published = list(self.items.values()), 1, {}
        self.markers, self.trashed = {}, set()

    def item(self, key):
        if key in self.trashed:
            return {"key": key, "deleted": 1}
        return self.items.get(key)

    def changed(self, since):
        return self.changes, self.version

    def prop(self, key):
        return self.md5, 123456

    def download(self, key, filename):
        return self.data, self.md5

    def publish(self, key, parent, title, filename, data, marker, mtime, collections=None):
        if not re.fullmatch(r"[23456789ABCDEFGHIJKLMNPQRSTUVWXYZ]{8}", key):
            raise ValueError("Invalid Zotero item key")
        self.published.setdefault(key, (parent, title, digest(data), collections))
        self.markers[key] = marker

    def trash_output(self, key, marker):
        if self.markers.get(key) != marker:
            raise Conflict("Output provenance conflict")
        self.trashed.add(key)
        return True


class FakeUnits:
    def __init__(self):
        self.running = set()
        self.launches = []

    def active(self, job):
        return job in self.running

    def launch(self, job):
        self.running.add(job)
        self.launches.append(job)


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = json.loads((Path(__file__).parents[2] / "examples/autotranslate.json").read_text())
        self.cfg.update(state_dir=str(self.root), min_free_bytes=0, min_available_memory_bytes=0)
        self.store = Store(self.root / "queue.sqlite")
        self.remote, self.units = FakeRemote(), FakeUnits()
        self.worker = Worker(self.cfg, self.remote, self.store, self.units)

    def tearDown(self):
        self.tmp.cleanup()

    def intake(self):
        self.store.enqueue(["SRCXYZ22"])
        self.worker.intake(self.store.rows("SELECT * FROM requests")[0])
        return self.store.rows("SELECT * FROM requests")[0]

    def complete(self, row, models=None):
        folder = self.root / "jobs" / row["job"]
        outputs = {}
        for kind in ("mono", "dual"):
            path = folder / (kind + ".pdf")
            path.write_bytes(self.remote.data)
            outputs[kind] = {"filename": path.name, "sha256": digest(self.remote.data), "mtime": 123456}
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='translated',attempts=1,models=? WHERE id=?",
                       (json.dumps(models), row["job"]))
        (folder / "result-1.json").write_text(json.dumps({"success": True, "outputs": outputs, "models": models}))

    def test_initial_baseline_skips_existing_and_later_edits(self):
        self.worker.discover()
        self.assertEqual(self.store.rows("SELECT * FROM requests"), [])
        self.worker.discover()
        self.assertEqual(self.store.rows("SELECT * FROM requests"), [])
        new = dict(self.remote.items["SRCXYZ22"], key="SRCXYZ23")
        translated = dict(new, key="TRANS222", tags=[{"tag": "paper-auto:test"}])
        self.remote.changes = [new, translated]
        self.worker.discover()
        self.assertEqual([r["source"] for r in self.store.rows("SELECT * FROM requests")], ["SRCXYZ23"])

    def test_duplicate_notifications_and_equal_pdfs_share_compute(self):
        row = self.intake()
        self.store.enqueue(["SRCXYZ22", "SRCXYZ22"])
        self.assertEqual(len(self.store.rows("SELECT * FROM requests")), 1)
        self.remote.items["SRCXYZ23"] = dict(self.remote.items["SRCXYZ22"], key="SRCXYZ23")
        self.store.enqueue(["SRCXYZ23"])
        self.worker.intake(self.store.rows("SELECT * FROM requests WHERE source='SRCXYZ23'")[0])
        self.assertEqual(len(self.store.rows("SELECT * FROM jobs")), 1)
        self.assertEqual(row["job"], self.store.rows("SELECT * FROM requests WHERE source='SRCXYZ23'")[0]["job"])

    def test_duplicate_intake_does_not_mark_running_job_translated(self):
        row = self.intake()
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='running',attempts=1 WHERE id=?", (row["job"],))
        self.remote.items["SRCXYZ23"] = dict(self.remote.items["SRCXYZ22"], key="SRCXYZ23")
        self.store.enqueue(["SRCXYZ23"])
        self.worker.intake(self.store.rows("SELECT * FROM requests WHERE source='SRCXYZ23'")[0])
        self.assertEqual(self.store.rows("SELECT state FROM jobs")[0]["state"], "running")

    def test_connector_pdf_and_delayed_parent_metadata(self):
        source = self.remote.items["SRCXYZ22"]
        source["linkMode"] = "imported_url"
        parent = self.remote.items.pop("PAPER222")
        self.store.enqueue(["SRCXYZ22"])
        row = self.store.rows("SELECT * FROM requests")[0]
        with self.assertRaises(Deferred):self.worker.intake(row)
        self.remote.items["PAPER222"] = parent
        self.worker.intake(row)
        self.assertEqual(self.store.rows("SELECT state FROM requests")[0]["state"], "queued")

    def test_standalone_pdf_translates_without_inventing_paper_metadata(self):
        source = self.remote.items["SRCXYZ22"]
        source.pop("parentItem")
        source["collections"] = ["REVIEW22"]
        row = self.intake()
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["parent"], row["source"])
        self.assertEqual(row["title"], "source.pdf")
        self.complete(row)
        self.worker.finish(row)
        self.worker.finish(row)
        self.assertEqual(self.store.rows("SELECT state FROM requests")[0]["state"], "done")
        self.assertEqual(len(self.remote.published), 2)
        self.assertTrue(all(p[0] is None and p[3] == ["REVIEW22"] for p in self.remote.published.values()))
        self.assertTrue(all("source.pdf" in p[1] for p in self.remote.published.values()))
        self.assertEqual(len(self.remote.items), 2)

    def test_standalone_pdf_reparented_during_translation_preserves_snapshot(self):
        self.remote.items["SRCXYZ22"].pop("parentItem")
        row = self.intake(); self.complete(row)
        self.remote.items["SRCXYZ22"]["parentItem"] = "PAPER222"
        with self.assertRaises(Conflict):self.worker.finish(row)
        self.assertFalse(self.remote.published)

    def test_duplicate_import_under_one_parent_shares_attachment_pair(self):
        first = self.intake()
        self.remote.items["SRCXYZ23"] = dict(self.remote.items["SRCXYZ22"], key="SRCXYZ23")
        self.store.enqueue(["SRCXYZ23"])
        self.worker.intake(self.store.rows("SELECT * FROM requests WHERE source='SRCXYZ23'")[0])
        self.complete(first)
        for row in self.store.rows("SELECT * FROM requests"):self.worker.finish(row)
        self.assertEqual(len(self.remote.published),2)
        self.assertEqual(len(self.store.rows("SELECT * FROM outputs")),2)
        self.assertTrue(all(r["state"]=="done" for r in self.store.rows("SELECT * FROM requests")))

    def test_output_keys_follow_zotero_alphabet_and_remain_idempotent(self):
        row = self.intake()
        job = hashlib.sha256(b"0").hexdigest()
        (self.root / "jobs" / row["job"]).rename(self.root / "jobs" / job)
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET id=? WHERE id=?", (job, row["job"]))
            db.execute("UPDATE requests SET job=? WHERE source=?", (job, row["source"]))
        row["job"] = job
        self.complete(row)
        self.worker.finish(row)
        self.worker.finish(row)
        self.assertEqual(set(self.remote.published), {"I74UN2WY", "8BAPCC2G"})
        self.assertEqual(len(self.store.rows("SELECT * FROM outputs WHERE state='verified'")), 2)
        self.assertEqual(self.store.rows("SELECT attempts FROM jobs")[0]["attempts"], 1)

    def test_manual_retry_does_not_relaunch_obsolete_source(self):
        old = self.intake()
        with self.store.connect() as db:db.execute("UPDATE jobs SET state='failed'")
        self.store.request("SRCXYZ22", state="waiting", retry_requested=1)
        self.remote.data = self.remote.data + b"\n% revised source"
        self.remote.md5 = hashlib.md5(self.remote.data).hexdigest()
        self.worker.intake(self.store.rows("SELECT * FROM requests")[0])
        current = self.store.rows("SELECT * FROM requests")[0]
        self.assertNotEqual(current["job"], old["job"])
        self.assertEqual(self.store.rows("SELECT state FROM jobs WHERE id=?",(old["job"],))[0]["state"], "failed")
        with patch("worker.httpx.get", return_value=httpx.Response(200,json={"tasks":[]},request=httpx.Request("GET","http://local"))):self.worker.advance_jobs()
        self.assertEqual(self.units.launches,[current["job"]])

    def test_source_change_prevents_stale_attachment(self):
        row = self.intake(); self.complete(row)
        self.remote.md5 = "f" * 32
        with self.assertRaises(Conflict):
            self.worker.finish(row)
        self.assertFalse(self.remote.published)

    def test_removed_source_does_not_publish(self):
        row = self.intake(); self.complete(row)
        del self.remote.items["SRCXYZ22"]
        self.worker.finish(row)
        self.assertEqual(self.store.rows("SELECT state FROM requests")[0]["state"], "cancelled")

    def test_chinese_and_generated_pdfs_are_not_translated(self):
        self.remote.items["PAPER222"]["language"] = "zh-CN"
        row = self.intake()
        self.assertEqual(row["state"], "skipped")
        self.assertFalse(self.store.rows("SELECT * FROM jobs"))

    def test_worker_restart_reattaches_active_job(self):
        row = self.intake()
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='running',attempts=1")
        self.units.running.add(row["job"])
        restarted = Worker(self.cfg, self.remote, Store(self.root / "queue.sqlite"), self.units)
        restarted.advance_jobs()
        self.assertEqual(self.units.launches, [])
        self.assertEqual(self.store.rows("SELECT attempts FROM jobs")[0]["attempts"], 1)

    def test_parallel_slots_alternate_old_and_short_jobs_and_survive_restart(self):
        jobs = []
        for n, pages in enumerate((100, 10, 1, 5), 2):
            key = "SRCXYZ2" + str(n)
            self.remote.items[key] = dict(self.remote.items["SRCXYZ22"], key=key)
            self.remote.data += b"\n% distinct PDF"
            self.remote.md5 = hashlib.md5(self.remote.data).hexdigest()
            self.store.enqueue([key])
            self.worker.intake(self.store.rows("SELECT * FROM requests WHERE source=?", (key,))[0])
            job = self.store.rows("SELECT job FROM requests WHERE source=?", (key,))[0]["job"]
            path = self.root / "jobs" / job / "job.json"
            manifest = json.loads(path.read_text());manifest["source_pages"] = pages;path.write_text(json.dumps(manifest))
            with self.store.connect() as db:db.execute("UPDATE jobs SET created=? WHERE id=?", (n,job))
            jobs.append(job)
        with patch("worker.httpx.get", return_value=httpx.Response(200,json={"tasks":[]},request=httpx.Request("GET","http://local"))):
            for _ in range(3):self.worker.advance_jobs()
            restarted = Worker(self.cfg, self.remote, self.store, self.units)
            restarted.advance_jobs()
        self.assertEqual(self.units.launches, [jobs[0],jobs[2],jobs[1]])
        self.assertTrue(all(j["attempts"] == 1 for j in self.store.rows("SELECT * FROM jobs WHERE state='running'")))
        self.assertEqual(self.store.rows("SELECT attempts FROM jobs WHERE id=?", (jobs[3],))[0]["attempts"], 0)

    def test_memory_reserve_defers_new_job_without_stopping_existing(self):
        self.intake()
        self.cfg["min_available_memory_bytes"] = 2
        with patch("worker.available_memory", return_value=1):self.worker.advance_jobs()
        self.assertEqual(self.units.launches, [])
        self.assertEqual(self.store.meta("queue_wait"), "memory")

    def test_interrupted_job_resumes_same_identity_once(self):
        row = self.intake()
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='running',attempts=1")
        with patch("worker.httpx.get", return_value=httpx.Response(200, json={"tasks":[]}, request=httpx.Request("GET","http://local"))):
            self.worker.advance_jobs()
            self.assertEqual(self.units.launches, [])
            ready = self.store.rows("SELECT state,next_at FROM jobs")[0]
            self.assertEqual(ready["state"], "ready")
            self.assertGreater(ready["next_at"], time.time())
            restarted = Worker(self.cfg, self.remote, Store(self.root / "queue.sqlite"), self.units)
            with patch("worker.time.time", return_value=ready["next_at"] + 1):
                restarted.advance_jobs()
        self.assertEqual(self.units.launches, [row["job"]])
        self.assertEqual(self.store.rows("SELECT attempts FROM jobs")[0]["attempts"], 2)
        self.units.running.clear()
        self.worker.advance_jobs()
        self.assertEqual(self.store.rows("SELECT state FROM jobs")[0]["state"], "failed")
        self.assertEqual(len(self.units.launches), 1)

    def test_success_receipt_keeps_slot_while_unit_is_active(self):
        row = self.intake()
        self.complete(row)
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='running' WHERE id=?", (row["job"],))
        self.units.running.add(row["job"])
        self.assertEqual(self.worker.reconcile_active_jobs(), 1)
        self.assertEqual(self.store.rows("SELECT state FROM jobs")[0]["state"], "running")
        self.units.running.clear()
        self.assertEqual(self.worker.reconcile_active_jobs(), 0)
        self.assertEqual(self.store.rows("SELECT state FROM jobs")[0]["state"], "translated")

    def test_remote_budget_is_durable_and_sync_wait_does_not_consume_it(self):
        key = "SRCXYZ22"
        self.cfg["max_remote_attempts"] = 2
        self.store.set_meta("poll_after", time.time() + 600)
        self.store.enqueue([key])
        with patch.object(self.remote, "download", side_effect=Deferred("Waiting for upload")):
            self.worker.step()
        self.assertEqual(self.store.rows("SELECT remote_attempts FROM requests")[0]["remote_attempts"], 0)
        self.store.request(key, next_at=0)
        with patch.object(self.remote, "download", side_effect=RemoteRetry("Remote retryable HTTP 429", 180)):
            self.worker.step()
            persisted = self.store.rows("SELECT * FROM requests")[0]
            self.assertEqual(persisted["remote_attempts"], 1)
            self.assertGreater(persisted["next_at"], time.time() + 170)
            restarted = Worker(self.cfg, self.remote, Store(self.root / "queue.sqlite"), self.units)
            with patch("worker.time.time", return_value=persisted["next_at"] + 1):
                restarted.step()
        stopped = self.store.rows("SELECT * FROM requests")[0]
        self.assertEqual((stopped["state"], stopped["remote_attempts"]), ("failed", 2))
        self.assertTrue(self.store.retry(key))
        self.assertFalse(self.store.retry(key))
        self.assertEqual(self.store.rows("SELECT remote_attempts FROM requests")[0]["remote_attempts"], 0)

    def test_restart_during_partial_publication_reuses_output_keys(self):
        row = self.intake();self.complete(row)
        original = self.remote.publish
        def interrupted(*args):
            original(*args)
            if len(self.remote.published) == 1:
                raise httpx.ReadError("Response lost after cloud commit")
        self.remote.publish = interrupted
        with self.assertRaises(httpx.ReadError):
            self.worker.finish(row)
        self.remote.publish = original
        restarted = Worker(self.cfg, self.remote, Store(self.root / "queue.sqlite"), self.units)
        restarted.finish(self.store.rows("SELECT * FROM requests")[0])
        self.assertEqual(len(self.remote.published), 2)
        self.assertEqual(self.store.rows("SELECT state FROM requests")[0]["state"], "done")

    def test_disk_reserve_defers_before_source_download(self):
        self.cfg["min_free_bytes"] = 10**30
        self.store.enqueue(["SRCXYZ22"])
        with self.assertRaises(Deferred):
            self.worker.intake(self.store.rows("SELECT * FROM requests")[0])
        self.assertFalse(self.store.rows("SELECT * FROM jobs"))

    def test_bulk_starts_first_job_and_publishes_while_sources_remain(self):
        keys = ["SRCXYZ" + a + b for a in "2345678" for b in "23456789"][:50]
        for key in keys:
            self.remote.items[key] = dict(self.remote.items["SRCXYZ22"], key=key)
        self.store.enqueue(keys)
        with patch("worker.httpx.get", return_value=httpx.Response(200, json={"tasks":[]}, request=httpx.Request("GET","http://local"))):
            self.worker.step()
            self.assertEqual(len(self.units.launches), 1)
            self.assertEqual(len(self.store.rows("SELECT * FROM requests WHERE state='waiting'")), 49)
            row = self.store.rows("SELECT * FROM requests WHERE state='queued'")[0]
            self.complete(row)
            self.worker.step()
        self.assertEqual(self.store.rows("SELECT state FROM requests WHERE source=?", (row["source"],))[0]["state"], "done")
        self.assertEqual(len(self.store.rows("SELECT * FROM requests WHERE state='waiting'")), 48)
        self.assertEqual(len(self.units.launches), 1)
        self.assertEqual(len(self.remote.published), 2)

    def test_runner_config_matches_installed_engine_schema(self):
        import run_job
        import toml
        from pdf2zh_next.config.cli_env_model import CLIEnvSettingsModel
        row = self.intake()
        folder = self.root / "jobs" / row["job"]
        def translate(command, **kwargs):
            output = Path(command[command.index("--output") + 1])
            self.assertEqual(output, folder / "attempts" / "000001" / "output")
            with fitz.open() as doc:
                page = doc.new_page()
                page.insert_text((40, 40), "\u4e2d\u6587\u8bd1\u6587", fontname="china-s")
                for kind in ("mono", "dual"):
                    doc.save(output / f"source.{kind}.pdf")
            return type("Result", (), {"returncode": 0})()
        with self.store.connect() as db:db.execute("UPDATE jobs SET attempts=1")
        manifest_path = folder / "job.json"
        manifest = json.loads(manifest_path.read_text());manifest["redo_generation"] = 1;manifest_path.write_text(json.dumps(manifest))
        settings = self.root / "settings.json"
        runtime = dict(self.cfg, workers=1, qps=2);settings.write_text(json.dumps(runtime))
        with patch.dict("os.environ", {"CREDENTIALS_DIRECTORY":str(self.root), "PADDLEOCR_TOKEN_FILE":"%d/paddle_token"}), patch("run_job.subprocess.run", side_effect=translate) as execute:
            run_job.run(str(settings), row["job"])
        self.assertEqual(execute.call_args.kwargs["env"]["PADDLEOCR_TOKEN_FILE"], str(self.root / "paddle_token"))
        self.assertEqual(execute.call_args.kwargs["env"]["ZOTERO_TRANSLATION_MODEL_LOG"], str(folder / "models-1.jsonl"))
        self.assertIn("--ignore-cache", execute.call_args.args[0])
        engine = toml.load(folder / "attempts" / "000001" / "engine.toml")
        self.assertEqual(engine["translation"]["pool_max_workers"], 1)
        self.assertEqual(engine["translation"]["qps"], 2)
        CLIEnvSettingsModel.model_validate(engine).to_settings_model().validate_settings()
        result = json.loads((folder / "result-1.json").read_text())
        self.assertTrue(result["success"])
        self.assertEqual(set(result["outputs"]), {"mono","dual"})
        self.assertEqual(result["attempt"], 1)

    def test_runner_does_not_accept_artifacts_from_an_earlier_attempt(self):
        import run_job
        row = self.intake()
        folder = self.root / "jobs" / row["job"]
        old = folder / "output"
        old.mkdir()
        for kind in ("mono", "dual"):
            (old / f"source.{kind}.pdf").write_bytes(self.remote.data)
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET attempts=2")
        settings = self.root / "settings.json"
        settings.write_text(json.dumps(self.cfg))
        with patch.dict("os.environ", {"CREDENTIALS_DIRECTORY": str(self.root)}):
            with patch("run_job.subprocess.run", return_value=type("Result", (), {"returncode": 0})()):
                with self.assertRaisesRegex(ValueError, "Expected exactly one mono output"):
                    run_job.run(str(settings), row["job"])
        self.assertFalse(json.loads((folder / "result-2.json").read_text())["success"])

    def test_fallback_translation_waits_for_confirmed_primary_then_replaces_outputs(self):
        self.cfg["preferred_model_redo"] = True
        original = self.intake()
        self.complete(original, ["Index-Translate-9B"])
        self.worker.finish(original)
        with self.store.connect() as db:
            db.execute("UPDATE requests SET updated=? WHERE source=?", (time.time() - 120, original["source"]))
        old_outputs = self.store.rows("SELECT * FROM outputs ORDER BY kind")
        self.assertEqual(len(self.remote.published), 2)
        with patch("worker.primary_available", return_value=False), patch("worker.probe_primary", return_value=False) as probe:
            self.worker.schedule_redos()
        self.assertEqual(self.store.rows("SELECT state FROM requests")[0]["state"], "done")
        with patch("worker.primary_available", return_value=True):
            self.worker.schedule_redos()
        pending = self.store.rows("SELECT * FROM requests")[0]
        self.assertEqual(pending["state"], "redo")
        self.assertEqual(pending["redo_generation"], 1)
        self.assertEqual(pending["replaces_job"], original["job"])
        with patch("worker.primary_available", return_value=False):
            with self.assertRaises(Deferred):
                self.worker.intake(pending)
        with patch("worker.primary_available", return_value=True):
            self.worker.intake(pending)
        redo = self.store.rows("SELECT * FROM requests")[0]
        self.assertNotEqual(redo["job"], original["job"])
        self.assertEqual(redo["state"], "queued")
        manifest = json.loads((self.root / "jobs" / redo["job"] / "job.json").read_text())
        self.assertEqual(manifest["replaces_job"], original["job"])
        self.complete(redo, ["Index-Translate-35B-A3B"])
        self.worker.finish(redo)
        self.assertEqual(len(self.remote.published), 4)
        self.assertEqual({key for key, marker in self.remote.markers.items() if key in self.remote.trashed},
                         {output["item_key"] for output in old_outputs})
        self.assertEqual([r["state"] for r in self.store.rows("SELECT * FROM outputs WHERE job=?", (original["job"],))],
                         ["replaced", "replaced"])
        self.assertEqual([r["state"] for r in self.store.rows("SELECT * FROM outputs WHERE job=?", (redo["job"],))],
                         ["verified", "verified"])
        self.worker.finish(redo)
        self.assertEqual(len(self.remote.published), 4)

    def test_fallback_redo_preserves_old_outputs_and_retries_without_losing_lineage(self):
        self.cfg["preferred_model_redo"] = True
        original = self.intake()
        self.complete(original, ["Index-Translate-2B"])
        self.worker.finish(original)
        self.store.request(original["source"], state="redo", redo_generation=1, replaces_job=original["job"])
        with patch("worker.primary_available", return_value=True):
            self.worker.intake(self.store.rows("SELECT * FROM requests")[0])
        redo = self.store.rows("SELECT * FROM requests")[0]
        self.complete(redo, ["Index-Translate-9B"])
        self.worker.finish(redo)
        pending = self.store.rows("SELECT * FROM requests")[0]
        self.assertEqual(pending["state"], "done")
        self.assertEqual(pending["job"], original["job"])
        self.assertEqual(pending["replaces_job"], original["job"])
        self.assertFalse(self.remote.trashed)
        self.assertEqual(len(self.remote.published), 2)
        self.assertEqual([r["state"] for r in self.store.rows("SELECT * FROM outputs WHERE job=?", (original["job"],))],
                         ["verified", "verified"])

    def test_fallback_redo_discards_partial_outputs_and_keeps_duplicate_lineage(self):
        self.cfg["preferred_model_redo"] = True
        original = self.intake()
        self.remote.items["SRCXYZ23"] = dict(self.remote.items["SRCXYZ22"], key="SRCXYZ23")
        self.store.enqueue(["SRCXYZ23"])
        self.worker.intake(self.store.rows("SELECT * FROM requests WHERE source='SRCXYZ23'")[0])
        self.complete(original, ["Index-Translate-2B"])
        for row in self.store.rows("SELECT * FROM requests"):
            self.worker.finish(row)
        self.store.request(original["source"], state="redo", redo_generation=1, replaces_job=original["job"])
        with patch("worker.primary_available", return_value=True):
            self.worker.intake(self.store.rows("SELECT * FROM requests WHERE state='redo'")[0])
        redo = self.store.rows("SELECT * FROM requests WHERE state='queued'")[0]
        self.complete(redo, ["Index-Translate-9B"])
        stale_outputs = []
        for kind in ("mono", "dual"):
            key = base64.b32encode(hashlib.sha256((redo["parent"] + redo["job"] + kind).encode()).digest()).decode()[:8].replace("O", "8")
            marker = "paper-auto:" + redo["parent"] + ":" + redo["job"] + ":" + kind
            self.remote.publish(key, redo["parent"], "Stale fallback", kind + ".pdf",
                                self.remote.data, marker, 123456)
            with self.store.connect() as db:
                db.execute("INSERT INTO outputs(parent,job,kind,item_key,state) VALUES(?,?,?,?,'verified')",
                           (redo["parent"], redo["job"], kind, key))
            stale_outputs.append(key)
        self.worker.finish(redo)
        self.assertEqual(set(self.remote.trashed), set(stale_outputs))
        self.assertEqual({row["state"] for row in self.store.rows("SELECT * FROM outputs WHERE job=?", (redo["job"],))},
                         {"discarded"})
        rows = self.store.rows("SELECT * FROM requests")
        self.assertEqual({row["job"] for row in rows}, {original["job"]})
        self.assertEqual({row["redo_generation"] for row in rows}, {1})
        self.assertTrue(all(row["next_at"] > time.time() for row in rows))
        with self.store.connect() as db:
            db.execute("UPDATE requests SET updated=?", (time.time() - 120,))
        with patch("worker.primary_available", return_value=True):
            self.worker.schedule_redos()
        pending = self.store.rows("SELECT * FROM requests WHERE state='redo'")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["redo_generation"], 2)
        self.assertEqual(pending[0]["replaces_job"], original["job"])

    def test_partial_replacement_resumes_without_deleting_new_outputs(self):
        self.cfg["preferred_model_redo"] = True
        original = self.intake()
        self.complete(original, ["Index-Translate-9B"])
        self.worker.finish(original)
        self.store.request(original["source"], state="redo", redo_generation=1, replaces_job=original["job"])
        with patch("worker.primary_available", return_value=True):
            self.worker.intake(self.store.rows("SELECT * FROM requests")[0])
        redo = self.store.rows("SELECT * FROM requests")[0]
        self.complete(redo, ["Index-Translate-35B-A3B"])
        trash = self.remote.trash_output
        def interrupted(key, marker):
            trash(key, marker)
            raise httpx.ReadError("Lost response after trash")
        self.remote.trash_output = interrupted
        with self.assertRaises(httpx.ReadError):
            self.worker.finish(redo)
        self.assertEqual(len(self.remote.trashed), 1)
        self.assertEqual(len(self.remote.published), 4)
        self.remote.trash_output = trash
        self.worker.finish(redo)
        self.assertEqual(len(self.remote.trashed), 2)
        self.assertEqual(self.store.rows("SELECT state FROM requests")[0]["state"], "done")
        self.assertEqual([r["state"] for r in self.store.rows("SELECT * FROM outputs WHERE job=?", (redo["job"],))],
                         ["verified", "verified"])

    def test_redo_waits_to_launch_until_primary_is_available(self):
        self.cfg["preferred_model_redo"] = True
        original = self.intake()
        self.complete(original, ["Index-Translate-9B"])
        self.worker.finish(original)
        self.store.request(original["source"], state="redo", redo_generation=1, replaces_job=original["job"])
        with patch("worker.primary_available", return_value=True):
            self.worker.intake(self.store.rows("SELECT * FROM requests")[0])
        redo = self.store.rows("SELECT * FROM requests")[0]
        with patch("worker.primary_available", return_value=False), patch("worker.ensure_primary", return_value=False):
            self.worker.advance_jobs()
        self.assertEqual(self.units.launches, [])
        self.assertEqual(self.store.meta("queue_wait"), "preferred_model_recovery")
        self.assertEqual(self.store.rows("SELECT state FROM jobs WHERE id=?", (redo["job"],))[0]["state"], "ready")

    def test_redo_remote_outage_preserves_publication_and_recovers(self):
        self.cfg["preferred_model_redo"] = True
        self.cfg["max_remote_attempts"] = 1
        original = self.intake()
        self.complete(original, ["Index-Translate-9B"])
        self.worker.finish(original)
        self.store.request(original["source"], state="redo", redo_generation=1, replaces_job=original["job"])
        with patch("worker.primary_available", return_value=True):
            self.worker.intake(self.store.rows("SELECT * FROM requests")[0])
        redo = self.store.rows("SELECT * FROM requests")[0]
        self.complete(redo, ["Index-Translate-35B-A3B"])
        self.store.set_meta("poll_after", time.time() + 600)
        with patch("worker.httpx.get", return_value=httpx.Response(200, json={"tasks": []}, request=httpx.Request("GET", "http://local"))), \
                patch.object(self.remote, "publish", side_effect=RemoteRetry("Remote retryable HTTP 429", 180)):
            self.worker.step()
        pending = self.store.rows("SELECT * FROM requests")[0]
        self.assertEqual(pending["state"], "publishing")
        self.assertEqual(pending["remote_attempts"], 0)
        self.assertGreaterEqual(pending["next_at"], time.time() + 170)
        self.assertEqual(len(self.remote.published), 2)
        self.assertEqual({row["state"] for row in self.store.rows("SELECT * FROM outputs WHERE job=?", (original["job"],))},
                         {"verified"})
        self.store.request(redo["source"], next_at=0)
        with patch("worker.httpx.get", return_value=httpx.Response(200, json={"tasks": []}, request=httpx.Request("GET", "http://local"))):
            self.worker.step()
        self.assertEqual(self.store.rows("SELECT state FROM requests")[0]["state"], "done")
        self.assertEqual(len(self.remote.published), 4)
        self.assertEqual({row["state"] for row in self.store.rows("SELECT * FROM outputs WHERE job=?", (original["job"],))},
                         {"replaced"})

    def test_failed_redo_keeps_previous_translation_and_schedules_backoff(self):
        self.cfg["preferred_model_redo"] = True
        original = self.intake()
        self.complete(original, ["Index-Translate-9B"])
        self.worker.finish(original)
        self.store.request(original["source"], state="redo", redo_generation=1, replaces_job=original["job"])
        with patch("worker.primary_available", return_value=True):
            self.worker.intake(self.store.rows("SELECT * FROM requests")[0])
        redo = self.store.rows("SELECT * FROM requests")[0]
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='failed',error='engine failed' WHERE id=?", (redo["job"],))
            db.execute("UPDATE requests SET remote_attempts=4 WHERE source=?", (redo["source"],))
        self.worker.finish(redo)
        row = self.store.rows("SELECT * FROM requests")[0]
        self.assertEqual(row["state"], "done")
        self.assertEqual(row["job"], original["job"])
        self.assertEqual(row["remote_attempts"], 0)
        self.assertGreater(row["next_at"], time.time())
        self.assertFalse(self.remote.trashed)
        self.assertEqual(len(self.remote.published), 2)

    def test_only_fallback_or_mixed_jobs_are_redone(self):
        self.cfg["preferred_model_redo"] = True
        for models in (None, [], ["Index-Translate-35B-A3B"]):
            with self.subTest(models=models):
                row = self.intake()
                self.complete(row, models)
                self.worker.finish(row)
                with patch("worker.primary_available", return_value=True):
                    self.worker.schedule_redos()
                self.assertEqual(self.store.rows("SELECT state FROM requests")[0]["state"], "done")
                with self.store.connect() as db:
                    db.execute("DELETE FROM outputs")
                    db.execute("DELETE FROM requests")
                    db.execute("DELETE FROM jobs")
        row = self.intake()
        self.complete(row, ["Index-Translate-35B-A3B", "Index-Translate-9B"])
        self.worker.finish(row)
        with self.store.connect() as db:
            db.execute("UPDATE requests SET updated=? WHERE source=?", (time.time() - 120, row["source"]))
        with patch("worker.primary_available", return_value=True):
            self.worker.schedule_redos()
        self.assertEqual(self.store.rows("SELECT state FROM requests")[0]["state"], "redo")

    def test_duplicate_imports_schedule_only_one_redo(self):
        self.cfg["preferred_model_redo"] = True
        first = self.intake()
        self.remote.items["SRCXYZ23"] = dict(self.remote.items["SRCXYZ22"], key="SRCXYZ23")
        self.store.enqueue(["SRCXYZ23"])
        self.worker.intake(self.store.rows("SELECT * FROM requests WHERE source='SRCXYZ23'")[0])
        self.complete(first, ["Index-Translate-9B"])
        for row in self.store.rows("SELECT * FROM requests"):
            self.worker.finish(row)
        with self.store.connect() as db:
            db.execute("UPDATE requests SET updated=?", (time.time() - 120,))
        with patch("worker.primary_available", return_value=True):
            self.worker.schedule_redos()
        self.assertEqual(self.store.rows("SELECT COUNT(*) AS n FROM requests WHERE state='redo'")[0]["n"], 1)
        redo = self.store.rows("SELECT * FROM requests WHERE state='redo'")[0]
        with patch("worker.primary_available", return_value=True):
            self.worker.intake(redo)
        redo = self.store.rows("SELECT * FROM requests WHERE source=?", (redo["source"],))[0]
        self.complete(redo, ["Index-Translate-35B-A3B"])
        self.worker.finish(redo)
        self.assertEqual({row["job"] for row in self.store.rows("SELECT * FROM requests")}, {redo["job"]})
        with patch("worker.primary_available", return_value=True):
            self.worker.schedule_redos()
        self.assertEqual(self.store.rows("SELECT COUNT(*) AS n FROM requests WHERE state='redo'")[0]["n"], 0)

    def test_admission_url_uses_bridge_root(self):
        for base in ("http://127.0.0.1:8891", "http://127.0.0.1:8891/v1/"):
            with self.subTest(base=base), patch("worker.httpx.get") as get:
                get.return_value = httpx.Response(200, json={"models": {}}, request=httpx.Request("GET", "http://local"))
                primary_status({"model_base": base})
                get.assert_called_once_with("http://127.0.0.1:8891/admission", timeout=10)

    def test_recovery_probe_runs_once_after_primary_recovers(self):
        self.cfg["preferred_model_redo"] = True
        row = self.intake()
        self.complete(row, ["Index-Translate-9B"])
        self.worker.finish(row)
        with self.store.connect() as db:
            db.execute("UPDATE requests SET updated=? WHERE source=?", (time.time() - 120, row["source"]))
        with patch("worker.primary_available", return_value=False), patch("worker.probe_primary", return_value=False) as probe:
            self.worker.schedule_redos()
            self.worker.schedule_redos()
        probe.assert_called_once_with(self.cfg)
        self.assertEqual(self.store.rows("SELECT state FROM requests")[0]["state"], "done")

    def test_recovery_probe_requires_actual_primary_response(self):
        self.cfg["preferred_model_redo"] = True
        before = {"loaded": True, "models": [self.cfg["model"]], "probing": [], "circuits": {}, "successes": {}}
        after = dict(before, successes={self.cfg["model"]: 1})
        with patch("worker.primary_status", side_effect=[before, before, before]), patch("worker.httpx.post") as post:
            post.return_value = httpx.Response(200, json={"model": "Index-Translate-9B"})
            self.assertFalse(probe_primary(self.cfg))
            post.return_value = httpx.Response(200, json={"model": self.cfg["model"]})
            self.assertFalse(probe_primary(self.cfg))
        with patch("worker.primary_status", side_effect=[before, after]), patch("worker.httpx.post") as post:
            post.return_value = httpx.Response(200, json={"model": self.cfg["model"]})
            self.assertTrue(probe_primary(self.cfg))
            self.assertNotIn("max_tokens", post.call_args.kwargs["json"])
        with patch("worker.primary_status", return_value=before), patch("worker.httpx.post") as post:
            post.return_value = httpx.Response(504)
            self.assertFalse(probe_primary(self.cfg))

    def test_queue_schema_migration_preserves_existing_rows(self):
        path = self.root / "legacy.sqlite"
        with sqlite3.connect(path) as db:
            db.executescript("""
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE requests(source TEXT PRIMARY KEY, parent TEXT, title TEXT DEFAULT '',
                state TEXT NOT NULL DEFAULT 'waiting', job TEXT, source_md5 TEXT,
                next_at REAL DEFAULT 0, error TEXT DEFAULT '', retry_requested INTEGER DEFAULT 0, updated REAL NOT NULL);
            CREATE TABLE jobs(id TEXT PRIMARY KEY, state TEXT NOT NULL, attempts INTEGER DEFAULT 0,
                error TEXT DEFAULT '', created REAL NOT NULL);
            CREATE TABLE outputs(parent TEXT NOT NULL, job TEXT NOT NULL, kind TEXT NOT NULL,
                item_key TEXT NOT NULL UNIQUE, state TEXT NOT NULL DEFAULT 'planned', PRIMARY KEY(parent,job,kind));
            INSERT INTO requests(source,state,job,updated) VALUES('SRCXYZ22','done','abc',1);
            INSERT INTO jobs(id,state,created) VALUES('abc','translated',1);
            """)
        store = Store(path)
        self.assertEqual(store.rows("SELECT state,redo_generation,replaces_job FROM requests")[0]["redo_generation"], 0)
        self.assertEqual(store.rows("SELECT models FROM jobs")[0]["models"], "")
        worker = Worker(self.cfg, self.remote, store, self.units)
        with patch("worker.primary_available", return_value=True):
            worker.schedule_redos()
        self.assertEqual(store.rows("SELECT state FROM requests")[0]["state"], "done")

    def test_invalid_zotero_key_is_rejected_at_intake(self):
        for key in ("D7E66O6C", "ABCD1234", "ABCD0234"):
            with self.assertRaises(ValueError):self.store.enqueue([key])
        self.assertEqual(self.store.rows("SELECT * FROM requests"), [])

    def test_auth_and_intake_validation(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler(self.store, "secret"))
        t = threading.Thread(target=server.serve_forever);t.start()
        url = "http://127.0.0.1:" + str(server.server_port)
        try:
            self.assertEqual(httpx.get(url + "/status").status_code, 401)
            self.assertEqual(httpx.get(url + "/updates.json").json(), {"addons":{"paper-autotranslate@superjackche.github.io":{"updates":[]}}})
            headers = {"Authorization": "Bearer secret"}
            self.assertEqual(httpx.post(url + "/enqueue", headers=headers, json={"keys":["../bad"]}).status_code, 400)
            self.assertEqual(httpx.post(url + "/enqueue", headers=headers, json={"keys":["SRCXYZ22"]}).status_code, 200)
            self.assertEqual(len(self.store.rows("SELECT * FROM requests")), 1)
        finally:
            server.shutdown();t.join();server.server_close()


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {"zotero_base":"https://api.zotero.org", "webdav_base":"https://dav.example/zotero/", "request_timeout":10,
                    "max_zip_expanded_bytes":1000000, "max_pdf_bytes":1000000, "max_zip_bytes":1000000}
        self.r = Remote(self.cfg, {"user_id":1,"api_key":"api-secret","dav_username":"dav","dav_password":"dav-secret"})
        self.cloud, self.items, self.events = {}, {}, []
        self.delete_headers = []
        self.lose_post = False
        def transport(req):
            self.events.append((req.method, req.url.host, req.url.path))
            key = req.url.path.rsplit("/",1)[-1]
            if req.url.host == "api.zotero.org":
                self.assertEqual(req.headers.get("zotero-api-key"), "api-secret")
                self.assertNotIn("authorization",req.headers)
                if req.method == "DELETE":
                    self.delete_headers.append(req.headers)
                    self.items.pop(key, None)
                    return httpx.Response(204)
                if req.method == "POST":
                    item = json.loads(req.content)[0];self.items[item["key"]] = item
                    if self.lose_post:
                        self.lose_post = False
                        raise httpx.ReadError("Lost response",request=req)
                    return httpx.Response(200,json={"successful":{"0":{"key":item["key"]}},"failed":{}})
                if key in self.items:
                    return httpx.Response(200,json={"data":self.items[key]})
            else:
                self.assertNotIn("zotero-api-key",req.headers)
                self.assertTrue(req.headers.get("authorization","").startswith("Basic "))
                if req.method == "PUT":
                    self.assertEqual(req.headers.get("if-none-match"),"*")
                    if key in self.cloud:return httpx.Response(412)
                    self.cloud[key] = req.content
                    return httpx.Response(201)
                if key in self.cloud:return httpx.Response(200,content=self.cloud[key])
            return httpx.Response(404)
        self.r.client.close()
        self.r.client = httpx.Client(transport=httpx.MockTransport(transport))
        self.data = pdf_bytes()

    def tearDown(self):
        self.r.client.close()

    def test_invalid_key_is_rejected_before_cloud_io(self):
        with self.assertRaises(ValueError):self.r.item("D7E66O6C")
        self.assertEqual(self.events, [])

    def publish(self):
        self.r.publish("RESULT22","PAPER222","Chinese","translated.pdf",self.data,"paper-auto:test",123456)

    def test_readback_before_metadata_and_idempotent_lost_post(self):
        self.lose_post = True
        with self.assertRaises(httpx.ReadError):self.publish()
        self.publish()
        self.assertEqual(sum(method=="POST" for method,_,_ in self.events),1)
        self.assertEqual(sum(method=="PUT" for method,_,_ in self.events),2)
        post_index=next(i for i,x in enumerate(self.events) if x[0]=="POST")
        self.assertIn(("GET","dav.example","/zotero/RESULT22.zip"),self.events[:post_index])
        self.assertIn(("GET","dav.example","/zotero/RESULT22.prop"),self.events[:post_index])

    def test_standalone_outputs_have_no_parent_and_preserve_collections(self):
        for _ in range(2):
            self.r.publish("RESULT22", None, "Review - Chinese", "translated.pdf", self.data,
                           "paper-auto:test", 123456, collections=["REVIEW22"])
        self.assertNotIn("parentItem", self.items["RESULT22"])
        self.assertEqual(self.items["RESULT22"]["collections"], ["REVIEW22"])
        self.assertEqual(sum(method=="POST" for method,_,_ in self.events), 1)
        self.items["RESULT22"]["parentItem"] = "PAPER222"
        with self.assertRaises(Conflict):
            self.r.publish("RESULT22", None, "Review - Chinese", "translated.pdf", self.data,
                           "paper-auto:test", 123456, collections=["REVIEW22"])

    def test_cloud_conflict_is_not_overwritten(self):
        self.cloud["RESULT22.zip"] = archive(self.data+b"different", "translated.pdf")
        with self.assertRaises(Conflict):self.publish()
        self.assertFalse(any(x[0] in ("POST","PUT") for x in self.events))

    def test_incomplete_source_and_expanded_archive_limits(self):
        self.cloud["SRCXYZ22.prop"] = b'<properties><mtime>1</mtime><hash>'+b"0"*32+b'</hash></properties>'
        self.cloud["SRCXYZ22.zip"] = archive(self.data)
        with self.assertRaises(Deferred):self.r.download("SRCXYZ22","source.pdf")
        self.cloud["SRCXYZ22.prop"] = b"<broken"
        with self.assertRaises(ValueError):self.r.download("SRCXYZ22","source.pdf")
        with self.assertRaises(ValueError):pdf_from_zip(archive(b"x"*100),"source.pdf",10)
        with self.assertRaises(ValueError):pdf_from_zip(archive(b"x"),"../source.pdf",100)

    def test_metadata_filename_can_arrive_before_renamed_zip(self):
        self.cloud["SRCXYZ22.prop"] = b'<properties><mtime>1</mtime><hash>'+hashlib.md5(self.data).hexdigest().encode()+b'</hash></properties>'
        self.cloud["SRCXYZ22.zip"] = archive(self.data, "old.pdf")
        with self.assertRaises(Deferred):self.r.download("SRCXYZ22", "new.pdf")

    def test_lock_and_throttle_defer_without_hidden_retries(self):
        for code in (409,429,503):
            with self.subTest(status=code):
                calls=[]
                def blocked(req):
                    calls.append(req)
                    return httpx.Response(code,headers={"Retry-After":"7"})
                self.r.client.close()
                self.r.client=httpx.Client(transport=httpx.MockTransport(blocked))
                self.r.cooldowns.clear()
                with self.assertRaises(RemoteRetry) as exc:self.r.item("SRCXYZ22")
                self.assertEqual(exc.exception.seconds,7)
                with self.assertRaisesRegex(Deferred, "cooldown"):
                    self.r.item("SRCXYZ22")
                self.assertEqual(len(calls),1)

    def test_trash_output_checks_marker_version_and_readback(self):
        self.items["RESULT22"] = {"key": "RESULT22", "version": 3, "tags": [{"tag": "paper-auto:test"}]}
        self.assertTrue(self.r.trash_output("RESULT22", "paper-auto:test"))
        self.assertIn(("DELETE", "api.zotero.org", "/users/1/items/RESULT22"), self.events)
        self.assertEqual(self.delete_headers[-1]["If-Unmodified-Since-Version"], "3")
        self.assertNotIn("If-Match", self.delete_headers[-1])
        self.assertIsNone(self.items.get("RESULT22"))
        self.items["RESULT22"] = {"key": "RESULT22", "version": 3, "tags": [{"tag": "paper-auto:other"}]}
        with self.assertRaises(Conflict):
            self.r.trash_output("RESULT22", "paper-auto:test")

    def test_user_trashed_output_is_not_restored(self):
        self.items["RESULT22"] = {"deleted":1}
        with self.assertRaises(Conflict):self.publish()
        self.assertFalse(self.cloud)


if __name__ == "__main__":
    unittest.main()
