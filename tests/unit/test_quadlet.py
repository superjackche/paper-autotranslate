from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load_tool(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


renderer = load_tool("render_quadlet")


def image_manifest(root: Path, *, mutable=False, secret=False) -> Path:
    images = {}
    digests = {
        "app": "c" * 64,
        "index": "a" * 64,
        "ocr": "d" * 64,
    }
    for key, digest_hex in digests.items():
        images[key] = {
            "image_id": "latest" if mutable else f"sha256:{digest_hex}",
            "image_digest": "latest" if mutable else f"localhost/paper-auto-v5-{key}@sha256:{digest_hex}",
            "image": "registry.invalid/paper:latest",
        }
    value = {
        "images": images,
        "base_images": {"postgres": "docker.io/library/postgres@sha256:" + "b" * 64},
    }
    if secret:
        images["app"]["password"] = "not-for-rendering"
    manifest_path = root / ("secrets.json" if secret else "images.json")
    manifest_path.write_text(json.dumps(value))
    return manifest_path


def test_renderer_uses_only_immutable_recorded_ids(tmp_path):
    state = tmp_path / "state"
    output = state / "quadlet"
    output.mkdir(parents=True)
    manifest = image_manifest(tmp_path)
    first = renderer.install_units(ROOT / "deploy/quadlet", manifest, output, state_dir=state)
    second = renderer.install_units(ROOT / "deploy/quadlet", manifest, output, state_dir=state)
    assert first == second
    for name in first["units"]:
        text = (output / name).read_text()
        assert (output / name).stat().st_mode & 0o777 == 0o600
        assert "latest" not in text
        assert "registry.invalid" not in text
        assert "Password=" not in text
        if "PAPER_AUTO_DATABASE_URL=" in text:
            database_line = next(
                line
                for line in text.splitlines()
                if line.startswith("Environment=PAPER_AUTO_DATABASE_URL=")
            )
            assert database_line.endswith(
                "postgresql+psycopg://paper-api@/paper_auto?host=/backup/socket"
            )
    job = (output / "paper-job@.container").read_text()
    compat = (output / "paper-compat@.container").read_text()
    assert (
        f"Image=docker.io/library/postgres@sha256:{'b' * 64}"
        in (output / "paper-v5-postgres.container").read_text()
    )
    assert job.count(f"Image=localhost/paper-auto-v5-app@sha256:{'c' * 64}") == 1
    assert compat.count(f"Image=localhost/paper-auto-v5-app@sha256:{'c' * 64}") == 1
    assert r"assert m[\"engine\"] in (\"auto\", \"paperlocale\")" in job
    assert r"assert m[\"engine\"] == \"babeldoc\"" in compat
    assert f"Volume={state}/jobs/%i:/work:rw" in job
    assert "/receipts:" not in job
    assert "Pull=never" in job
    assert "podman.sock" not in job
    assert "PublishPort=127.0.0.1:8892:8892" in (output / "paper-v5-api.container").read_text()
    postgres = (output / "paper-v5-postgres.container").read_text()
    assert "unix_socket_directories=/backup/socket" in postgres
    assert "listen_addresses=*" in postgres
    assert "UserNS=keep-id:uid=999,gid=999" in postgres
    assert "Exec=/bin/sh -ec 'install -d -m 0777 /backup/socket;" in postgres
    for name in (
        "paper-v5-api.container",
        "paper-v5-backup.container",
        "paper-v5-index.container",
        "paper-v5-ocr.container",
        "paper-v5-postgres.container",
    ):
        unit = (output / name).read_text()
        unit_section = unit.split("[Unit]\n", 1)[1].split("\n[", 1)[0]
        service_section = unit.split("[Service]\n", 1)[1]
        assert "After=network-online.target" in unit_section
        assert "Wants=network-online.target" in unit_section
        assert "After=" not in service_section
        assert "Wants=" not in service_section
    assert "OnCalendar=*-*-* 03:00:00 UTC" in (output / "paper-v5-backup.timer").read_text()
    backup = (output / "paper-v5-backup.container").read_text()
    assert f"Volume={state}:/state:ro" in backup
    assert "Exec=python /app/tools/backup_v5.py --backup-root /backup --state-dir /state" in backup
    assert "Type=oneshot" in backup
    assert "Restart=no" in backup
    assert "runtime/bin/ssh" not in backup
    required = {
        "paper-v5-network.network",
        "paper-v5-egress.network",
        "paper-v5-postgres.container",
        "paper-v5-api.container",
        "paper-v5-index.container",
        "paper-v5-ocr.container",
        "paper-v5-dispatch.service",
        "paper-job@.container",
        "paper-compat@.container",
        "paper-v5-backup.container",
        "paper-v5-backup.timer",
    }
    assert required == set(first["units"])
    api = (output / "paper-v5-api.container").read_text()
    assert "Environment=PAPER_AUTO_COORDINATOR_ENABLED=true" in api
    assert "paper-auto-v5-source.tar.gz" not in api
    assert f"Volume={state}/paper-auto-v5:/state:rw" not in api
    assert f"Volume={state}/backup:/backup:rw" in api
    assert f"Volume={state}/backup:/backup:rw" in backup
    assert f"Volume={state}/secrets:/secrets:ro" not in backup
    assert f"Volume={state}/secrets/postgres.password:/secrets/postgres.password:ro" in backup
    ocr = (output / "paper-v5-ocr.container").read_text()
    assert "/etc/ocr-gateway/paddle.token:ro" in ocr
    assert "/etc/ocr-gateway/openviking.token:ro" in ocr
    assert "/etc/ocr-gateway/zotero.token:ro" in ocr
    assert "PublishPort=127.0.0.1:8891:8891" in (output / "paper-v5-index.container").read_text()
    assert "PublishPort=127.0.0.1:18197:18197" in ocr
    for text in (job, compat):
        assert "/secrets/ocr.token:ro" in text
        assert "/secrets/stepfun.key:ro" in text
        assert "Environment=PAPER_AUTO_STEPFUN_BASE_URL=https://api.stepfun.com/step_plan/v1" in text
        assert "Network=paper-v5-egress.network" in text
    dispatch = (output / "paper-v5-dispatch.service").read_text()
    assert f"ExecStart={state}/runtime/bin/python -m paper_auto.dispatch_shim {state}/dispatch" in dispatch


def test_renderer_preserves_live_ocr_state_and_allows_isolated_override(tmp_path, monkeypatch):
    state = tmp_path / "paper-auto-v5"
    output = state / "quadlet"
    output.mkdir(parents=True)
    live_ocr = tmp_path / "ocr-gateway"
    live_ocr.mkdir()
    manifest = image_manifest(tmp_path)
    monkeypatch.setattr(renderer, "DEFAULT_STATE", state)
    monkeypatch.setattr(renderer, "DEFAULT_OCR_STATE", live_ocr)
    units = renderer.generate_units(ROOT / "deploy/quadlet", manifest, output, state_dir=state)
    assert f"Volume={live_ocr}:/state:rw" in units["paper-v5-ocr.container"]
    isolated = tmp_path / "scratch-ocr"
    units = renderer.generate_units(
        ROOT / "deploy/quadlet", manifest, output, state_dir=state, ocr_state_dir=isolated
    )
    assert f"Volume={isolated}:/state:rw" in units["paper-v5-ocr.container"]
    assert str(live_ocr) not in units["paper-v5-ocr.container"]


def test_runtime_state_root_is_not_repeated_in_mounts(tmp_path):
    state = tmp_path / "paper-auto-v5"
    output = state / "quadlet"
    images = image_manifest(tmp_path)
    units = renderer.generate_units(ROOT / "deploy" / "quadlet", images, output, state_dir=state)
    for name, text in units.items():
        assert f"{state}/paper-auto-v5" not in text, name
        if name == "paper-v5-api.container":
            assert f"Volume={state}/jobs:/state/jobs:rw" in text
        if name == "paper-v5-backup.container":
            assert f"Volume={state}:/state:ro" in text


def test_build_v5_images_checks_inputs_and_verifies_digests(tmp_path, monkeypatch):
    build = load_tool("build_v5_images")
    check = build.check_build_inputs()
    assert check["status"] == "checked"
    assert [row["image"] for row in check["images"]] == ["app", "index", "ocr"]

    cf = tmp_path / "deploy/images/app.Containerfile"
    cf.parent.mkdir(parents=True)
    cf.write_text("FROM scratch\n")
    manifest = tmp_path / "images.json"
    manifest.write_text(
        json.dumps(
            {
                "images": {
                    "app": {
                        "image": "localhost/paper-auto-v5-app:latest",
                        "image_id": "sha256:" + "a" * 64,
                        "image_digest": "localhost/paper-auto-v5-app@sha256:" + "b" * 64,
                        "containerfile_sha256": build.sha256(cf),
                    }
                }
            }
        )
    )
    monkeypatch.setattr(build, "ROOT", tmp_path)
    monkeypatch.setattr(build, "image_id", lambda _ref: "sha256:" + "a" * 64)
    assert build.verify_images(manifest)["status"] == "passed"

    monkeypatch.setattr(build, "image_id", lambda _ref: "sha256:" + "0" * 64)
    with pytest.raises(ValueError, match="Image ID mismatch"):
        build.verify_images(manifest)


def test_image_build_enables_intermediate_layer_cache(tmp_path, monkeypatch):
    build = load_tool("build_v5_images")
    (tmp_path / "deploy/images").mkdir(parents=True)
    (tmp_path / "deploy/images/app.Containerfile").write_text("FROM scratch\n")
    (tmp_path / "deploy/quadlet").mkdir(parents=True)
    commands = []

    def run(*args, **kwargs):
        commands.append(args)
        return "0" * 40 if args[:3] == ("git", "rev-parse", "HEAD") else ""

    monkeypatch.setattr(build, "ROOT", tmp_path)
    monkeypatch.setattr(build, "run", run)
    monkeypatch.setattr(build, "image_id", lambda _ref: "sha256:" + "a" * 64)
    monkeypatch.setattr(build, "image_digest", lambda _ref: "localhost/paper-auto-v5-app@sha256:" + "b" * 64)
    build.build(("app",), tmp_path / "deploy/quadlet/images.json")
    builds = [command for command in commands if command[:2] == ("podman", "build")]
    assert len(builds) == 1
    assert "--layers=true" in builds[0]


def test_renderer_rejects_mutable_digest_and_credential_named_input(tmp_path):
    with pytest.raises(renderer.RenderError, match="non-immutable"):
        renderer.load_images(image_manifest(tmp_path, mutable=True))
    with pytest.raises(renderer.RenderError, match="credentials"):
        renderer.load_images(image_manifest(tmp_path, secret=True))


def test_renderer_rejects_escaping_output_and_bad_secret_modes(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    manifest = image_manifest(tmp_path)
    with pytest.raises(renderer.RenderError, match="inside"):
        renderer.generate_units(
            ROOT / "deploy/quadlet", manifest, tmp_path / "outside", state_dir=state
        )
    secret = tmp_path / "token.key"
    secret.write_text("not-read-or-copied")
    secret.chmod(0o644)
    with pytest.raises(renderer.RenderError, match="0600"):
        renderer.secret_file(secret)
    secret.chmod(0o600)
    renderer.secret_file(secret)


def test_rendered_files_are_deterministic_and_no_secret_contents(tmp_path):
    state = tmp_path / "state with space"
    output = state / "quadlet"
    output.mkdir(parents=True)
    manifest = image_manifest(tmp_path)
    result = renderer.install_units(ROOT / "deploy/quadlet", manifest, output, state_dir=state)
    assert str(state) in (output / "paper-v5-api.container").read_text()
    assert "state\\x20with\\x20space" in (output / "paper-v5-dispatch.service").read_text()
    assert (
        result["sha256"]["paper-job@.container"]
        == hashlib.sha256((output / "paper-job@.container").read_bytes()).hexdigest()
    )
    assert not any(path.name.startswith(".") for path in output.iterdir())


def test_backup_and_restore_cli_round_trip(tmp_path, capsys):
    backup = load_tool("backup_v5")
    restore = load_tool("restore_v5")
    root = tmp_path / "backup"
    result = backup.main(
        [
            "--backup-root",
            str(root),
            "--state-dir",
            str(tmp_path),
            "--tag",
            "20261205T010203Z",
            "--remote",
            "rclone:paper-auto/paper-auto-v5-backup",
            "--prune",
            "--dry-run",
            "--require-quiesced",
        ]
    )
    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "dry_run"

    # Verify standalone restore CLI restores verified artifacts cleanly.
    from paper_auto.backup import create_bundle

    def fake_pg(cmd, **kwargs):
        if cmd[0] == "pg_dump":
            Path(cmd[cmd.index("-f") + 1]).write_bytes(b"PGDMP-fake")
        else:
            kwargs["stdout"].write(b"-- globals\n")
        return type("Res", (), {"returncode": 0, "stderr": b""})()

    state = tmp_path / "live-state"
    (state / "tm").mkdir(parents=True)
    (state / "tm" / "sample.json").write_text('{"ok": true}', encoding="utf-8")
    create_bundle(root, "20261206T010203Z", state_dir=state, command_runner=fake_pg)

    target = tmp_path / "restored-state"
    restored = restore.restore_bundle(
        root / "20261206T010203Z",
        target,
        restore_db=False,
    )
    assert restored["status"] == "restored"
    assert restored["restored_artifacts"] == 1
    assert (target / "tm" / "sample.json").read_text(encoding="utf-8") == '{"ok": true}'


def test_renderer_cli_check_reports_all_units(tmp_path, capsys):
    state = tmp_path / "state"
    output = state / "quadlet"
    output.mkdir(parents=True)
    manifest = image_manifest(tmp_path)
    assert (
        renderer.main(
            [
                "--images",
                str(manifest),
                "--state-dir",
                str(state),
                "--output-dir",
                str(output),
                "--check",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "checked"
    assert set(payload["units"]) == set(renderer.TEMPLATES)
    assert len(payload["sha256"]) == len(renderer.TEMPLATES)
    assert not list(output.iterdir())
