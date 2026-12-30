"""Build a traceable deployment bundle without reading live configuration or state."""

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_bridge(output):
    source = ROOT / "vendor/index-translate"
    provenance = json.loads((source / "provenance.json").read_text())
    patch = ROOT / provenance["patch"]
    output.parent.mkdir(parents=True, exist_ok=True)
    source = ROOT / "patches"
    patch_path = (source / patch.name).resolve()
    if (
        source.resolve() not in patch_path.parents
        or sha(patch_path) != provenance["patch_sha256"]
    ):
        raise ValueError("Bridge patch path or SHA does not match its provenance")
    base = ROOT / "vendor/index-translate" / provenance["base_file"]
    if sha(base) != provenance["base_sha256"]:
        raise ValueError("Bridge preimage SHA does not match its provenance")
    with tempfile.TemporaryDirectory(prefix="zotero-bridge-") as directory:
        stage = Path(directory)
        shutil.copyfile(base, stage / "call_api.py")
        subprocess.run(
            ["patch", "--batch", "--fuzz=0", "-p1", "-i", str(patch_path)],
            cwd=stage,
            check=True,
        )
        if sha(stage / "call_api.py") != provenance["patched_sha256"]:
            raise ValueError("Patched bridge SHA differs from the verified deployment")
        shutil.copyfile(stage / "call_api.py", output)


def release(output, deployment_config):
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT).strip():
        raise ValueError("Commit the project before building a release")
    output.mkdir(parents=True)
    entries = []
    groups = {
        "autotranslate": [
            "core.py",
            "worker.py",
            "service.py",
            "run_job.py",
            "launch_job.py",
        ],
        "paddle": ["paddle_preprocess.py", "math_text_layer.py", "pdf2zh_next"],
        "index_transport": [
            "admission.py",
            "stream_completion.py",
            "model_fallback.py",
        ],
        "pdf_layout": [
            "paper_pdf.py",
            "typography.py",
            "layout_policy.py",
            "cmap_repair.py",
            "pdf2zh_next",
        ],
    }
    targets = {
        "autotranslate": "zotero-autotranslate",
        "paddle": "zotero-paddle",
        "index_transport": "zotero-index-translate",
        "pdf_layout": "zotero-pdf-layout/v4",
    }
    for component, names in groups.items():
        folder = output / "runtime" / targets[component]
        folder.mkdir(parents=True)
        for name in names:
            destination = folder / name
            shutil.copyfile(ROOT / "src" / component / name, destination)
            destination.chmod(
                0o755 if name in ("launch_job.py", "pdf2zh_next") else 0o644
            )
            target = "/opt/" + targets[component] + "/" + name
            if name == "launch_job.py":
                target = "/usr/local/sbin/zotero-paper-job-launch"
            elif name == "pdf2zh_next" and component == "paddle":
                target = "/opt/zotero-paddle/bin/pdf2zh_next"
            elif name == "pdf2zh_next" and component == "pdf_layout":
                target = "/opt/zotero-pdf-layout/v4/bin/pdf2zh_next"
            entries.append(
                {
                    "file": str(destination.relative_to(output)),
                    "target": target,
                    "sha256": sha(destination),
                    "mode": "0755"
                    if name in ("launch_job.py", "pdf2zh_next")
                    else "0644",
                }
            )
    asset_source = ROOT / "src/pdf_layout/assets"
    asset_target = output / "runtime/zotero-pdf-layout/v4/assets"
    shutil.copytree(asset_source, asset_target)
    provenance = json.loads((asset_source / "provenance.json").read_text())
    expected = {row["file"]: row["sha256"] for row in provenance["files"]}
    for path in sorted(asset_source.rglob("*")):
        if not path.is_file():
            continue
        destination = asset_target / path.relative_to(asset_source)
        if path.suffix == ".ttf" and sha(destination) != expected.get(path.name):
            raise ValueError("Bundled font does not match provenance: " + path.name)
        destination.chmod(0o644)
        entries.append(
            {
                "file": str(destination.relative_to(output)),
                "target": "/opt/zotero-pdf-layout/v4/assets/"
                + str(path.relative_to(asset_source)),
                "sha256": sha(destination),
                "mode": "0644",
            }
        )
    bridge = output / "runtime/zotero-index-translate/call_api.py"
    build_bridge(bridge)
    entries.append(
        {
            "file": str(bridge.relative_to(output)),
            "target": "/opt/zotero-index-translate/call_api.py",
            "sha256": sha(bridge),
            "mode": "0644",
        }
    )
    plugin = output / "Paper-AutoTranslate-0.1.2.xpi"
    command = [sys.executable, str(ROOT / "src/autotranslate/build.py"), str(plugin)]
    if deployment_config is not None:
        command.extend(["--deployment-config", str(deployment_config.resolve())])
    subprocess.run(command, check=True)
    subprocess.run(
        [
            "git",
            "archive",
            "--format=tar",
            "--prefix=source/",
            "--output",
            str((output / "source.tar").resolve()),
            "HEAD",
        ],
        cwd=ROOT,
        check=True,
    )
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
    ).strip()
    manifest = {
        "schema": 1,
        "source_commit": commit,
        "files": entries,
        "plugin": {
            "file": plugin.name,
            "sha256": sha(plugin),
            "deployment_configured": deployment_config is not None,
        },
        "source_archive_sha256": sha(output / "source.tar"),
        "excluded": [
            "live configuration",
            "credentials",
            "library/queue data",
            "virtual environments",
            "engine caches",
        ],
    }
    (output / "release.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    )
    print(
        json.dumps(
            {
                "source_commit": commit,
                "runtime_files": len(entries),
                "manifest": str(output / "release.json"),
            }
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--deployment-config", type=Path)
    args = parser.parse_args()
    release(args.output.resolve(), args.deployment_config)
