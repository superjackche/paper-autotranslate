from __future__ import annotations

import json
from pathlib import Path

import pytest

from paper_auto.dispatch_shim import (
    DispatchError,
    DispatchRequest,
    DispatchShim,
    parse_spool,
    reconcile_request,
    reconstruct_spool,
    validate_dispatch,
)

JOB = "a" * 64


class Systemctl:
    def __init__(self, states=None):
        self.states = dict(states or {})
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if "show" in argv:
            state = self.states.get(argv[-1], "inactive")
            return type("Result", (), {"returncode": 0, "stdout": state + "\n"})()
        return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()


def request(command="start", target="paper-job"):
    return DispatchRequest(JOB, target, command)


def write_request(path: Path, value=None):
    path.write_text(json.dumps(value or request().as_dict()))


def test_wire_validation_rejects_unknown_fields_and_values(tmp_path):
    assert validate_dispatch(request().as_dict()) == request()
    for value in (
        {**request().as_dict(), "extra": True},
        {**request().as_dict(), "job_id": "../" + JOB},
        {**request().as_dict(), "target": "paper-api"},
        {**request().as_dict(), "command": "shell"},
    ):
        with pytest.raises(DispatchError):
            validate_dispatch(value)
    assert reconcile_request(request(), "active") == "dispatched"
    assert reconcile_request(request(), "activating") == "dispatched"
    assert reconcile_request(request(), "inactive") == "start"
    assert reconcile_request(request("restart"), "active") == "dispatched"
    assert reconcile_request(request("stop"), "inactive") == "dispatched"
    assert reconcile_request(request("status"), "failed") == "status"


def test_filename_content_identity_and_regular_file_validation(tmp_path):
    path = tmp_path / f"{JOB}.json"
    write_request(path)
    assert parse_spool(path) == request()
    path.write_text(json.dumps({"job_id": "b" * 64, "target": "paper-job", "command": "start"}))
    with pytest.raises(DispatchError, match="mismatch"):
        parse_spool(path)
    for name in (f"../{JOB}.json", f"{JOB}.json.part", "dispatched"):
        with pytest.raises(DispatchError):
            parse_spool(tmp_path / name)
    path.write_text("not-json")
    with pytest.raises(DispatchError, match="json"):
        parse_spool(path)


def test_symlink_and_parent_symlink_are_rejected(tmp_path):
    outside = tmp_path / "outside.json"
    write_request(outside)
    spool = tmp_path / "spool"
    spool.mkdir()
    link = spool / f"{JOB}.json"
    link.symlink_to(outside)
    with pytest.raises(DispatchError, match="regular"):
        parse_spool(link)
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real_dir, target_is_directory=True)
    write_request(real_dir / f"{JOB}.json")
    with pytest.raises(DispatchError, match="regular"):
        parse_spool(alias / f"{JOB}.json")


def test_active_start_is_not_repeated_and_success_moves_to_dispatched(tmp_path):
    spool = tmp_path / "spool"
    spool.mkdir()
    path = spool / f"{JOB}.json"
    write_request(path)
    unit = f"paper-job@{JOB}.service"
    systemctl = Systemctl({unit: "active"})
    shim = DispatchShim(spool, runner=systemctl, clock=lambda: 123)
    assert shim.scan_once() == [("dispatched", request())]
    assert [call[0][2] for call in systemctl.calls if call[0][2] in {"show", "start"}] == ["show", "show"]
    assert not path.exists()
    assert (spool / "dispatched" / path.name).read_text() == json.dumps(request().as_dict())
    assert json.loads((spool / "dispatched" / f"{JOB}.receipt").read_text())["dispatched_at"] == 123
    # A repeated scan sees no pending work and cannot start a second instance.
    assert shim.scan_once() == []
    assert [call[0][2] for call in systemctl.calls if call[0][2] in {"show", "start"}] == ["show", "show", "show"]


def test_inactive_start_and_failure_preservation(tmp_path):
    spool = tmp_path / "spool"
    spool.mkdir()
    path = spool / f"{JOB}.json"
    write_request(path)
    systemctl = Systemctl()
    DispatchShim(spool, runner=systemctl).scan_once()
    assert [call[0][2] for call in systemctl.calls if call[0][2] in {"show", "start"}] == ["show", "start", "show"]

    failed_path = spool / f"{'b' * 64}.json"
    failed_path.write_text(json.dumps(DispatchRequest('b' * 64, "paper-compat", "restart").as_dict()))
    failing = Systemctl()

    def fail_action(argv, **kwargs):
        if "show" not in argv:
            failing.calls.append((argv, kwargs))
            return type("Result", (), {"returncode": 1, "stdout": "", "stderr": "denied"})()
        return type("Result", (), {"returncode": 0, "stdout": "inactive\n"})()

    failing = type("Failing", (), {"__call__": staticmethod(fail_action),
                                   "calls": failing.calls})()
    result = DispatchShim(spool, runner=failing).scan_once()
    assert result[0][0].endswith("systemctl_restart_failed")
    assert failed_path.exists()
    assert not (spool / "dispatched" / failed_path.name).exists()


def test_extra_files_are_preserved_and_not_dispatched(tmp_path):
    spool = tmp_path / "spool"
    spool.mkdir()
    extra = spool / "notes.txt"
    extra.write_text("keep")
    systemctl = Systemctl()
    result = DispatchShim(spool, runner=systemctl).scan_once()
    assert result[0][0].startswith("notes.txt:")
    assert extra.read_text() == "keep"
    assert systemctl.calls == []


def test_reconstruction_is_database_free_and_strict_wire_format(tmp_path):
    spool = tmp_path / "spool"
    rebuilt = reconstruct_spool([
        {"job_id": JOB, "target": "paper-job", "command": "start", "state": "restart_requested"},
        {"job_id": "b" * 64, "target": "paper-compat", "command": "stop", "state": "dispatched"},
    ], spool)
    assert rebuilt == [request().as_dict()]
    assert parse_spool(spool / f"{JOB}.json") == request()
    with pytest.raises(DispatchError):
        validate_dispatch({"job_id": JOB, "target": "paper-job", "command": "start", "recovered": True})
    assert not (spool / f"{'b' * 64}.json").exists()
