"""A local clone must have the project git hooks active.

Fresh clones don't get hooks automatically — git won't run code on clone, by
design. Without them, commits skip the staging gates, the vendor-branding
scan, the CLI/skill-catalog sync checks, and the test gate; CI is the only
backstop. This test makes a missing install loud the first time the suite runs
locally and points at the one-command fix, converting the "I forgot to install
the hooks" bypass from silent to caught.

Skipped where hooks are neither present nor required:
  * CI — never commits, so hooks aren't installed and shouldn't be demanded.
  * No working .git (source export / tarball) — hooks don't apply.
  * git not on PATH — nothing to check.

Accepts either activation mechanism so it doesn't false-fail across the
core.hooksPath switch or on older symlink-based installs:
  * core.hooksPath points at a directory containing pre-commit + commit-msg
    (the current install-hooks.sh sets this to scripts/), or
  * the default .git/hooks/ holds them (legacy symlink/copy install).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
_HOOK_NAMES = ("pre-commit", "commit-msg")


def _in_ci() -> bool:
    return any(os.environ.get(v) for v in ("CI", "GITHUB_ACTIONS"))


def _hooks_dir_has_all(d: Path) -> bool:
    return all((d / name).exists() for name in _HOOK_NAMES)


@pytest.mark.skipif(_in_ci(), reason="CI never commits; hooks not required there")
def test_project_git_hooks_are_active() -> None:
    if not (REPO_ROOT / ".git").exists():
        pytest.skip("no .git (source export / tarball) — hooks not applicable")

    try:
        configured = subprocess.run(
            ["git", "config", "--get", "core.hooksPath"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
    except FileNotFoundError:
        pytest.skip("git not on PATH")

    candidates: list[Path] = []
    if configured:
        p = Path(configured)
        # A relative core.hooksPath is resolved per working tree; for this
        # checkout that anchors at the repo root.
        candidates.append(p if p.is_absolute() else REPO_ROOT / p)
    candidates.append(REPO_ROOT / ".git" / "hooks")  # git's default location

    if any(_hooks_dir_has_all(d) for d in candidates):
        return

    pytest.fail(
        "Project git hooks are not active — commits would skip the staging "
        "gates, vendor-branding scan, and CLI/skill-catalog sync checks. "
        "Fix: bash scripts/install-hooks.sh"
    )


@pytest.mark.parametrize("name, blocked", [
    ("kirj\u00e4.m4a", True), ("book.epub", True), ("notes.md", False)])
def test_the_hook_sees_book_files_with_any_name(tmp_path, name, blocked):
    """git writes a name with \u00e4 in it in quotes and codes unless told not to."""
    bash = shutil.which("bash")
    git = shutil.which("git")
    if os.name == "nt" and git:  # not the bash of WSL
        # git is in <Git>/cmd, or in <Git>/mingw64/bin when git itself runs us.
        bash = next((str(p / "bin" / "bash.exe") for p in Path(git).parents
                     if (p / "bin" / "bash.exe").is_file()), None)
    if not bash or not git:
        pytest.skip("needs git and bash")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    # A Python in a folder with a space, that says yes to everything.
    python = tmp_path / "my tools" / "python"
    python.parent.mkdir()
    python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8", newline="\n")
    python.chmod(0o755)
    env["ABM_TEST_PYTHON"] = python.as_posix()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / name).write_text("x", encoding="utf-8")
    for command in (["init", "-q"], ["add", "."]):
        subprocess.run([git, *command], cwd=repo, env=env, check=True)
    done = subprocess.run(
        [bash, (REPO_ROOT / "scripts" / "pre-commit").as_posix()], cwd=repo,
        env=env, capture_output=True, text=True, encoding="utf-8")
    assert ("BLOCKED" in done.stdout) is blocked, done.stdout + done.stderr
    assert (done.returncode != 0) is blocked, done.stdout + done.stderr
