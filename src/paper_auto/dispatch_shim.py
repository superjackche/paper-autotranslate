"""Host-side stdlib dispatch shim.

The API creates requests in a spool; this process has no database access. Every
filesystem boundary is checked before systemctl is invoked, and running units
are queried again before an action so API/process restarts never duplicate a
start.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

JOB_ID = re.compile(r"^[0-9a-f]{64}$")
TARGETS = frozenset({"paper-job", "paper-compat"})
COMMANDS = frozenset({"start", "stop", "restart", "status"})
ACTIVE = frozenset({"active", "activating", "reloading"})
INACTIVE = frozenset({"inactive", "failed", "unknown"})


class DispatchError(ValueError):
    pass


@dataclass(frozen=True)
class DispatchRequest:
    job_id: str
    target: str
    command: str
    attempt: int | None = None

    @property
    def unit(self) -> str:
        return f"{self.target}@{self.job_id}.service"

    def as_dict(self) -> dict[str, str | int]:
        values = {"job_id": self.job_id, "target": self.target, "command": self.command}
        return values if self.attempt is None else {**values, "attempt": self.attempt}


def validate_dispatch(value: object) -> DispatchRequest:
    required = {"job_id", "target", "command"}
    if not isinstance(value, dict) or set(value) not in (required, required | {"attempt"}):
        raise DispatchError("invalid_dispatch_fields")
    job_id, target, command = value["job_id"], value["target"], value["command"]
    if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
        raise DispatchError("invalid_dispatch_job_id")
    if not isinstance(target, str) or target not in TARGETS:
        raise DispatchError("invalid_dispatch_target")
    if not isinstance(command, str) or command not in COMMANDS:
        raise DispatchError("invalid_dispatch_command")
    attempt = value.get("attempt")
    if "attempt" in value and (type(attempt) is not int or attempt < 1):
        raise DispatchError("invalid_dispatch_attempt")
    return DispatchRequest(job_id, target, command, attempt)


def _is_regular(path: Path) -> bool:
    try:
        return not path.is_symlink() and path.stat().st_mode & 0o170000 == 0o100000
    except OSError:
        return False


def parse_spool(path: Path) -> DispatchRequest:
    path = Path(path)
    try:
        path.lstat()
    except OSError as error:
        raise DispatchError("dispatch_file_missing") from error
    if path.is_symlink() or path.parent.is_symlink() or not _is_regular(path):
        raise DispatchError("dispatch_file_not_regular")
    if not JOB_ID.fullmatch(path.stem) or path.suffix != ".json":
        raise DispatchError("invalid_dispatch_filename")
    try:
        with path.open("r", encoding="utf-8") as stream:
            value = json.load(stream)
    except (ValueError, UnicodeDecodeError) as error:
        raise DispatchError("invalid_dispatch_json") from error
    request = validate_dispatch(value)
    if request.job_id != path.stem:
        raise DispatchError("dispatch_filename_mismatch")
    return request


def reconcile_request(request: DispatchRequest, unit_state: str) -> str:
    """Return the safe action, or 'dispatched' when no action is needed."""
    if unit_state not in ACTIVE | INACTIVE | {"deactivating"}:
        raise DispatchError("invalid_unit_state")
    if request.command == "status":
        return "status"
    if request.command == "start":
        return "dispatched" if unit_state in ACTIVE else "start"
    if request.command == "restart":
        return "dispatched" if unit_state in ACTIVE else "restart"
    return "dispatched" if unit_state in INACTIVE else "stop"


class DispatchShim:
    def __init__(self, spool: Path, *, runner: Callable[..., object] | None = None,
                 clock: Callable[[], float] | None = None):
        self.spool = Path(spool)
        self.runner = runner or subprocess.run
        self.clock = clock or __import__("time").monotonic

    def _unit_state(self, request: DispatchRequest) -> str:
        result = self.runner(["systemctl", "--user", "show", "--property=ActiveState",
                              "--value", request.unit], capture_output=True, text=True, timeout=20,
                             check=False)
        if result.returncode:
            return "unknown"
        state = result.stdout.strip()
        return state if state in ACTIVE | INACTIVE | {"deactivating"} else "unknown"

    def _action(self, request: DispatchRequest, action: str) -> None:
        if action == "status":
            return
        result = self.runner(["systemctl", "--user", action, request.unit],
                             capture_output=True, text=True, timeout=30, check=False)
        if result.returncode:
            raise DispatchError(f"systemctl_{action}_failed")

    def _mark_dispatched(self, path: Path, request: DispatchRequest) -> None:
        destination = self.spool / "dispatched" / path.name
        destination.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=destination.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump({**request.as_dict(), "dispatched_at": self.clock()}, stream,
                          sort_keys=True, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination.with_suffix(".receipt"))
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        self._consume(path, destination)

    @staticmethod
    def _consume(path: Path, destination: Path) -> None:
        os.replace(path, destination)
        for parent in (path.parent, destination.parent):
            directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)

    def process_one(self, path: Path) -> DispatchRequest:
        """Validate and process one spool entry, leaving failures untouched."""
        path = Path(path)
        request = parse_spool(path)
        destination = self.spool / "dispatched" / path.name
        receipt_path = destination.with_suffix(".receipt")
        if _is_regular(receipt_path):
            try:
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                receipt = None
            if (isinstance(receipt, dict)
                    and all(receipt.get(key) == value for key, value in request.as_dict().items())
                    and receipt.get("attempt") == request.attempt):
                self._consume(path, destination)
                return request
        state = self._unit_state(request)
        action = reconcile_request(request, state)
        self._action(request, action)
        self._mark_dispatched(path, request)
        return request

    def _known_units(self) -> list[DispatchRequest]:
        known: dict[tuple[str, str], DispatchRequest] = {}
        for directory in (self.spool, self.spool / "dispatched"):
            if not directory.is_dir():
                continue
            for path in directory.glob("*.json"):
                try:
                    request = parse_spool(path)
                except DispatchError:
                    continue
                known[(request.job_id, request.target)] = request
        return [known[key] for key in sorted(known)]

    def _write_unit_status(self) -> None:
        units = {}
        for request in self._known_units():
            units[request.job_id] = {"target": request.target,
                                     "state": self._unit_state(request)}
        path = self.spool / "unit-status.json"
        descriptor, temporary = tempfile.mkstemp(prefix=".unit-status-", dir=self.spool)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump({"schema_version": "1.0", "units": units}, stream,
                          sort_keys=True, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
                os.fchmod(stream.fileno(), 0o644)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def scan_once(self) -> list[tuple[str, DispatchRequest]]:
        self.spool.mkdir(parents=True, exist_ok=True)
        if self.spool.is_symlink() or not self.spool.is_dir():
            raise DispatchError("invalid_dispatch_spool")
        processed = []
        # scandir does not follow entries or traverse anything outside the spool.
        with os.scandir(self.spool) as entries:
            names = sorted(entry.name for entry in entries
                           if not entry.name.startswith(".") and entry.name != "dispatched")
        for name in names:
            path = self.spool / name
            if name == "unit-status.json":
                continue
            try:
                request = self.process_one(path)
            except (DispatchError, OSError) as error:
                processed.append((f"{name}:{error}", None))
            else:
                processed.append(("dispatched", request))
        self._write_unit_status()
        return processed

    def run_forever(self, *, interval: float = 5, cycles: int | None = None) -> None:
        if interval <= 0:
            raise ValueError("interval must be positive")
        completed = 0
        while cycles is None or completed < cycles:
            self.scan_once()
            completed += 1
            if cycles is None or completed < cycles:
                __import__("time").sleep(interval)


def reconstruct_spool(records: Iterable[dict], spool: Path, *,
                      observed_units: dict[str, str] | None = None) -> list[dict]:
    """Rebuild API outbox records without requiring or importing a database.

    Only pending/dispatching/restart_requested records are reconstructed. If the
    unit is already active, its deterministic request is emitted with start
    semantics and the shim will observe the active state instead of starting it.
    """
    spool = Path(spool)
    spool.mkdir(parents=True, exist_ok=True)
    observed_units = observed_units or {}
    rebuilt = []
    for record in records:
        if record.get("state") not in {"pending", "dispatching", "restart_requested"}:
            continue
        request = validate_dispatch({"job_id": record.get("job_id"),
                                     "target": record.get("target", "paper-job"),
                                     "command": record.get("command", "start")})
        state = observed_units.get(request.unit, "unknown")
        reconcile_request(request, state)
        destination = spool / f"{request.job_id}.json"
        temporary = destination.with_name(destination.name + ".part")
        with temporary.open("w", encoding="utf-8") as stream:
            # Recovery metadata stays in the caller's outbox; the shim accepts
            # exactly the same three-field wire format as live requests.
            json.dump(request.as_dict(), stream, sort_keys=True, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
        rebuilt.append(request.as_dict())
    return rebuilt


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Paper AutoTranslate V5 host dispatch shim")
    parser.add_argument("spool", nargs="?", type=Path,
                        default=Path.home() / ".local/state/paper-auto-v5/dispatch")
    parser.add_argument("--once", action="store_true")
    options = parser.parse_args()
    shim = DispatchShim(options.spool)
    if options.once:
        for message, request in shim.scan_once():
            print(message, request.unit if request else "")
    else:
        shim.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
