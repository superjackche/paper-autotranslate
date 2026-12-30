"""One durable queue worker; translation runs in an independent systemd unit."""
import base64
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import time
import zipfile

import fitz
import httpx

from core import Conflict, Deferred, RemoteRetry, TAG, atomic_bytes, atomic_json, digest, generated


def retry_delay(poll_seconds: int, failures: int) -> int:
    return min(900, poll_seconds * 2 ** min(failures - 1, 6))


def job_models(folder, job):
    receipt = folder / ("result-" + str(job["attempts"]) + ".json")
    if not receipt.exists():
        return None
    result = json.loads(receipt.read_text())
    models = result.get("models") if isinstance(result, dict) else None
    return sorted(set(models)) if isinstance(models, list) and all(isinstance(m, str) and m for m in models) else None


def admission_url(cfg):
    base = cfg["model_base"].rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3].rstrip("/")
    return base + "/admission"


def primary_status(cfg):
    try:
        response = httpx.get(admission_url(cfg), timeout=10)
        response.raise_for_status()
        state = response.json().get("models", {})
        return state if isinstance(state, dict) else {}
    except (httpx.HTTPError, AttributeError, TypeError, ValueError):
        return {}


def redo_delay(generation):
    return min(60 * 2 ** min(max(generation, 1) - 1, 4), 900)


def primary_available(cfg, state=None):
    if not cfg.get("preferred_model_redo", False):
        return False
    if state is None:
        state = primary_status(cfg)
    if (not state.get("loaded") or cfg["model"] not in state.get("models", [])
            or cfg["model"] in state.get("probing", [])):
        return False
    circuit = state.get("circuits", {}).get(cfg["model"], {})
    return (state.get("successes", {}).get(cfg["model"], 0) > 0
            and circuit.get("retry_in_seconds", 0) <= 0)


def probe_primary(cfg):
    state = primary_status(cfg)
    if (not state.get("loaded") or cfg["model"] not in state.get("models", [])
            or cfg["model"] in state.get("probing", [])
            or state.get("circuits", {}).get(cfg["model"], {}).get("retry_in_seconds", 0) > 0):
        return False
    before = state.get("successes", {}).get(cfg["model"], 0)
    try:
        response = httpx.post(cfg["model_base"].rstrip("/") + "/chat/completions", timeout=130,
                              json={"model": cfg["model"], "messages": [{"role": "user", "content": "Hello"}],
                                    "stream": False})
        if response.status_code != 200 or response.json().get("model") != cfg["model"]:
            return False
    except (httpx.HTTPError, AttributeError, TypeError, ValueError):
        return False
    after = primary_status(cfg)
    return (after.get("successes", {}).get(cfg["model"], 0) > before
            and cfg["model"] not in after.get("probing", [])
            and after.get("circuits", {}).get(cfg["model"], {}).get("retry_in_seconds", 0) <= 0)


def ensure_primary(cfg, store):
    if primary_available(cfg):
        return True
    if store.rows("SELECT id FROM jobs WHERE state='running'"):
        return False
    if time.time() < store.meta("last_primary_probe", 0) + 60:
        return False
    store.set_meta("last_primary_probe", time.time())
    return probe_primary(cfg) and primary_available(cfg)


def available_memory():
    fields = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
    return int(fields["MemAvailable"].split()[0]) * 1024


class Units:
    def __init__(self, cfg):
        self.cfg = cfg

    def active(self, job):
        r = subprocess.run(["systemctl", "show", "zotero-paper-" + job + ".service",
                            "-p", "LoadState", "-p", "ActiveState"], capture_output=True, text=True)
        fields = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
        if fields.get("LoadState") == "not-found":
            return False
        if r.returncode:
            raise RuntimeError("Could not query translation unit")
        return fields.get("ActiveState") in ("active", "activating", "deactivating")

    def launch(self, job):
        subprocess.run(["sudo", "-n", self.cfg["job_launcher"], job], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Worker:
    def __init__(self, cfg, remote, store, units):
        self.cfg, self.remote, self.store, self.units = cfg, remote, store, units
        self.root = Path(cfg["state_dir"])
        self.root.joinpath("jobs").mkdir(exist_ok=True)
        profile = {k: cfg[k] for k in ("model", "model_base", "language_in", "language_out", "profile_revision")}
        if cfg.get("paddle_config_sha256"):
            profile["paddle_config_sha256"] = cfg["paddle_config_sha256"]
        self.profile = digest(json.dumps(profile, sort_keys=True).encode())

    def discover(self):
        previous = self.store.meta("version")
        changed, version = self.remote.changed(previous or 0)
        # First run establishes a baseline; it never translates an existing library implicitly.
        known = set(self.store.meta("known_sources", []))
        if previous is not None:
            keys = [i["key"] for i in changed if i.get("itemType") == "attachment"
                    and i.get("contentType") == "application/pdf" and not generated(i) and i["key"] not in known]
            for n in range(0, len(keys), 100):
                self.store.enqueue(keys[n:n + 100])
        self.store.set_meta("known_sources", sorted(known | {i["key"] for i in changed}))
        self.store.set_meta("version", version)
        self.store.set_meta("last_poll", time.time())
        self.store.set_meta("discovery_error", "")

    def source(self, key):
        source = self.remote.item(key)
        if not source:
            return None, None
        parent = self.remote.item(source.get("parentItem", "")) if source.get("parentItem") else None
        return source, parent

    def intake(self, row):
        if (row.get("redo_generation", 0) or 0):
            if not ensure_primary(self.cfg, self.store):
                raise Deferred("Waiting for preferred model recovery", 30)
        source, parent = self.source(row["source"])
        if not source:
            # A plugin can notify before the desktop metadata sync has completed.
            raise Deferred("Waiting for Zotero metadata sync")
        if source.get("deleted") or (parent and parent.get("deleted")):
            self.store.request(row["source"], state="cancelled", error="Source deleted")
            return
        if generated(source):
            self.store.request(row["source"], state="skipped", error="Generated translation")
            return
        if source.get("parentItem") and not parent:
            raise Deferred("Waiting for parent paper metadata")
        if parent and parent.get("itemType") not in self.cfg["paper_types"]:
            self.store.request(row["source"], state="skipped", error="Not an original paper PDF")
            return
        if source.get("linkMode") not in ("imported_file", "imported_url") or source.get("contentType") != "application/pdf":
            self.store.request(row["source"], state="skipped", error="Requires a stored PDF attachment")
            return
        paper = parent or source
        self.store.request(row["source"], parent=paper["key"], title=paper.get("title") or source["filename"])
        if shutil.disk_usage(self.root).free < self.cfg["min_free_bytes"]:
            raise Deferred("Waiting for configured disk reserve", 300)
        data, md5 = self.remote.download(row["source"], source["filename"])
        with fitz.open(stream=data, filetype="pdf") as pdf:
            if pdf.needs_pass:
                raise ValueError("Encrypted PDF needs a readable source")
            pages = len(pdf)
            text = "".join(pdf[n].get_text() for n in range(min(3, pages)))
        latin = sum(c.isascii() and c.isalpha() for c in text)
        cjk = sum("\u4e00" <= c <= "\u9fff" for c in text)
        if cjk > latin or str(paper.get("language", "")).lower() in ("zh", "zh-cn", "chinese", "\u4e2d\u6587"):
            self.store.request(row["source"], state="skipped", error="Already Chinese")
            return
        job = digest((digest(data) + self.profile).encode())
        generation = row.get("redo_generation", 0) or 0
        replaces = row.get("replaces_job", "") if generation else ""
        if generation:
            job = digest((digest(data) + self.profile + str(generation) + replaces).encode())
        folder = self.root / "jobs" / job
        folder.mkdir(exist_ok=True)
        source_file = folder / "source.pdf"
        if source_file.exists() and digest(source_file.read_bytes()) != digest(data):
            raise Conflict("Cached source hash mismatch")
        if not source_file.exists():
            atomic_bytes(source_file, data)
        manifest = folder / "job.json"
        if not manifest.exists():
            atomic_json(manifest, {"id": job, "source_sha256": digest(data), "profile": self.profile,
                                   "settings": self.cfg, "source_pages": pages,
                                   "redo_generation": generation, "replaces_job": replaces})
        with self.store.connect() as db:
            db.execute("INSERT OR IGNORE INTO jobs(id,state,created) VALUES(?,'ready',?)", (job, time.time()))
            if row["retry_requested"] and row["job"] == job:
                db.execute(
                    """UPDATE jobs SET state='ready',error='',next_at=0,retry_base_attempt=attempts
                       WHERE id=? AND state='failed'""", (job,),
                )
        self.store.request(
            row["source"], job=job, source_md5=md5, state="queued", error="", next_at=0,
            retry_requested=0, remote_attempts=0, redo_generation=generation, replaces_job=replaces,
        )

    def reconcile_active_jobs(self) -> int:
        running = 0
        for job in self.store.rows("SELECT * FROM jobs WHERE state='running'"):
            # A receipt may appear before systemd has reaped every child and released memory.
            if self.units.active(job["id"]):
                running += 1
                continue
            folder = self.root / "jobs" / job["id"]
            result_file = folder / ("result-" + str(job["attempts"]) + ".json")
            if result_file.exists():
                try:
                    result = json.loads(result_file.read_text())
                    if type(result["success"]) is not bool or (
                        result["success"] and set(result.get("outputs", {})) != {"mono", "dual"}
                    ):
                        raise ValueError("Invalid attempt receipt")
                except (ValueError, KeyError, TypeError):
                    state, error = "failed", "Invalid translation attempt receipt"
                else:
                    state = "translated" if result["success"] else "failed"
                    error = result.get("error", "")
                    with self.store.connect() as db:
                        db.execute("UPDATE jobs SET models=? WHERE id=?", (json.dumps(result.get("models")), job["id"]))
                next_at = 0
            else:
                # Keep the immutable source and BabelDOC cache, and reserve a fresh attempt directory.
                used = job["attempts"] - job["retry_base_attempt"]
                state = "ready" if used < self.cfg["max_interrupted_attempts"] else "failed"
                error = "Translation process interrupted"
                next_at = time.time() + retry_delay(self.cfg["poll_seconds"], max(1, used))
            with self.store.connect() as db:
                db.execute("UPDATE jobs SET state=?,error=?,next_at=? WHERE id=?",
                           (state, error, next_at, job["id"]))
        return running

    def advance_jobs(self) -> None:
        running = self.reconcile_active_jobs()
        if running >= self.cfg["max_parallel_jobs"] or self.store.meta("paused", False):
            return
        pending = self.store.rows(
            """SELECT * FROM jobs WHERE state='ready' AND next_at<=? AND EXISTS (
               SELECT 1 FROM requests WHERE requests.job=jobs.id
               AND requests.state IN ('queued','publishing')) ORDER BY created""", (time.time(),),
        )
        eligible, waiting_redo = [], False
        primary_state = None
        for job in pending:
            manifest = json.loads((self.root / "jobs" / job["id"] / "job.json").read_text())
            if manifest.get("redo_generation", 0):
                if primary_state is None:
                    primary_state = primary_status(self.cfg)
                if not primary_available(self.cfg, primary_state):
                    waiting_redo = True
                    if running == 0 and ensure_primary(self.cfg, self.store):
                        eligible.append(job)
                    continue
            eligible.append(job)
        if not eligible:
            self.store.set_meta("queue_wait", "preferred_model_recovery" if waiting_redo else "")
            return
        pending = eligible
        if shutil.disk_usage(self.root).free < self.cfg["min_free_bytes"]:
            self.store.set_meta("queue_wait", "disk_space")
            return
        if available_memory() < self.cfg["min_available_memory_bytes"]:
            self.store.set_meta("queue_wait", "memory")
            return
        # Respect an already-running manual PDF2zh batch before starting our next file.
        try:
            response = httpx.get(self.cfg["manual_server"] + "/api/tasks", timeout=10)
            response.raise_for_status()
            tasks = response.json()["tasks"]
            if not isinstance(tasks, list) or any(not isinstance(task, dict) for task in tasks):
                raise ValueError("Malformed manual task inventory")
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            self.store.set_meta("queue_wait", "manual_server_unavailable")
            return
        if any(task.get("active") for task in tasks):
            self.store.set_meta("queue_wait", "manual_translation")
            return
        self.store.set_meta("queue_wait", "")
        # Alternate FIFO and shortest-first so neither old nor short papers starve.
        short = self.store.meta("prefer_short", False)
        job = min(pending, key=lambda j: (json.loads((self.root / "jobs" / j["id"] / "job.json").read_text())["source_pages"], j["created"])) if short else pending[0]
        with self.store.connect() as db:
            claim = db.execute(
                """UPDATE jobs SET state='running',attempts=attempts+1,error='',next_at=0
                   WHERE id=? AND state='ready' AND attempts=? AND next_at<=?""",
                (job["id"], job["attempts"], time.time()),
            )
            if claim.rowcount != 1:
                return
        try:
            self.units.launch(job["id"])
            self.store.set_meta("prefer_short", not short)
        except (OSError, subprocess.SubprocessError):
            # The launch may have reached systemd; inspect the same unit before deciding.
            if not self.units.active(job["id"]):
                with self.store.connect() as db:
                    db.execute("UPDATE jobs SET state='failed',error='Could not launch translation unit' WHERE id=?", (job["id"],))

    def discard_redo_outputs(self, row, job):
        for output in self.store.rows("SELECT * FROM outputs WHERE job=? AND state IN ('planned','verified')", (job["id"],)):
            marker = TAG + row["parent"] + ":" + job["id"] + ":" + output["kind"]
            self.remote.trash_output(output["item_key"], marker)
            with self.store.connect() as db:
                db.execute("UPDATE outputs SET state='discarded' WHERE job=? AND kind=?",
                           (job["id"], output["kind"]))

    def restore_previous(self, row, job, error):
        generation = row.get("redo_generation", 0) or 0
        updated = time.time()
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='failed',error=? WHERE id=?", (error, job["id"]))
            db.execute("UPDATE requests SET job=?,redo_generation=?,replaces_job=?,state='done',error=?,next_at=?,updated=?,remote_attempts=0 WHERE source=?",
                       (row["replaces_job"], generation, row["replaces_job"], error, updated + redo_delay(generation), updated, row["source"]))
            db.execute("UPDATE requests SET job=?,redo_generation=?,replaces_job=?,state='done',error=?,next_at=?,updated=?,remote_attempts=0 WHERE parent=? AND job=? AND state='done'",
                       (row["replaces_job"], generation, row["replaces_job"], error, updated + redo_delay(generation), updated,
                        row["parent"], row["replaces_job"]))

    def retry_remote(self, row: dict[str, object], error: str, retry_after: float = 0) -> None:
        current = self.store.rows(
            "SELECT remote_attempts FROM requests WHERE source=?", (row["source"],),
        )[0]
        attempts = current["remote_attempts"] + 1
        delay = max(retry_after, retry_delay(self.cfg["poll_seconds"], attempts))
        if row.get("replaces_job"):
            # A redo must remain resumable across transient cloud outages and partial
            # publication. Reset the per-attempt budget instead of abandoning its lineage.
            self.store.request(
                row["source"], next_at=time.time() + delay, error=error, remote_attempts=0,
            )
            return
        if attempts >= self.cfg.get("max_remote_attempts", 5):
            self.store.request(
                row["source"], state="failed", error=f"{error}; remote retry budget exhausted",
                next_at=0, remote_attempts=attempts,
            )
        else:
            self.store.request(
                row["source"], next_at=time.time() + delay, error=error, remote_attempts=attempts,
            )

    def finish(self, row):
        jobs = self.store.rows("SELECT * FROM jobs WHERE id=?", (row["job"],))
        job = jobs[0]
        if job["state"] == "failed":
            if row.get("replaces_job"):
                self.discard_redo_outputs(row, job)
                previous = self.store.rows("SELECT * FROM outputs WHERE job=? AND state='verified' ORDER BY kind",
                                           (row["replaces_job"],))
                if {output["kind"] for output in previous} == {"mono", "dual"}:
                    self.restore_previous(row, job, job["error"])
                    return
            self.store.request(row["source"], state="failed", error=job["error"])
            return
        if job["state"] != "translated":
            return
        source, parent = self.source(row["source"])
        if not source or source.get("deleted") or (source.get("parentItem") and not parent) or (parent and parent.get("deleted")):
            self.store.request(row["source"], state="cancelled", error="Source or parent removed")
            return
        if (parent or source)["key"] != row["parent"] or self.remote.prop(row["source"])[0] != row["source_md5"]:
            raise Conflict("Source changed; translated snapshot preserved without attaching")
        folder = self.root / "jobs" / row["job"]
        result = json.loads((folder / ("result-" + str(job["attempts"]) + ".json")).read_text())
        manifest = json.loads((folder / "job.json").read_text())
        if "attempt" in result and (
            result["attempt"] != job["attempts"]
            or result.get("source_sha256") != manifest["source_sha256"]
            or result.get("profile") != manifest["profile"]
        ):
            raise Conflict("Translation attempt receipt does not match its source or profile")
        previous = []
        if row.get("replaces_job"):
            models = job_models(folder, job)
            if models != [self.cfg["model"]]:
                old_outputs = self.store.rows("SELECT * FROM outputs WHERE job=? AND state='verified' ORDER BY kind",
                                              (row["replaces_job"],))
                if {output["kind"] for output in old_outputs} != {"mono", "dual"}:
                    raise Conflict("Previous translation outputs are incomplete")
                self.discard_redo_outputs(row, job)
                self.restore_previous(row, job, "Redo did not use only the preferred model")
                return
            previous_job = self.store.rows("SELECT * FROM jobs WHERE id=?", (row["replaces_job"],))
            if len(previous_job) != 1:
                raise Conflict("Previous translation identity is missing")
            old_manifest = json.loads((self.root / "jobs" / row["replaces_job"] / "job.json").read_text())
            if old_manifest["source_sha256"] != manifest["source_sha256"]:
                raise Conflict("Source changed before preferred-model replacement")
            previous = self.store.rows("SELECT * FROM outputs WHERE job=? AND parent=? ORDER BY kind",
                                       (row["replaces_job"], row["parent"]))
            if {output["kind"] for output in previous} != {"mono", "dual"}:
                raise Conflict("Previous translation outputs are incomplete")
        if row["state"] != "publishing":
            self.store.request(row["source"], state="publishing", remote_attempts=0)
        for kind in ("mono", "dual"):
            output = result["outputs"][kind]
            path = folder / output["filename"]
            data = path.read_bytes()
            if digest(data) != output["sha256"]:
                raise Conflict("Translation output hash mismatch")
            # Zotero forbids O; 8 is outside Base32, so this mapping preserves key identity.
            item_key = base64.b32encode(hashlib.sha256((row["parent"] + row["job"] + kind).encode()).digest()).decode()[:8].replace("O", "8")
            marker = TAG + row["parent"] + ":" + row["job"] + ":" + kind
            lang = manifest["settings"]["language_out"]
            filename = row["parent"] + "." + lang + "." + kind + ".pdf"
            with self.store.connect() as db:
                db.execute("INSERT OR IGNORE INTO outputs(parent,job,kind,item_key) VALUES(?,?,?,?)",
                           (row["parent"], row["job"], kind, item_key))
            title = "\u4e2d\u6587\u8bd1\u6587" if kind == "mono" else "\u4e2d\u82f1\u5bf9\u7167"
            if not parent:
                title = row["title"] + " - " + title
            self.remote.publish(item_key, parent["key"] if parent else None, title,
                                filename, data, marker, output["mtime"],
                                source.get("collections", []) if not parent else None)
            with self.store.connect() as db:
                db.execute("UPDATE outputs SET state='verified' WHERE parent=? AND job=? AND kind=?",
                           (row["parent"], row["job"], kind))
        if previous:
            for output in previous:
                if output["state"] == "replaced":
                    existing = self.remote.item(output["item_key"])
                    if existing and not existing.get("deleted"):
                        raise Conflict("Previous output was restored and needs review")
                    continue
                marker = TAG + row["parent"] + ":" + row["replaces_job"] + ":" + output["kind"]
                self.remote.trash_output(output["item_key"], marker)
                with self.store.connect() as db:
                    db.execute("UPDATE outputs SET state='replaced' WHERE job=? AND kind=?",
                               (row["replaces_job"], output["kind"]))
            with self.store.connect() as db:
                db.execute("UPDATE requests SET job=?,redo_generation=?,replaces_job=? WHERE job=? AND parent=? AND state='done'",
                           (job["id"], row.get("redo_generation", 0), row["replaces_job"], row["replaces_job"], row["parent"]))
        self.store.request(row["source"], state="done", error="", next_at=0, remote_attempts=0)

    def schedule_redos(self):
        if not self.cfg.get("preferred_model_redo", False) or self.store.meta("paused", False):
            return
        candidates = []
        rows = self.store.rows("SELECT r.*,j.models FROM requests r LEFT JOIN jobs j ON j.id=r.job WHERE r.state='done' ORDER BY r.updated")
        lineages = {}
        for row in rows:
            lineages.setdefault(row["replaces_job"] or row["job"], []).append(row)
        for identity, group in lineages.items():
            row = group[0]
            try:
                models = json.loads(row["models"]) if row["models"] else None
            except (TypeError, ValueError):
                models = None
            if not models or models == [self.cfg["model"]]:
                continue
            generation = max((item.get("redo_generation", 0) or 0) for item in group) + 1
            ready_at = min(item["updated"] + redo_delay(item.get("redo_generation", 0) or 0)
                           for item in group)
            if time.time() >= ready_at:
                candidates.append((row, generation))
        if not candidates:
            return
        if not ensure_primary(self.cfg, self.store):
            return
        for row, generation in candidates:
            self.store.request(row["source"], state="redo", error="", next_at=0, remote_attempts=0,
                               redo_generation=generation, replaces_job=row["replaces_job"] or row["job"])

    def step(self):
        if not self.store.meta("paused", False) and time.time() >= self.store.meta("poll_after", 0):
            try:
                self.discover()
            except (httpx.HTTPError, Deferred, RuntimeError, ValueError) as exc:
                self.store.set_meta("discovery_error", str(exc))
            self.store.set_meta("poll_after", time.time() + self.cfg["poll_seconds"])
        # Prepare one source per pass so bulk downloads cannot delay launch or publication.
        intake_attempted = False
        for row in self.store.rows("SELECT * FROM requests WHERE state NOT IN ('done','skipped','cancelled','failed') AND next_at<=? ORDER BY updated", (time.time(),)):
            try:
                if row["state"] in ("waiting", "redo"):
                    if row["state"] == "redo" and not ensure_primary(self.cfg, self.store):
                        self.store.request(row["source"], next_at=time.time() + 30,
                                           error="Waiting for preferred model recovery")
                        continue
                    if not intake_attempted and not self.store.meta("paused", False):
                        intake_attempted = True
                        self.intake(row)
                else:
                    self.finish(row)
            except RemoteRetry as exc:
                self.retry_remote(row, str(exc), exc.seconds)
            except Deferred as exc:
                self.store.request(row["source"], next_at=time.time() + exc.seconds, error=str(exc))
            except httpx.RequestError as exc:
                # Reconcile immutable keys on the next pass; never invent another output key.
                self.retry_remote(row, type(exc).__name__)
            except httpx.HTTPStatusError as exc:
                self.store.request(row["source"], state="failed", error=f"Remote HTTP {exc.response.status_code}")
            except (ValueError, Conflict, RuntimeError, OSError, zipfile.BadZipFile) as exc:
                self.store.request(row["source"], state="failed", error=str(exc))
        self.schedule_redos()
        self.advance_jobs()
