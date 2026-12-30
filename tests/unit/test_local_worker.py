"""Unit tests for the Docker Compose subprocess dispatch worker."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from paper_auto.dispatch import write_spool
from paper_auto.local_worker import SubprocessDispatchShim


def _job_id(char: str) -> str:
    return char * 64


def test_local_worker_spawns_tracks_and_stops_job(tmp_path: Path) -> None:
    spool = tmp_path / "dispatch"
    jobs_dir = tmp_path / "jobs"
    jid = _job_id("a")
    (jobs_dir / jid).mkdir(parents=True)

    shim = SubprocessDispatchShim(
        spool,
        jobs_dir,
        command_factory=lambda req, wd: [sys.executable, "-c", "import time; time.sleep(30)"],
        stop_timeout_seconds=3.0,
    )
    try:
        write_spool(spool, {"job_id": jid, "target": "paper-job", "command": "start", "attempt": 1})
        results = shim.scan_once()
        assert len(results) == 1
        assert results[0][0] == "dispatched"
        status = json.loads((spool / "unit-status.json").read_text(encoding="utf-8"))
        assert status["units"][jid]["state"] == "active"

        write_spool(spool, {"job_id": jid, "target": "paper-job", "command": "stop", "attempt": 1})
        shim.scan_once()
        status = json.loads((spool / "unit-status.json").read_text(encoding="utf-8"))
        assert status["units"][jid]["state"] == "inactive"
    finally:
        shim.shutdown()


def test_local_worker_reaps_completed_process(tmp_path: Path) -> None:
    spool = tmp_path / "dispatch"
    jobs_dir = tmp_path / "jobs"
    jid = _job_id("b")
    (jobs_dir / jid).mkdir(parents=True)
    marker = jobs_dir / jid / "ran.txt"

    shim = SubprocessDispatchShim(
        spool,
        jobs_dir,
        command_factory=lambda req, wd: [
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(marker)!r}).write_text(\"ok\")",
        ],
    )
    try:
        write_spool(spool, {"job_id": jid, "target": "paper-job", "command": "start"})
        shim.scan_once()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not marker.is_file():
            time.sleep(0.05)
        assert marker.read_text(encoding="utf-8") == "ok"
        time.sleep(0.1)
        shim.scan_once()
        status = json.loads((spool / "unit-status.json").read_text(encoding="utf-8"))
        assert status["units"][jid]["state"] == "inactive"
    finally:
        shim.shutdown()
