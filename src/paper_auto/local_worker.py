"""Subprocess-based dispatch worker for Docker Compose and local deployments.

Consumes the exact same dispatch spool format as ``dispatch_shim.py`` without
requiring systemd or rootless Podman Quadlets. Each accepted job runs in an
isolated Python subprocess (``python -m paper_auto.job_runner --work-dir ...``)
and reports live unit states via ``unit-status.json``.
"""
from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

from .dispatch_shim import DispatchError, DispatchRequest, DispatchShim


class SubprocessDispatchShim(DispatchShim):
    """Run dispatched translation jobs as managed child processes."""

    def __init__(
        self,
        spool: Path,
        jobs_dir: Path,
        *,
        command_factory: Callable[[DispatchRequest, Path], list[str]] | None = None,
        stop_timeout_seconds: float = 10.0,
    ) -> None:
        super().__init__(spool)
        self.jobs_dir = Path(jobs_dir)
        self._command_factory = command_factory or self._default_command
        self._stop_timeout = float(stop_timeout_seconds)
        self._procs: dict[str, subprocess.Popen[bytes]] = {}

    @staticmethod
    def _default_command(request: DispatchRequest, work_dir: Path) -> list[str]:
        cmd = [
            sys.executable,
            "-m",
            "paper_auto.job_runner",
            "--work-dir",
            str(work_dir),
        ]
        if request.attempt is not None:
            cmd.extend(["--attempt", str(request.attempt)])
        return cmd

    def _reap(self, job_id: str) -> subprocess.Popen[bytes] | None:
        proc = self._procs.get(job_id)
        if proc is None:
            return None
        if proc.poll() is not None:
            self._procs.pop(job_id, None)
            return None
        return proc

    def _unit_state(self, request: DispatchRequest) -> str:
        proc = self._reap(request.job_id)
        if proc is not None:
            return "active"
        return "inactive"

    def _terminate(self, job_id: str) -> None:
        proc = self._reap(job_id)
        if proc is None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=self._stop_timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        self._procs.pop(job_id, None)

    def _spawn(self, request: DispatchRequest) -> None:
        work_dir = self.jobs_dir / request.job_id
        if not work_dir.is_dir():
            raise DispatchError(f"job_dir_missing:{work_dir}")
        cmd = self._command_factory(request, work_dir)
        env = os.environ.copy()
        env["PAPER_AUTO_JOB_DIR"] = str(work_dir)
        if request.attempt is not None:
            env["PAPER_AUTO_ATTEMPT"] = str(request.attempt)
        if request.target == "paper-compat":
            env.setdefault("PAPER_AUTO_ENGINE_MODE", "compat")
        self._procs[request.job_id] = subprocess.Popen(cmd, env=env)

    def _action(self, request: DispatchRequest, action: str) -> None:
        if action in {"dispatched", "status"}:
            return
        if action == "stop":
            self._terminate(request.job_id)
            return
        if action == "restart":
            self._terminate(request.job_id)
            self._spawn(request)
            return
        if action == "start":
            if self._reap(request.job_id) is None:
                self._spawn(request)
            return
        raise DispatchError(f"unsupported_action:{action}")

    def shutdown(self) -> None:
        for job_id in list(self._procs):
            self._terminate(job_id)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Paper AutoTranslate V5 subprocess worker for Docker Compose"
    )
    parser.add_argument(
        "--spool",
        type=Path,
        default=Path(os.environ.get("PAPER_AUTO_DISPATCH_DIR", "/state/dispatch")),
    )
    parser.add_argument(
        "--jobs-dir",
        type=Path,
        default=Path(os.environ.get("PAPER_AUTO_JOBS_DIR", "/state/jobs")),
    )
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)

    shim = SubprocessDispatchShim(args.spool, args.jobs_dir)
    stop = False

    def _handle_stop(_signum: int, _frame: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    try:
        if args.once:
            shim.scan_once()
            return 0
        while not stop:
            shim.scan_once()
            time.sleep(args.interval)
    finally:
        shim.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
