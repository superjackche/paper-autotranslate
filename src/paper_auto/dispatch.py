"""Pure dispatch validation and spool/unit-state reconciliation."""

import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

JOB_ID = re.compile(r"^[0-9a-f]{64}$")
TARGETS = {"paper-job", "paper-compat"}
COMMANDS = {"start", "stop", "restart", "status"}
UNIT_TARGETS = {"paper-job": "paper-job", "paper-compat": "paper-compat"}


@dataclass(frozen=True)
class DispatchRequest:
    job_id: str
    target: str
    command: str
    attempt: int | None = None

    @property
    def unit(self) -> str:
        return f"{UNIT_TARGETS[self.target]}@{self.job_id}.service"

    def as_dict(self) -> dict[str, str]:
        return {"job_id": self.job_id, "target": self.target, "command": self.command}


def validate_dispatch(value: Any) -> dict[str, str | int]:
    required = {"job_id", "target", "command"}
    if not isinstance(value, dict) or set(value) not in (required, required | {"attempt"}):
        raise ValueError("Invalid dispatch request fields")
    job_id, target, command = value["job_id"], value["target"], value["command"]
    if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
        raise ValueError("Invalid dispatch job ID")
    if target not in TARGETS or command not in COMMANDS:
        raise ValueError("Invalid dispatch target or command")
    if "attempt" in value and (type(value["attempt"]) is not int or value["attempt"] < 1):
        raise ValueError("Invalid attempt")
    return dict(value)


def parse_spool(path: Path) -> DispatchRequest:
    value = validate_dispatch(json.loads(Path(path).read_text(encoding="utf-8")))
    return DispatchRequest(**value)


def write_spool(root: Path, value: dict[str, str | int]) -> Path:
    request = validate_dispatch(value)
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".dispatch-", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(request, stream, sort_keys=True, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        destination = root / f"{request['job_id']}.json"
        os.replace(temporary, destination)
        return destination
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def reconcile_request(request: DispatchRequest, unit_state: str) -> str:
    """Return 'dispatched' or the command still needed; never duplicate a running start."""
    if unit_state not in {"active", "activating", "inactive", "failed", "deactivating", "unknown"}:
        raise ValueError("Invalid unit state")
    if request.command in {"start", "restart"}:
        if unit_state in {"active", "activating"}:
            return "dispatched"
        if request.command == "start":
            return "start"
        return "restart"
    if request.command == "stop":
        return "dispatched" if unit_state in {"inactive", "failed", "unknown"} else "stop"
    return "dispatched"
