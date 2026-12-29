"""Voice-pack on-disk artefact format.

A voice pack is a directory that bundles everything needed to speak in a
cloned voice: a human-readable ``meta.yaml``, a short preview ``sample.wav``,
and tier-specific assets (LoRA adapter weights for the ``full_lora`` and
``reduced_lora`` tiers, or a reference clip for the ``few_shot`` tier).

This module defines the dataclasses, validation rules, and filesystem helpers
for discovering, loading, validating, and installing voice packs. The GUI
scans a packs root, surfaces valid packs to the user, and lists broken packs
separately via :func:`validate_pack_dir`.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import tempfile
import time
import unicodedata
import uuid
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from src.file_moves import discard, move_into_place, part_path

logger = logging.getLogger(__name__)

VOICE_PACK_FORMAT_VERSION: int = 1
VALID_TIERS: tuple[str, ...] = ("full_lora", "reduced_lora", "few_shot")

# Portable single-file form of a voice pack: a zip whose members all live
# under a top-level ``<slug>/`` directory. The double extension keeps the
# ".zip" the OS recognises while still announcing the AudiobookMaker origin.
PACK_ARCHIVE_SUFFIX: str = ".abvpack.zip"

_REQUIRED_META_KEYS: tuple[str, ...] = (
    "name",
    "language",
    "tier",
    "tier_reason",
    "total_source_minutes",
)


class VoicePackError(Exception):
    """Raised by load/install helpers when a voice pack is malformed."""


def _non_negative_int(value: Any) -> int:
    """``value`` as an int >= 0; anything unreadable counts as 0 (no limit).

    Matches how the runner reads the same key, so a hand-edited value can
    never make the app refuse a pack the runner would happily use.
    """
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def normalize_language(value: Any) -> str:
    """"fi-FI", "fin" and "FI" are all "fi", the code the app uses."""
    code = str(value or "").strip().lower().replace("_", "-").split("-")[0]
    return {"fin": "fi", "finnish": "fi", "eng": "en", "english": "en"}.get(
        code, code)


@dataclass
class VoicePackMeta:
    """Structured view of a voice pack's ``meta.yaml`` file."""

    name: str
    language: str
    tier: str
    tier_reason: str
    total_source_minutes: float
    emotion_coverage: dict[str, int] = field(default_factory=dict)
    base_model: str = "chatterbox-multilingual"
    format_version: int = VOICE_PACK_FORMAT_VERSION
    created_at: str = ""
    notes: str = ""
    # Longest text chunk the pack can say in one generation; 0 means no
    # limit. LoRA packs can end long chunks in garbled sound
    # (docs/FINDINGS.md F-007), so the runner keeps chunks at or below it.
    max_chunk_chars: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Return a plain ``dict`` suitable for YAML serialisation."""

        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "VoicePackMeta":
        """Build a :class:`VoicePackMeta` from a parsed YAML mapping.

        Missing optional keys fall back to their dataclass defaults. Missing
        required keys raise :class:`KeyError` with a clear name.
        """

        for key in _REQUIRED_META_KEYS:
            if key not in data:
                raise KeyError(key)
        return cls(
            name=str(data["name"]),
            language=normalize_language(data["language"]),
            tier=str(data["tier"]),
            tier_reason=str(data["tier_reason"]),
            total_source_minutes=float(data["total_source_minutes"]),
            emotion_coverage=dict(data.get("emotion_coverage") or {}),
            base_model=str(data.get("base_model", "chatterbox-multilingual")),
            format_version=int(data.get("format_version", VOICE_PACK_FORMAT_VERSION)),
            created_at=str(data.get("created_at", "")),
            notes=str(data.get("notes", "")),
            max_chunk_chars=_non_negative_int(data.get("max_chunk_chars")),
        )


@dataclass
class VoicePack:
    """A loaded voice pack: its root directory plus parsed metadata."""

    root: Path
    meta: VoicePackMeta

    @property
    def sample_path(self) -> Path:
        """Path to the preview ``sample.wav`` clip."""

        return self.root / "sample.wav"

    @property
    def adapter_path(self) -> Path:
        """Path to the LoRA adapter weights (tier-dependent)."""

        return self.root / "adapter.pt"

    @property
    def reference_path(self) -> Path:
        """Path to the few-shot reference clip (tier-dependent)."""

        return self.root / "reference.wav"

    @property
    def display_name(self) -> str:
        """Human-readable name suitable for the GUI voice picker."""

        return self.meta.name


def default_voice_packs_root() -> Path:
    """Return the default voice-packs directory under the user's home folder."""

    return Path.home() / ".audiobookmaker" / "voice_packs"


def _meta_path(pack_dir: Path) -> Path:
    return pack_dir / "meta.yaml"


def validate_pack_dir(pack_dir: str | Path) -> list[str]:
    """Return a list of validation issues. Empty list means the pack is valid.

    Issues are short human-readable strings (``'meta.yaml missing'``,
    ``'adapter.pt missing for tier=full_lora'``, ...). Unlike :func:`load_pack`,
    this never raises for malformed packs; it returns every problem it finds
    so a health-check UI can display them all at once.
    """

    pack_dir = Path(pack_dir)
    issues: list[str] = []

    if not pack_dir.exists():
        issues.append(f"pack directory missing: {pack_dir}")
        return issues
    if not pack_dir.is_dir():
        issues.append(f"pack path is not a directory: {pack_dir}")
        return issues

    meta_path = _meta_path(pack_dir)
    if not meta_path.exists():
        issues.append("meta.yaml missing")
        # Without meta we can still check sample.wav, but not tier-specific assets.
        if not (pack_dir / "sample.wav").exists():
            issues.append("sample.wav missing")
        return issues

    try:
        raw = yaml.safe_load(meta_path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, OSError, UnicodeDecodeError) as exc:
        issues.append(f"meta.yaml parse error: {exc}")
        return issues

    if not isinstance(raw, dict):
        issues.append("meta.yaml is not a mapping")
        return issues

    try:
        meta = VoicePackMeta.from_dict(raw)
    except KeyError as exc:
        issues.append(f"meta.yaml missing required key: {exc.args[0]}")
        return issues
    except (TypeError, ValueError) as exc:
        issues.append(f"meta.yaml has bad value: {exc}")
        return issues

    if meta.tier not in VALID_TIERS:
        issues.append(
            f"unknown tier {meta.tier!r}; expected one of {', '.join(VALID_TIERS)}"
        )

    if meta.format_version > VOICE_PACK_FORMAT_VERSION:
        issues.append(
            f"voice pack format version {meta.format_version} is newer than "
            f"supported version {VOICE_PACK_FORMAT_VERSION}; update the app"
        )

    if not (pack_dir / "sample.wav").exists():
        issues.append("sample.wav missing")

    if meta.tier in ("full_lora", "reduced_lora"):
        if not (pack_dir / "adapter.pt").exists():
            issues.append(f"adapter.pt missing for tier={meta.tier}")
    elif meta.tier == "few_shot":
        if not (pack_dir / "reference.wav").exists():
            issues.append("reference.wav missing for tier=few_shot")

    return issues


def load_pack(pack_dir: str | Path) -> VoicePack:
    """Load and validate a voice pack directory.

    Raises
    ------
    FileNotFoundError
        If ``pack_dir`` does not exist or is not a directory.
    VoicePackError
        If ``meta.yaml`` is missing, unparseable, or describes an invalid
        / future-versioned / tier-incomplete pack.
    """

    pack_dir = Path(pack_dir)
    if not pack_dir.exists() or not pack_dir.is_dir():
        raise FileNotFoundError(f"voice pack directory not found: {pack_dir}")

    meta_path = _meta_path(pack_dir)
    if not meta_path.exists():
        raise VoicePackError(f"meta.yaml missing in {pack_dir}")

    try:
        raw = yaml.safe_load(meta_path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, OSError, UnicodeDecodeError) as exc:
        raise VoicePackError(f"meta.yaml parse error in {pack_dir}: {exc}") from exc

    if not isinstance(raw, dict):
        raise VoicePackError(f"meta.yaml in {pack_dir} is not a mapping")

    try:
        meta = VoicePackMeta.from_dict(raw)
    except KeyError as exc:
        missing = exc.args[0] if exc.args else "?"
        raise VoicePackError(
            f"meta.yaml in {pack_dir} missing required key: {missing}"
        ) from exc
    except (TypeError, ValueError) as exc:
        raise VoicePackError(f"meta.yaml in {pack_dir} has bad value: {exc}") from exc

    if meta.tier not in VALID_TIERS:
        raise VoicePackError(
            f"unknown tier {meta.tier!r} in {pack_dir}; "
            f"expected one of {', '.join(VALID_TIERS)}"
        )

    if meta.format_version > VOICE_PACK_FORMAT_VERSION:
        raise VoicePackError(
            f"voice pack format version {meta.format_version} is newer than "
            f"supported version {VOICE_PACK_FORMAT_VERSION}; update the app"
        )

    if not (pack_dir / "sample.wav").exists():
        raise VoicePackError(f"sample.wav missing in {pack_dir}")

    if meta.tier in ("full_lora", "reduced_lora"):
        if not (pack_dir / "adapter.pt").exists():
            raise VoicePackError(
                f"adapter.pt missing for tier={meta.tier} in {pack_dir}"
            )
    elif meta.tier == "few_shot":
        if not (pack_dir / "reference.wav").exists():
            raise VoicePackError(
                f"reference.wav missing for tier=few_shot in {pack_dir}"
            )

    return VoicePack(root=pack_dir, meta=meta)


def list_packs(root: str | Path | None = None) -> list[VoicePack]:
    """Scan a voice-packs root and return every valid pack inside.

    Invalid pack subdirectories are skipped and logged; the UI surfaces them
    via a separate :func:`validate_pack_dir` health-check pass. Returned
    packs are sorted by lowercased display name.
    """

    root_path = Path(root) if root is not None else default_voice_packs_root()
    if not root_path.exists() or not root_path.is_dir():
        return []

    packs: list[VoicePack] = []
    for child in root_path.iterdir():
        # A dot marks a folder that staged_folder was still filling.
        if not child.is_dir() or child.name.startswith("."):
            continue
        try:
            packs.append(load_pack(child))
        except (FileNotFoundError, VoicePackError) as exc:
            logger.warning("Skipping voice pack %s: %s", child.name, exc)
            continue

    packs.sort(key=lambda p: p.meta.name.lower())
    return packs


_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")
_SLUG_COLLAPSE_RE = re.compile(r"_+")


def _slugify(name: str) -> str:
    """Turn a display name into a filesystem-safe folder slug.

    Drops accents (``ä`` becomes ``a``), lowercases, replaces any run of
    non-``[a-z0-9_-]`` characters with a single underscore, collapses
    repeats, and strips leading/trailing underscores. Falls back to
    ``'voice-pack'`` if the result is empty.
    """

    folded = unicodedata.normalize("NFKD", name)
    ascii_only = folded.encode("ascii", "ignore").decode("ascii")
    return _clean_slug(ascii_only)


def _clean_slug(name: str) -> str:
    cleaned = _SLUG_CLEAN_RE.sub("_", name.strip().lower())
    collapsed = _SLUG_COLLAPSE_RE.sub("_", cleaned).strip("_")
    return collapsed or "voice-pack"


def _install_slug(root: Path, meta: VoicePackMeta) -> str:
    """The folder name for a pack: its own folder if it is installed already.

    Two voices can lead to the same slug (``Mäki`` and ``Maki``, or one
    voice's Finnish and English packs); the later one gets a number.
    """
    def is_same_voice(slug: str) -> bool:
        try:
            other = load_pack(root / slug).meta
        except (FileNotFoundError, VoicePackError):
            return False
        return (other.name, other.language) == (meta.name, meta.language)

    def is_taken(slug: str) -> bool:
        """What a failed import left is not. A pack that only cannot be read
        is: one wrong character in meta.yaml must not cost the training."""
        folder = root / slug
        return not validate_pack_dir(folder) or any(
            path.is_file() for pattern in (
                "adapter.pt", "adapter_model*", "reference.wav")
            for path in folder.glob(pattern))

    slug = _slugify(meta.name)
    # Versions up to 3.24 did not drop accents.
    own = {slug, _clean_slug(meta.name)}
    numbered = sorted(
        (int(match[1]), folder.name) for folder in root.glob(f"{slug}_*")
        if (match := re.fullmatch(rf"{re.escape(slug)}_(\d+)", folder.name)))
    for candidate in [*sorted(own), *(name for _n, name in numbered)]:
        if is_same_voice(candidate):
            return candidate
    candidate, number = slug, 2
    while is_taken(candidate):
        candidate, number = f"{slug}_{number}", number + 1
    return candidate


@contextlib.contextmanager
def staged_folder(destination: Path) -> Iterator[Path]:
    """Yield an empty folder that takes *destination*'s place at the end.

    The old folder stays as it is until the new one is complete, so the new
    contents may come from it, and a full disk cannot leave half a pack.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    mark = uuid.uuid4().hex[:8]
    new = destination.parent / f".new_{mark}"
    old = destination.parent / f".old_{mark}"
    new.mkdir()
    try:
        yield new
        if destination.exists():
            os.replace(destination, old)
        try:
            os.replace(new, destination)
        except OSError:
            if old.exists():
                os.replace(old, destination)
            raise
        shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(new, ignore_errors=True)


def install_pack(
    source_dir: str | Path,
    root: str | Path | None = None,
    *,
    rename_to: str | None = None,
    overwrite: bool = False,
) -> VoicePack:
    """Copy a voice pack from ``source_dir`` into ``root`` and load it.

    The destination folder name is ``rename_to`` if given, otherwise a slug
    derived from ``meta.name``. If a valid pack is already there and
    ``overwrite`` is False, :class:`FileExistsError` is raised; what a failed
    import left behind is replaced. If the source is not a valid pack,
    :class:`VoicePackError` is raised.
    """

    source_path = Path(source_dir)
    issues = validate_pack_dir(source_path)
    if issues:
        raise VoicePackError(
            f"source voice pack at {source_path} is invalid: {'; '.join(issues)}"
        )

    # Source is valid, so load_pack succeeds here and gives us meta.name.
    source_pack = load_pack(source_path)

    root_path = Path(root) if root is not None else default_voice_packs_root()
    root_path.mkdir(parents=True, exist_ok=True)

    if rename_to is not None:
        slug = rename_to or "voice-pack"
    else:
        slug = _install_slug(root_path, source_pack.meta)
    destination = root_path / slug

    if destination.exists() and not overwrite and not validate_pack_dir(destination):
        raise FileExistsError(
            f"voice pack destination already exists: {destination}"
        )

    with staged_folder(destination) as new:
        shutil.copytree(source_path, new, dirs_exist_ok=True)
    return load_pack(destination)


def base_model_requirements(meta: VoicePackMeta) -> list[str]:
    """Return the base models that must be present on the target machine.

    A voice pack ships the voice-specific layer (a LoRA adapter or a
    reference clip) but never the multi-gigabyte base TTS weights. Those
    are downloaded on first synthesis. This helper names what the pack
    leans on so an import flow can warn the operator before they discover
    a missing-model error mid-run. The list is human-readable, not a set
    of download URLs — it answers "what does this voice need to speak?".
    """

    requirements = ["Chatterbox multilingual base model"]
    lang = (meta.language or "").strip().lower()
    # Match Finnish (fi / fin / fi-FI / fi_FI) but not lookalike codes that
    # merely start with "fi" — e.g. "fil" (Filipino), "fij" (Fijian).
    if lang in ("fi", "fin") or lang.startswith("fi-") or lang.startswith("fi_"):
        requirements.append("Finnish Chatterbox finetune (chatterbox_fi)")
    return requirements


def export_pack(pack_dir: str | Path, out_path: str | Path | None = None) -> Path:
    """Bundle a voice pack directory into a portable ``.abvpack.zip`` archive.

    The pack is validated first; an invalid pack raises :class:`VoicePackError`
    so a half-written or wrong-typed folder never ships as if it were whole.
    Every file is stored under a top-level ``<slug>/`` directory inside the
    archive (slug = the pack folder's name) so extraction reproduces the
    original single-pack layout. ``out_path`` defaults to
    ``<slug>.abvpack.zip`` in the current working directory. Returns the path
    to the written archive.
    """

    pack_dir = Path(pack_dir)
    issues = validate_pack_dir(pack_dir)
    if issues:
        raise VoicePackError(
            f"cannot export invalid voice pack at {pack_dir}: {'; '.join(issues)}"
        )

    slug = pack_dir.name
    out_path = Path(out_path) if out_path is not None else Path(f"{slug}{PACK_ARCHIVE_SUFFIX}")
    # For a bare filename the parent is "." (already exists); for a nested
    # target we create the directory tree so the write doesn't fail.
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Sort for a deterministic archive layout (helps reproducible bytes and
    # makes the member order predictable in tests).
    # Listed before the archive exists: written into the pack's own folder, it
    # would otherwise pack itself without end.
    files = [
        p for p in sorted(pack_dir.rglob("*"))
        if p.is_file() and not (out_path.exists() and p.samefile(out_path))
    ]
    # Under a temporary name first: an export that fails must not cost the
    # archive that was made earlier.
    part = part_path(out_path)
    try:
        with zipfile.ZipFile(part, "w", compression=zipfile.ZIP_DEFLATED,
                             strict_timestamps=False) as zf:
            for file_path in files:
                arcname = Path(slug) / file_path.relative_to(pack_dir)
                zf.write(file_path, arcname.as_posix())
        move_into_place(part, out_path)
    finally:
        discard(part)
    return out_path


def _extract_with_times(zf: zipfile.ZipFile, dest_dir: Path) -> None:
    """Unpack, and give every file the time it has in the archive.

    The finished parts of a book are kept under names made from the voice,
    file times included. A pack imported again from the same archive must be
    the same voice, or an unfinished book would start over.
    """
    for info in zf.infolist():
        path = zf.extract(info, dest_dir)
        if info.is_dir():
            continue
        try:
            when = time.mktime((*info.date_time, 0, 0, -1))
            os.utime(path, (when, when))
        except (ValueError, OverflowError, OSError):
            pass  # no usable time in the archive


def _extract_pack_archive(zip_path: str | Path, dest_dir: str | Path) -> Path:
    """Extract a voice-pack zip into ``dest_dir`` and return the pack root.

    Guards against zip-slip: any member whose resolved path escapes
    ``dest_dir`` (via ``..`` segments or an absolute path) raises
    :class:`VoicePackError` before anything is written. Returns the
    directory inside the extraction that holds ``meta.yaml`` (the
    importable pack root); a pack never nests another, so the shallowest
    ``meta.yaml`` wins.
    """

    zip_path = Path(zip_path)
    dest_dir = Path(dest_dir)

    try:
        with zipfile.ZipFile(zip_path) as zf:
            for member in zf.namelist():
                # Reject absolute paths and parent-dir escapes before extracting.
                # As text only: asking Windows to resolve "//server/share/x"
                # connects to that server.
                parts = re.split(r"[/\\]", member)
                if not parts[0] or ".." in parts or ":" in member:
                    raise VoicePackError(
                        f"unsafe path in voice pack archive: {member!r}"
                    )
            _extract_with_times(zf, dest_dir)
    except (zipfile.BadZipFile, zlib.error, EOFError) as exc:
        raise VoicePackError(
            f"not a valid zip archive, or a damaged one: {zip_path}"
        ) from exc
    except (RuntimeError, NotImplementedError) as exc:
        # A password, or a compression method Python does not have.
        raise VoicePackError(f"cannot unpack {zip_path}: {exc}") from exc

    meta_files = sorted(dest_dir.rglob("meta.yaml"), key=lambda p: len(p.parts))
    if not meta_files:
        raise VoicePackError(f"voice pack archive has no meta.yaml: {zip_path}")
    # A well-formed archive holds exactly one pack. If two meta.yaml sit at
    # the same shallowest depth the source is ambiguous — refuse it rather
    # than silently install whichever the filesystem listed first.
    shallowest_depth = len(meta_files[0].parts)
    shallowest = [p for p in meta_files if len(p.parts) == shallowest_depth]
    if len(shallowest) > 1:
        raise VoicePackError(
            f"voice pack archive contains multiple packs "
            f"({len(shallowest)} meta.yaml at the same depth): {zip_path}"
        )
    return shallowest[0].parent


def install_pack_source(
    source: str | Path,
    root: str | Path | None = None,
    *,
    rename_to: str | None = None,
    overwrite: bool = False,
) -> VoicePack:
    """Install a voice pack from either a directory or a ``.zip`` archive.

    A directory source is installed directly via :func:`install_pack`. A
    zip source (``.abvpack.zip`` or any ``.zip``) is extracted to a
    temporary location with zip-slip protection, then the pack root inside
    it is installed. Keyword semantics match :func:`install_pack`.
    """

    source_path = Path(source)
    if source_path.is_dir():
        return install_pack(source_path, root, rename_to=rename_to, overwrite=overwrite)

    if not source_path.exists():
        raise VoicePackError(f"voice pack source not found: {source_path}")

    if source_path.suffix.lower() != ".zip":
        raise VoicePackError(
            "unsupported voice pack source (expected a directory or .zip): "
            f"{source_path}"
        )

    with tempfile.TemporaryDirectory(prefix="abvpack_import_") as tmp:
        pack_root = _extract_pack_archive(source_path, tmp)
        return install_pack(pack_root, root, rename_to=rename_to, overwrite=overwrite)
