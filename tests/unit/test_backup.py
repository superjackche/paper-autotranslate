from __future__ import annotations

from pathlib import Path

import pytest

from paper_auto.backup import (
    BackupError,
    _artifact_candidates,
    _OpenSSHSFTP,
    create_bundle,
    offsite_copy,
    prune_remote,
)
from paper_auto.source_offer import SourceOfferError, build_source_offer, verify_source_offer


class Runner:
    def __init__(self, fail=False):
        self.fail = fail
        self.commands = []

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        if self.fail:
            return type("Result", (), {"returncode": 1})()
        if command[0] == "pg_dumpall":
            kwargs["stdout"].write(b"CREATE ROLE postgres;")
        else:
            Path(command[command.index("-f") + 1]).write_bytes(b"PGDUMP")
        return type("Result", (), {"returncode": 0})()


def test_backup_interruption_and_immutable_retry(tmp_path):
    root = tmp_path / "backups"
    with pytest.raises(BackupError):
        create_bundle(root, "20261205T010203Z", command_runner=Runner(fail=True))
    assert list(root.iterdir()) == []
    manifest = create_bundle(root, "20261205T010203Z", command_runner=Runner())
    bundle = root / manifest["tag"]
    assert manifest["quiesced"] is False
    assert (bundle / "database.dump").read_bytes() == b"PGDUMP"
    assert (bundle / "globals.sql").read_bytes() == b"CREATE ROLE postgres;"
    assert not list(root.rglob("*.part"))
    with pytest.raises(BackupError, match="already exists"):
        create_bundle(root, "20261205T010203Z", command_runner=Runner())
    with pytest.raises(BackupError):
        create_bundle(root, "../escape", command_runner=Runner())


def test_legacy_terminal_history_is_included_without_v5_receipt(session_factory, tmp_path):
    from paper_auto.models import Job

    roots = {}
    for job_id, state in (("a" * 64, "translated"), ("b" * 64, "failed"),
                          ("c" * 64, "running"), ("d" * 64, "ready")):
        root = tmp_path / "legacy" / job_id
        root.mkdir(parents=True)
        (root / "source.pdf").write_bytes(b"source-" + job_id.encode())
        (root / "manifest.json").write_text('{"legacy":true}')
        roots[job_id] = root
    with session_factory() as session:
        for job_id, state in (("a" * 64, "translated"), ("b" * 64, "failed"),
                              ("c" * 64, "running"), ("d" * 64, "ready")):
            session.add(Job(id=job_id, state=state, engine="legacy",
                            run_dir=str(roots[job_id]), attempts=1,
                            manifest={"artifact_root": "jobs", "v4_job_id": job_id}))
        session.commit()

    candidates, excluded = _artifact_candidates(session_factory)
    assert {path for path in candidates if path.name == "source.pdf"} == {
        roots["a" * 64] / "source.pdf", roots["b" * 64] / "source.pdf"}
    assert {path for path in excluded if path.name == "source.pdf"} == {
        roots["c" * 64] / "source.pdf", roots["d" * 64] / "source.pdf"}


def test_legacy_artifacts_use_stable_paths_and_empty_exclusions(session_factory, tmp_path):
    from paper_auto.models import Job

    legacy = tmp_path / "v4-queue/jobs" / ("a" * 64)
    legacy.mkdir(parents=True)
    (legacy / "source.pdf").write_bytes(b"legacy-source")
    (legacy / "result-1.json").write_text('{"success":true}')
    with session_factory() as session:
        session.add(Job(id="a" * 64, state="translated", engine="legacy",
                        run_dir=str(legacy), attempts=1,
                        manifest={"artifact_root": "jobs", "v4_job_id": "a" * 64}))
        session.commit()

    manifest = create_bundle(tmp_path / "backups", "20261205T010203Z",
                             session_factory=session_factory, state_dir=tmp_path / "v5-state",
                             command_runner=Runner(), require_quiesced=True)
    assert manifest["quiesced"] is True
    assert manifest["excluded_in_progress"] == []
    bundle = tmp_path / "backups/20261205T010203Z"
    expected = {"state/jobs/" + "a" * 64 + "/source.pdf",
                "state/jobs/" + "a" * 64 + "/result-1.json"}
    actual = {row["path"] for row in manifest["files"] if row["path"].startswith("artifacts/")}
    assert actual == {"artifacts/" + path for path in expected}
    for relative in expected:
        assert (bundle / "artifacts" / relative).read_bytes() == (legacy / Path(relative).name).read_bytes()


def test_legacy_running_artifacts_are_excluded_at_stable_paths(session_factory, tmp_path):
    from paper_auto.models import Job

    legacy = tmp_path / "v4-queue/jobs" / ("c" * 64)
    legacy.mkdir(parents=True)
    (legacy / "source.pdf").write_bytes(b"running-source")
    with session_factory() as session:
        session.add(Job(id="c" * 64, state="running", engine="legacy",
                        run_dir=str(legacy), attempts=1,
                        manifest={"artifact_root": "jobs", "v4_job_id": "c" * 64}))
        session.commit()

    manifest = create_bundle(tmp_path / "backups", "20261205T010203Z",
                             session_factory=session_factory, state_dir=tmp_path / "v5-state",
                             command_runner=Runner())
    assert manifest["excluded_in_progress"] == ["state/jobs/" + "c" * 64 + "/source.pdf"]
    assert not any(row["path"].startswith("artifacts/state/jobs/") for row in manifest["files"])


def test_nonlegacy_paths_remain_unchanged_beside_legacy(session_factory, tmp_path):
    from paper_auto.models import Job

    current = tmp_path / "job"
    current.mkdir()
    (current / "source.pdf").write_bytes(b"current-source")
    legacy = tmp_path / "v4-queue/jobs" / ("b" * 64)
    legacy.mkdir(parents=True)
    (legacy / "source.pdf").write_bytes(b"legacy-source")
    with session_factory() as session:
        session.add(Job(id="a" * 64, state="ready", engine="paperlocale",
                        run_dir=str(current), attempts=0))
        session.add(Job(id="b" * 64, state="translated", engine="legacy",
                        run_dir=str(legacy), attempts=1,
                        manifest={"artifact_root": "jobs", "v4_job_id": "b" * 64}))
        session.commit()

    manifest = create_bundle(tmp_path / "backups", "20261205T010203Z",
                             session_factory=session_factory, state_dir=tmp_path,
                             command_runner=Runner())
    assert manifest["excluded_in_progress"] == ["job/source.pdf"]
    assert not any(row["path"] == "artifacts/job/source.pdf" for row in manifest["files"])
    assert (tmp_path / "backups/20261205T010203Z/artifacts/state/jobs" / ("b" * 64) / "source.pdf").is_file()


def test_prune_refuses_failed_restore_and_unsafe_paths(tmp_path):
    manifests = [{"path": "paper-auto-v5-backup/ancient", "status": "complete",
                  "created_at": "2020-01-01T00:00:00+00:00"},
                 {"path": "paper-auto-v5-backup/old", "status": "complete",
                  "created_at": "2024-01-01T00:00:00+00:00"},
                 {"path": "paper-auto-v5-backup/new", "status": "complete",
                  "created_at": "2026-12-01T00:00:00+00:00"}]
    manifests.extend({"path": f"paper-auto-v5-backup/history-{number}", "status": "complete",
                      "created_at": f"20{10 + number:02d}-01-01T00:00:00+00:00"}
                     for number in range(24))
    with pytest.raises(BackupError, match="Restore sample"):
        prune_remote(manifests, delete=lambda path: pytest.fail("delete called"),
                     restore_sample=lambda: False)
    deleted = []
    prune_remote(manifests, delete=lambda path: deleted.append(path) or True,
                 restore_sample=lambda: True)
    assert "paper-auto-v5-backup/new" not in deleted
    assert "paper-auto-v5-backup/history-10" in deleted


def source_tree(root: Path):
    (root / "src/paper_auto").mkdir(parents=True)
    (root / "src/paper_auto/api.py").write_text("TOKEN = 'short'\n")
    (root / "vendor/paperlocale/0.8.20").mkdir(parents=True)
    (root / "vendor/paperlocale/0.8.20/LICENSE.txt").write_text("AGPL")
    (root / "vendor/paperlocale/0.8.20/LICENSE").write_text("AGPL")
    (root / "deploy/quadlet").mkdir(parents=True)
    (root / "deploy/quadlet/paper-api.container").write_text("[Container]\n")
    (root / "assets/fonts").mkdir(parents=True)
    (root / "assets/fonts/LICENSE.txt").write_text("SIL OFL")
    for name in ("BUILD.md", "SOURCE_OFFER.md", "pyproject.toml", "uv.lock"):
        (root / name).write_text("document\n")
    (root / ".git").mkdir()
    (root / ".git/config").write_text("private")
    (root / "secrets").mkdir()
    (root / "secrets/token.key").write_text("secret")
    (root / "papers").mkdir()
    (root / "papers/paper.pdf").write_bytes(b"%PDF")
    (root / "queue").mkdir()
    (root / "queue/queue.sqlite3").write_bytes(b"db")
    (root / "caches").mkdir()
    (root / "caches/data.onnx").write_bytes(b"model")
    (root / "build").mkdir()
    (root / "build/private.pdf").write_bytes(b"%PDF private")
    (root / "build/generated.json").write_text("{}")


def test_sftp_mkdir_accepts_existing_empty_directory():
    class SFTP(_OpenSSHSFTP):
        def __init__(self):
            self.command = ["sftp"]
            self.calls = []
            self.runner = lambda *args, **kwargs: type("Result", (), {"returncode": 1})()

        def _run(self, *commands):
            self.calls.extend(commands)
            return ""

    client = SFTP()
    client.mkdirs("/existing/empty")
    assert client.calls == ['ls "/existing"', 'ls "/existing/empty"']


def test_offsite_copy_uploads_then_verifies_bundle(tmp_path, monkeypatch):
    from paper_auto import backup

    bundle = tmp_path / "20261205T010203Z"
    bundle.mkdir()
    (bundle / "database.dump").write_bytes(b"PGDUMP")
    (bundle / "globals.sql").write_bytes(b"ROLE")
    (bundle / "manifest.json").write_text("{}")
    (bundle / "receipt.json").write_text("{}")
    uploaded = []
    downloaded = []

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def put(self, local, remote):
            uploaded.append(remote)

        def stat(self, remote):
            return {"database.dump": 6, "globals.sql": 4, "manifest.json": 2, "receipt.json": 2}[remote.rsplit("/", 1)[1]]

    monkeypatch.setattr(backup, "_OpenSSHSFTP", Client)
    monkeypatch.setattr(backup, "sftp_put_file", lambda client, local, remote: uploaded.append(remote))
    monkeypatch.setattr(backup, "sftp_download_verified", lambda client, remote, source, root: downloaded.append(remote))
    result = offsite_copy(bundle, "sftp://jack@example.test/backups/paper-auto-v5-backup",
                          ssh_executable="ssh", key_file=tmp_path / "key", known_hosts=tmp_path / "hosts")
    assert result["status"] == "verified"
    assert len(uploaded) == 4
    assert downloaded == ["/backups/paper-auto-v5-backup/20261205T010203Z"]


def test_source_offer_selection_and_manifest(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    source_tree(root)
    monkeypatch.setattr("paper_auto.source_offer._git", lambda *args: "a" * 40)
    archive = tmp_path / "source.tar.gz"
    manifest = build_source_offer(archive, root=root)
    assert manifest["commit"] == "a" * 40
    assert manifest["image_digests"] == {}
    assert manifest["contact"].startswith("https://")
    paths = {row["path"] for row in manifest["files"]}
    assert {"BUILD.md", "SOURCE_OFFER.md", "src/paper_auto/api.py",
            "vendor/paperlocale/0.8.20/LICENSE.txt", "vendor/paperlocale/0.8.20/LICENSE",
            "deploy/quadlet/paper-api.container",
            "assets/fonts/LICENSE.txt"} <= paths
    assert not any(path.startswith((".git", "secrets", "papers", "queue", "caches", "build")) for path in paths)
    assert verify_source_offer(archive, manifest) is True
    archive.write_bytes(archive.read_bytes() + b"tamper")
    with pytest.raises(SourceOfferError, match="SHA mismatch"):
        verify_source_offer(archive, manifest)


def test_source_offer_rejects_credential_material(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    source_tree(root)
    monkeypatch.setattr("paper_auto.source_offer._git", lambda *args: "a" * 40)
    (root / "src/paper_auto/api.py").write_text('API_KEY = "this-is-a-long-secret"\n')
    with pytest.raises(SourceOfferError, match="credential"):
        build_source_offer(tmp_path / "source.tar.gz", root=root)
