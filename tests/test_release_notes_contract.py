"""The release body's shape is a contract the in-app update banner depends on.

Three separate pieces have to agree, and until now none of them were tested:

  .github/workflows/build-release.yml   writes the body
  docs/RELEASE_NOTES_NEXT.md            supplies the news
  src/auto_updater.py                   reads it back in the installed app

v3.23.0 shipped with an empty notes panel because the workflow stopped
emitting a heading the installed reader was looking for. The suite did not
notice, and could not have: the change was pure markdown plus YAML, so the
pre-commit hook's docs-only shortcut skipped the tests, and no test referenced
either file. These lock the parts that broke.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from src.auto_updater import (
    WHATS_NEW_END_MARKER,
    _extract_sha256,
    extract_whats_new,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "build-release.yml"
NOTES = REPO_ROOT / "docs" / "RELEASE_NOTES_NEXT.md"


# ---------------------------------------------------------------------------
# The workflow must keep emitting what older readers need
# ---------------------------------------------------------------------------

def test_workflow_emits_the_whats_new_heading() -> None:
    """Versions up to 3.23.0 start reading at this exact heading.

    Drop it and every user still on an older build gets an update prompt with
    an empty notes panel — they cannot be fixed retroactively, because the
    reader ships inside the version they already have.
    """
    assert '"### What\'s new"' in WORKFLOW.read_text(encoding="utf-8"), (
        "build-release.yml no longer emits the '### What's new' heading; "
        "installed versions up to 3.23.0 will show an empty notes panel"
    )


def test_workflow_emits_the_end_sentinel_the_reader_expects() -> None:
    """The sentinel is what lets a news section be titled "CLI ..." safely."""
    text = WORKFLOW.read_text(encoding="utf-8")
    assert f'"{WHATS_NEW_END_MARKER}"' in text, (
        f"build-release.yml must emit {WHATS_NEW_END_MARKER!r} to close the "
        f"news section; auto_updater.WHATS_NEW_END_MARKER expects it"
    )


def test_workflow_closes_the_news_before_the_installation_section() -> None:
    """Order matters: a sentinel after Installation would not bound anything."""
    text = WORKFLOW.read_text(encoding="utf-8")
    assert text.index(f'"{WHATS_NEW_END_MARKER}"') < text.index('"### Installation"')


# ---------------------------------------------------------------------------
# The notes file must stay readable by the OLD extractor
# ---------------------------------------------------------------------------

def test_notes_file_exists() -> None:
    """A missing file publishes a release with no news at all."""
    assert NOTES.is_file(), (
        "docs/RELEASE_NOTES_NEXT.md is missing; the next release would ship "
        "without a What's new section"
    )


def test_notes_open_with_flat_prose_not_a_heading() -> None:
    """Readers up to 3.23.0 stop at the first sub-heading under "What's new".

    So whatever sits between that heading and the notes' own first `###` is
    the ONLY thing they ever display. Start the file with a `###` and they get
    an empty panel, which is precisely the 3.23.0 defect.
    """
    first = next(
        (ln for ln in NOTES.read_text(encoding="utf-8").splitlines() if ln.strip()),
        "",
    )
    assert not first.lstrip().startswith("#"), (
        f"docs/RELEASE_NOTES_NEXT.md opens with a heading ({first!r}). It must "
        f"open with a flat summary paragraph, or installed versions up to "
        f"3.23.0 show an empty notes panel."
    )


def test_notes_do_not_smuggle_in_the_technical_tail() -> None:
    """The pipeline appends install text and hashes; the notes must not."""
    text = NOTES.read_text(encoding="utf-8")
    assert not re.search(r"(?im)^#{1,6}\s*installation\s*$", text)
    # The updater takes the first hash in the body, so one quoted here would
    # make every installed app reject the installer.
    assert not re.search(r"(?i)sha-?256:", text)
    assert WHATS_NEW_END_MARKER not in text


def test_the_build_checks_the_hash_the_updater_will_read() -> None:
    """Both guards, before and after publishing, must look for the installer
    hash with the same pattern as the installed app."""
    patterns = re.findall(
        r"\[regex\]::Match\(\$\w+, '([^']+)'\)", WORKFLOW.read_text(encoding="utf-8")
    )
    assert len(patterns) == 2
    for news in (["Plain news."], ["Quoted:", "sha256: `" + "F" * 64 + "`"]):
        body = _assembled_body(news)
        for pattern in patterns:
            assert re.search(pattern, body).group(1).lower() == _extract_sha256(body)


def test_the_hash_lines_and_file_names_the_updater_relies_on() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    installer, cli = '"SHA-256: $hash"', '"CLI: SHA-256: $cliHash"'
    assert text.index(installer) < text.index(cli)
    assert '"installer/Output/AudiobookMaker-Setup-$version.exe.sha256"' in text
    assert "installer/Output/*.exe.sha256" in text
    setup = (REPO_ROOT / "installer" / "setup.iss").read_text(encoding="utf-8")
    assert "OutputBaseFilename=AudiobookMaker-Setup-{#MyAppVersion}" in setup


def test_the_installer_waits_for_the_mutex_the_app_holds() -> None:
    setup = (REPO_ROOT / "installer" / "setup.iss").read_text(encoding="utf-8")
    app = (REPO_ROOT / "src" / "single_instance.py").read_text(encoding="utf-8")
    name = re.search(r"(?m)^AppMutex=(\S+)", setup).group(1)
    assert f'"{name}"' in app


# ---------------------------------------------------------------------------
# The tag build refuses notes that were never written for the release
# ---------------------------------------------------------------------------

RESET_PLACEHOLDER = "<!-- release-notes: not written yet -->"


def _guard_script() -> str:
    """The guard step's shell script, cut out of build-release.yml."""
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()
    start = next(
        i for i, ln in enumerate(lines)
        if "release notes must be written for this release" in ln
    )
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    end = next(i for i in range(run, len(lines)) if lines[i].strip() == "shell: bash")
    return "\n".join(ln[10:] for ln in lines[run + 1:end]) + "\n"


def _bash() -> str | None:
    if sys.platform == "win32":
        # Not shutil.which: on Windows "bash" can resolve to the WSL launcher.
        git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
        return str(git_bash) if git_bash.is_file() else None
    return shutil.which("bash")


def _run_guard(tmp_path: Path, notes: str) -> int:
    (tmp_path / "docs").mkdir(exist_ok=True)
    (tmp_path / "docs" / "RELEASE_NOTES_NEXT.md").write_text(notes, encoding="utf-8")
    script = tmp_path / "guard.sh"
    script.write_text(_guard_script(), encoding="utf-8", newline="\n")
    # Outside any git repo there is no previous tag, so the unchanged-since-
    # last-tag check is skipped and only the file's own content is judged.
    return subprocess.run(
        [_bash(), str(script)], cwd=tmp_path, capture_output=True,
        env={"GITHUB_REF_NAME": "v9.9.9", "PATH": os.environ["PATH"]},
    ).returncode


def test_reset_placeholder_is_what_the_guard_looks_for() -> None:
    """The skill resets the file to this line; the build must recognise it."""
    assert RESET_PLACEHOLDER.removeprefix("<!-- ").removesuffix(" -->") in _guard_script()


@pytest.mark.skipif(_bash() is None, reason="needs bash (Git Bash on Windows)")
@pytest.mark.parametrize(
    "notes, ok",
    [
        ("This update fixes a thing.\n\n### Details\n\nMore.\n", True),
        (RESET_PLACEHOLDER + "\n", False),
        ("", False),
        ("### Heading first\n\nThen text.\n", False),
        ("\n\n### Heading after blank lines\n", False),
    ],
    ids=["written", "placeholder", "empty", "heading-first", "heading-after-blanks"],
)
def test_guard_accepts_only_written_notes(tmp_path: Path, notes: str, ok: bool) -> None:
    assert (_run_guard(tmp_path, notes) == 0) is ok


# ---------------------------------------------------------------------------
# End to end: assemble a body the way the workflow does, then read it back
# ---------------------------------------------------------------------------

def _assembled_body(news: list[str], version: str = "9.9.9") -> str:
    """Mirror the line order build-release.yml writes."""
    return "\n".join(
        [f"## AudiobookMaker {version}", "", "### What's new", ""]
        + news
        + [
            "",
            WHATS_NEW_END_MARKER,
            "",
            "### Installation",
            "",
            "1. Download it",
            "",
            "### CLI (command-line interface)",
            "",
            "Download the zip",
            "",
            "---",
            "SHA-256: " + "a" * 64,
            "CLI: SHA-256: " + "b" * 64,
        ]
    )


def test_the_real_notes_file_survives_the_round_trip() -> None:
    """Whatever is staged for the next release must actually render."""
    news = NOTES.read_text(encoding="utf-8").splitlines()
    out = extract_whats_new(_assembled_body(news))
    assert out, "the staged release notes extract to nothing"
    for leaked in ("### Installation", "SHA-256:", "Download the zip"):
        assert leaked not in out


def test_a_news_section_titled_cli_is_not_truncated() -> None:
    """Regression: the stop pattern used to match any heading starting "CLI".

    This project ships a CLI, so that is a section title a release will
    plausibly use, and matching it silently dropped every later section.
    """
    out = extract_whats_new(_assembled_body([
        "### Faster conversions",
        "Now quicker.",
        "",
        "### CLI gets a resume flag",
        "You can resume from the terminal.",
        "",
        "### Fixes",
        "- a fix",
    ]))
    assert "### CLI gets a resume flag" in out
    assert "resume from the terminal" in out
    assert "- a fix" in out, "sections after the CLI heading were dropped"


def test_a_news_section_titled_installation_is_not_truncated() -> None:
    """Same defect, the other keyword."""
    out = extract_whats_new(_assembled_body([
        "### Installation is faster now",
        "Half the download.",
        "",
        "### Fixes",
        "- another fix",
    ]))
    assert "Half the download." in out
    assert "- another fix" in out


def test_an_unexpected_technical_section_does_not_reach_the_banner() -> None:
    """The sentinel bounds the news, so a new tail section cannot leak in."""
    body = _assembled_body(["### Faster conversions", "Now quicker."]).replace(
        "### Installation",
        "### Verifying your download\n\nCompare the hash.\n\n### Installation",
        1,
    )
    out = extract_whats_new(body)
    assert "Verifying your download" not in out
    assert "Compare the hash." not in out


def test_a_horizontal_rule_in_the_news_does_not_truncate_it() -> None:
    """Regression: `---` was a stop even when the sentinel said where news ends.

    A horizontal rule is ordinary markdown for separating sections, so this
    was likelier to fire than any of the heading cases.
    """
    out = extract_whats_new(_assembled_body([
        "Summary line.",
        "",
        "### First",
        "a",
        "",
        "---",
        "",
        "### Second",
        "b",
    ]))
    assert "### Second" in out, "content after a horizontal rule was dropped"
    assert "SHA-256" not in out
    assert "### Installation" not in out


def test_a_setext_underline_in_the_news_does_not_truncate_it() -> None:
    """`Title` over `-----` is a markdown H2, and matched the rule pattern."""
    out = extract_whats_new(_assembled_body([
        "Summary line.",
        "",
        "Big heading",
        "-----------",
        "",
        "### Later",
        "c",
    ]))
    assert "### Later" in out
    assert "SHA-256" not in out


def test_a_hash_line_quoted_in_the_news_does_not_truncate_it() -> None:
    """Notes explaining hash verification may quote the line verbatim.

    The stop pattern anchors to the start of the line, so a quoted example
    beginning "SHA-256:" looked exactly like the machine tail.
    """
    out = extract_whats_new(_assembled_body([
        "Summary line.",
        "",
        "### Verifying a download",
        "Each release ends with a line like this one:",
        "",
        "SHA-256: " + "f" * 64,
        "",
        "### After",
        "y",
    ]))
    assert "### After" in out, "content after a quoted hash line was dropped"


def test_crlf_body_with_a_sentinel_reads_cleanly() -> None:
    """GitHub serves release bodies with CRLF."""
    body = _assembled_body(["Summary line.", "", "### One", "x"]).replace("\n", "\r\n")
    out = extract_whats_new(body)
    assert "### One" in out
    assert "\r" not in out
    assert "### Installation" not in out


def test_a_misplaced_sentinel_does_not_dump_the_tail_into_the_banner() -> None:
    """Regression: trusting the sentinel absolutely was unsafe if it moved.

    A hand-edited release whose sentinel ends up below the hashes made the
    banner show install steps and the SHA-256 line as though they were news.
    The pipeline's own tail headings now end the news regardless.
    """
    body = "\n".join([
        "## AudiobookMaker 9.9.9",
        "",
        "### What's new",
        "",
        "Summary line.",
        "",
        "### Installation",
        "",
        "1. Download it",
        "",
        "### CLI (command-line interface)",
        "",
        "Get the zip",
        "",
        "---",
        "SHA-256: " + "a" * 64,
        "",
        WHATS_NEW_END_MARKER,
    ])
    out = extract_whats_new(body)
    assert out == "Summary line."


def test_a_body_published_before_the_sentinel_still_reads() -> None:
    """Every release up to 3.23.0 lacks the sentinel and must keep working."""
    legacy = "\n".join([
        "## AudiobookMaker 3.22.0",
        "",
        "### What's new",
        "- Cleaner Finnish narration pauses",
        "",
        "### Installation",
        "Run the installer.",
        "",
        "### CLI (command-line interface)",
        "Download the zip.",
        "",
        "---",
        "SHA-256: " + "c" * 64,
    ])
    out = extract_whats_new(legacy)
    assert out == "- Cleaner Finnish narration pauses"
