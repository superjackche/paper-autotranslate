import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECKER = ROOT / "tools" / "check_repo_hygiene.py"


def run_checker(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CHECKER), str(root)],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )


def test_markdown_link_checker_rejects_missing_local_target(tmp_path):
    document = tmp_path / "docs" / "guide.md"
    document.parent.mkdir()
    document.write_text("[missing](missing.md)\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)

    result = run_checker(tmp_path)

    assert result.returncode == 1
    assert result.stdout == "docs/guide.md: missing local link target: missing.md\n"


def test_markdown_link_checker_accepts_relative_file_anchor_and_external_link(tmp_path):
    target = tmp_path / "docs" / "target.md"
    target.parent.mkdir()
    target.write_text("# Target\n", encoding="utf-8")
    document = target.with_name("guide.md")
    document.write_text(
        "[target](target.md#target) [web](https://example.invalid) [self](#target)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)

    result = run_checker(tmp_path)

    assert result.returncode == 0
    assert result.stdout == ""


def test_tracked_runtime_artifacts_are_rejected(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    runtime = tmp_path / "state" / "jobs.sqlite3"
    runtime.parent.mkdir()
    runtime.write_bytes(b"fixture")
    subprocess.run(["git", "add", "state/jobs.sqlite3"], cwd=tmp_path, check=True)

    result = run_checker(tmp_path)

    assert result.returncode == 1
    assert result.stdout == "tracked runtime artifact is forbidden: state/jobs.sqlite3\n"


def test_repository_hygiene_is_clean():
    result = run_checker(ROOT)

    assert result.returncode == 0
    assert result.stdout == ""
