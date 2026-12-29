"""Remember the last conversion so a failed one can be picked up again.

A book-length conversion is a many-hour job. When one dies partway through,
the synthesized chunks are all still on disk — the runner caches every chunk
as a WAV and skips the healthy ones on a re-run — so continuing costs minutes
instead of hours. Before this module existed, none of that was reachable from
the GUI: the user had to know to re-select the same source file AND the same
output folder, and nothing told them either of those mattered. A tester lost a
14-hour run this way and started over with a different file.

So the job is written to disk when it starts, updated as it progresses, and
cleared when it finishes. Anything left behind in a non-final state is a job
that can be continued. Every job has a file of its own: converting the next
book, or a second window, must not make the app forget an unfinished one.

The saved state is deliberately the INPUT to a run, not a description of one:
continuing is re-running with the same arguments and letting the runner's chunk
cache do the work. That is why ``out_dir`` is saved even though the GUI could
re-derive it — a re-derived path that differs by one character silently misses
the entire cache, which is the failure this module exists to prevent.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from src import process_lock

logger = logging.getLogger(__name__)

# The config root has one owner. Re-deriving `Path.home() / ".audiobookmaker"`
# here would have made it the fifth copy of that literal in src/.
from src.app_config import CONFIG_DIR as JOB_DIR

# Versions up to 3.24 had this one file for all jobs. The files of today's jobs
# are in a folder next to it.
JOB_FILE = JOB_DIR / "last_job.json"
_JOBS_FOLDER = "unfinished"
# Older ones than this many are forgotten. Their finished parts stay on disk.
_JOBS_KEPT = 10

# A job in one of these states has nothing left to do.
_FINAL_STATES = frozenset({"done", "cancelled"})

# How many times the app may silently resume a failed job before it stops and
# asks. One is deliberate: it recovers a transient death overnight without the
# user present, while a deterministic failure (the kind that dies identically
# every time) surfaces after one wasted attempt rather than several.
MAX_AUTO_RETRIES = 1


@dataclass
class JobState:
    """Everything needed to start the same conversion again."""

    # --- what to convert -------------------------------------------------
    input_mode: str = "pdf"
    pdf_path: Optional[str] = None
    input_text: Optional[str] = None

    # --- how to convert it -----------------------------------------------
    language: str = ""
    voice_pack_path: Optional[str] = None
    reference_audio: Optional[str] = None
    # Its content: the runner's chunk cache is keyed on the recording, not on
    # its path, so a file replaced in place starts the book over.
    reference_sha256: str = ""
    voice_pack_sha256: str = ""  # the same for the pack
    chunk_chars: int = 300
    engine_id: str = ""
    text_chars: int = 0  # length of the text, 0 when it was not known

    # --- where it goes ---------------------------------------------------
    # Saved rather than re-derived. The runner keys its chunk cache off this
    # directory, so a path that differs at all is a full restart.
    output_path_hint: Optional[str] = None
    out_dir: Optional[str] = None

    # --- lifecycle -------------------------------------------------------
    # Tells this run's job from one started later, e.g. in the pause before
    # an automatic retry. Empty in files written by older versions.
    job_id: str = ""
    status: str = "running"
    auto_retries: int = 0
    total_done: int = 0
    total_chunks: int = 0
    updated_at: str = field(default_factory=lambda: _now())

    def is_resumable(self) -> bool:
        """True when this job has work left and enough state to restart it.

        A job still marked ``running`` counts: that means the process died
        without ever reporting an outcome, which is precisely the case worth
        recovering. It is also what the app finds after a crash or a power cut.
        """
        if self.status in _FINAL_STATES:
            return False
        if self.input_mode == "pdf":
            if not self.pdf_path or not os.path.isfile(self.pdf_path):
                return False
        elif not (self.input_text or "").strip():
            return False
        return True

    def may_auto_retry(self) -> bool:
        """True when the app should silently resume rather than ask."""
        return self.is_resumable() and self.auto_retries < MAX_AUTO_RETRIES

    def progress_fraction(self) -> float:
        """How much was already done, 0.0-1.0. Zero when unknown."""
        if self.total_chunks <= 0:
            return 0.0
        return max(0.0, min(1.0, self.total_done / self.total_chunks))


def file_sha256(path: Optional[str]) -> str:
    """Hex digest of a file, or "" when there is none or it cannot be read."""
    if not path:
        return ""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def folder_sha256(path: Optional[str]) -> str:
    """Hex digest of the files in a folder, "" when it cannot be read."""
    if not path or not os.path.isdir(path):
        return ""
    whole = hashlib.sha256()
    try:
        for file in sorted(p for p in Path(path).rglob("*") if p.is_file()):
            whole.update(file.relative_to(path).as_posix().encode("utf-8"))
            with open(file, "rb") as content:
                whole.update(hashlib.file_digest(content, "sha256").digest())
    except OSError:
        return ""
    return whole.hexdigest()


def _file_of(state: JobState) -> Path:
    if not re.fullmatch(r"[0-9A-Za-z_-]{1,64}", state.job_id):
        return JOB_FILE
    return JOB_FILE.parent / _JOBS_FOLDER / f"{state.job_id}.json"


def _saved() -> list[tuple[Path, JobState]]:
    """Every saved job with its file, the latest first."""
    found = []
    for path in [JOB_FILE, *(JOB_FILE.parent / _JOBS_FOLDER).glob("*.json")]:
        try:
            when = path.stat().st_mtime_ns
        except OSError:
            continue
        state = load(path)
        if state is not None:
            found.append((when, path, state))
    found.sort(key=lambda job: job[0], reverse=True)
    return [(path, state) for _when, path, state in found]


def load_job(job_id: str) -> Optional[JobState]:
    """The saved job with this id."""
    return next((s for _p, s in _saved() if s.job_id == job_id), None)


# The jobs this process is working on. The lock goes away with the process, so
# a job that says "running" and has no lock is one that died.
_held: dict[str, Any] = {}


def _lock_name(job_id: str) -> str:
    return f"abm_job_{job_id}"


def hold(state: JobState) -> None:
    """Mark *state* as being converted by this process, until release_all()."""
    if state.job_id and state.job_id not in _held:
        try:
            _held[state.job_id] = process_lock.single_ml_subprocess_lock(
                _lock_name(state.job_id)).acquire()
        except process_lock.LockHeld:
            logger.warning("job %s is held by another process", state.job_id)


def release_all() -> None:
    while _held:
        _held.popitem()[1].release()


def runs_elsewhere(state: JobState) -> bool:
    """True while another window is converting this job."""
    if not state.job_id or state.job_id in _held:
        return False
    if not process_lock._lock_path(_lock_name(state.job_id)).exists():
        return False
    try:
        with process_lock.single_ml_subprocess_lock(_lock_name(state.job_id)):
            return False
    except process_lock.LockHeld:
        return True


def _source(state: JobState) -> tuple:
    if state.input_mode == "pdf":
        return "pdf", os.path.normcase(state.pdf_path or "")
    return state.input_mode, (state.input_text or "").strip()


def start(state: JobState) -> None:
    """Save the job of a run that has begun, in place of an earlier try at the
    same book or text."""
    if not save(state):
        hold(state)
        return  # the earlier record is better than none
    kept = 1
    for path, other in _saved():
        if other.job_id == state.job_id or runs_elsewhere(other):
            continue
        kept += 1
        if _source(other) == _source(state) or kept > _JOBS_KEPT:
            clear(path)
    hold(state)


def forget(state: JobState) -> None:
    """Drop this one job: it is finished, cancelled or cannot go on."""
    clear(_file_of(state))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def save(state: JobState, path: Optional[Path] = None) -> bool:
    """Write the job state atomically. False when that failed.

    Atomic because this is written while a conversion is running: a torn file
    from a mid-write crash would be indistinguishable from no job at all, and
    losing the pointer to the cache is exactly the outcome to avoid. A failure
    to save is logged and swallowed — it must never take down a running
    conversion.
    """
    path = path or _file_of(state)
    state.updated_at = _now()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(asdict(state), fh, indent=2, ensure_ascii=False)
            os.replace(tmp, path)
        except BaseException:
            # os.replace can fail on Windows if something holds the target.
            # Clean up the temp file so the config dir does not fill with them.
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except Exception:
        logger.warning("could not save job state to %s", path, exc_info=True)
        return False
    return True


def load(path: Optional[Path] = None) -> Optional[JobState]:
    """Read the job in *path*, or None if there is none or it is unreadable.
    Without a path, the latest saved job.

    Unknown keys are ignored so a file written by a newer version does not
    crash an older one, and a truncated or hand-edited file is treated as
    absent rather than raising.
    """
    if path is None:
        return next((state for _path, state in _saved()), None)
    try:
        if not path.is_file():
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        # Dataclasses do not check types, so a structurally-valid file with a
        # wrong-typed value constructs fine and blows up much later, far from
        # here. `total_chunks: null` used to reach `if state.total_chunks > 0`
        # inside the button-state refresh, which runs on every keystroke — one
        # TypeError dialog per key. Coerce what can be coerced, drop what
        # cannot, and let the field defaults stand in.
        fields = JobState.__dataclass_fields__
        clean: dict = {}
        for key, value in raw.items():
            if key not in fields or value is None:
                continue
            expected = fields[key].type
            try:
                if "int" in str(expected) and not isinstance(value, bool):
                    clean[key] = int(value)
                elif "str" in str(expected):
                    clean[key] = str(value)
                else:
                    clean[key] = value
            except (TypeError, ValueError):
                continue  # unusable value; the default is safer than a crash
        return JobState(**clean)
    except Exception:
        logger.warning("could not load job state from %s", path, exc_info=True)
        return None


def clear(path: Optional[Path] = None) -> None:
    """Delete one job file; see forget()."""
    path = path or JOB_FILE
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except Exception:
        logger.warning("could not clear job state at %s", path, exc_info=True)


def load_resumable(path: Optional[Path] = None) -> Optional[JobState]:
    """The latest job that is worth offering to continue, if any."""
    states = [load(path)] if path else [state for _path, state in _saved()]
    return next((s for s in states if s is not None and s.is_resumable()
                 and not runs_elsewhere(s)), None)
