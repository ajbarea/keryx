"""The tests that run git leave alone a repository the environment names, as git's hooks do."""

import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def contents(folder: Path) -> dict[str, bytes]:
    files = (p for p in sorted(folder.rglob("*")) if p.is_file())
    return {str(p.relative_to(folder)): p.read_bytes() for p in files}


def test_a_suite_started_from_a_hook_leaves_that_repository_alone(tmp_path):
    named = tmp_path / "named"
    git = ["git", "-C", str(named), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    # Not left to the fixture under test: without it, a hook's repository would get this commit.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "init", "-q", "-b", "main", str(named)], check=True, env=env)
    (named / "kept.txt").write_text("kept\n")
    subprocess.run([*git, "add", "-A"], check=True, env=env)
    subprocess.run([*git, "commit", "-qm", "kept"], check=True, env=env)
    before = contents(named)

    # The object folder too: a fixture that drops only the first three still writes there.
    hook = {
        "GIT_DIR": str(named / ".git"),
        "GIT_WORK_TREE": str(named),
        "GIT_INDEX_FILE": str(named / ".git" / "index"),
        "GIT_OBJECT_DIRECTORY": str(named / ".git" / "objects"),
    }
    options = ["-q", "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'child'}"]
    done = subprocess.run(
        [sys.executable, "-m", "pytest", *options, str(HERE / "test_hook.py")],
        env=env | hook,
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert contents(named) == before
    assert done.returncode == 0, done.stdout[-2000:]
