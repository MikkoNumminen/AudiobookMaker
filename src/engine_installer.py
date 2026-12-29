"""In-app engine installation for AudiobookMaker.

Provides installer classes for each TTS engine that can be driven from
the GUI with progress callbacks. Replaces the old PowerShell/Inno Setup
post-install scripts with pure Python so everything runs inside the app
window — no console popups.

Each installer is idempotent: re-running after a partial install resumes
from where it left off.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

from src.system_checks import (
    check_disk_space,
    detect_compute_capabilities,
    detect_gpu,
    find_python311,
)
from src.torch_builds import TorchBuild, select_torch_build

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Shared constants
# ---------------------------------------------------------------------------

PYTHON_VERSION = "3.11.9"

# POSIX venvs nest site-packages under lib/python<major>.<minor>/. Derive the
# interpreter dir from PYTHON_VERSION (the single source of truth) so the
# install's source-patch paths and the pin-verification path can never desync
# on a future Python bump — a desync would make Repair silently no-op forever.
_VENV_POSIX_SITE = "python" + ".".join(PYTHON_VERSION.split(".")[:2])


def _chatterbox_pkg_file(venv_path: Path, *relative_parts: str) -> Optional[Path]:
    """Locate ``chatterbox/<relative_parts>`` inside an installed venv.

    Covers the Windows (``Lib/site-packages``) and POSIX
    (``lib/python3.X/site-packages``) layouts the in-app installer produces,
    with the POSIX interpreter dir derived from :data:`PYTHON_VERSION`.
    Returns the first existing match, or ``None`` (caller treats that as
    "can't verify / nothing to patch"). Used by both the install-time source
    patches and the runtime pin check so they always resolve the same file.
    """
    bases = [
        venv_path / "Lib" / "site-packages",
        venv_path / "lib" / _VENV_POSIX_SITE / "site-packages",
    ]
    for base in bases:
        candidate = base.joinpath("chatterbox", *relative_parts)
        if candidate.is_file():
            return candidate
    return None
PYTHON_INSTALLER_URL = (
    f"https://www.python.org/ftp/python/{PYTHON_VERSION}/"
    f"python-{PYTHON_VERSION}-amd64.exe"
)
PYTHON_INSTALLER_SIZE_MB = 25

# The torch build is not a single pin: it depends on the GPU. See the table
# in src/torch_builds.py, used through ChatterboxInstaller._select_torch_build.

# Pinned dependency chain for the Chatterbox engine venv. This MUST stay
# identical to installer/requirements-chatterbox.txt and the matching list
# in installer/post_install_chatterbox.py — tests/test_chatterbox_requirements.py
# enforces parity so the two install paths can never drift apart again.
#
# Every entry is pinned on purpose: a floating transformers (or any other
# link in this chain) is what produced the silent "Could not import module
# 'LlamaModel'" engine-load failures. See the requirements file's header for
# the full rationale and bump policy. torch / torchaudio install separately
# from the wheel index of the build picked for the GPU (src/torch_builds.py)
# so chatterbox-tts's resolver does not pull the CPU wheel — keep them out of
# this list.
PIP_PACKAGES_MAIN = [
    "chatterbox-tts==0.1.7",
    # The load-bearing chain (the LlamaModel failure lives here).
    "transformers==5.2.0",
    "tokenizers==0.22.2",
    # chatterbox-tts direct dependencies that otherwise float.
    "numpy==1.26.4",
    "diffusers==0.29.0",
    "librosa==0.11.0",
    "conformer==0.3.2",
    "s3tokenizer==0.3.0",
    "omegaconf==2.3.0",
    "resemble-perth==1.0.1",
    "pykakasi==2.3.0",
    "pyloudnorm==0.2.0",
    "safetensors==0.5.3",
    "huggingface_hub==1.10.1",
    # Built on every tokenizer load; see requirements-chatterbox.txt.
    "spacy-pkuseg==1.0.1",
    # Runner companions.
    "silero-vad==6.2.1",
    "pydub==0.25.1",
    "num2words==0.5.14",
    "PyMuPDF==1.27.2.2",
    # Voice-pack LoRA training (scripts/voice_pack_train.py). Adds ~6 MB
    # on top of the ~5 GB Chatterbox stack; listed here so training does
    # not fail with NotImplementedError on a fresh install.
    "peft==0.19.1",
    "accelerate==1.13.0",
]

# (repo_id, allow_patterns, revision). The revision is an immutable commit
# SHA so the prefetch resolves the same model files every install — an
# upstream rename/move/force-push can't silently change what we cache. The
# Finnish SHA matches FINNISH_REVISION in the synthesis runner so the prefetch
# populates exactly the revision the runner later requests.
HF_REPOS = [
    (
        "ResembleAI/chatterbox",
        # What ChatterboxMultilingualTTS.from_pretrained asks for. The other
        # model variants in the repository are 8 GB that nothing here reads.
        [
            "ve.pt",
            "t3_mtl23ls_v2.safetensors",
            "s3gen.pt",
            "grapheme_mtl_merged_expanded_v1.json",
            "conds.pt",
            "Cangjie5_TC.json",
        ],
        "ef85ce7bef2f3f1a74d0d837d379d2fcb68203cd",
    ),
    (
        "Finnish-NLP/Chatterbox-Finnish",
        [
            "models/best_finnish_multilingual_cp986.safetensors",
            "samples/reference_finnish.wav",
        ],
        "d15775e1788055e67f49dfc6da402021e51bd0f0",
    ),
]

# The ResembleAI/chatterbox base model is loaded by the library's
# ChatterboxMultilingualTTS.from_pretrained, which hardcodes revision="main".
# We can't pass a revision through that call, so the install step patches the
# library source to pin it to this SHA (matching the prefetch revision in
# HF_REPOS). MUST equal the ResembleAI/chatterbox revision above.
CHATTERBOX_BASE_REVISION = "ef85ce7bef2f3f1a74d0d837d379d2fcb68203cd"

DEFAULT_VENV_PATH = Path(r"C:\AudiobookMaker\.venv-chatterbox")

INSTALL_STEPS = 6  # of the Chatterbox install, as shown in its progress

# The synthesis runner script, resolved the same way the GUI resolves it
# (repo root in dev, the _internal bundle dir in a frozen app). The smoke
# test probes THROUGH this script (--selftest) so install verification and
# real synthesis share one code path.
RUNNER_SCRIPT_PATH = (
    Path(__file__).resolve().parent.parent
    / "scripts" / "generate_chatterbox_audiobook.py"
)

# Sentinel written inside the engine venv while an install or repair is in
# progress, and removed only after the post-install smoke test passes. A venv
# that has its python.exe but still carries this marker is INCOMPLETE — an
# install still running, or one interrupted/corrupted (e.g. a Convert was
# launched against the half-built venv and pip could not finish overwriting
# files the synth subprocess had locked). Treating such a venv as "not
# installed" stops the engine from looking usable before it actually is.
# Installs built before this marker existed never carry it, so they keep
# reading as installed — the check is backward-compatible.
INSTALL_INCOMPLETE_MARKER = ".install-incomplete"


def is_install_incomplete(venv_python) -> bool:
    """True if the venv that owns ``venv_python`` carries the incomplete marker.

    ``venv_python`` is the interpreter path (``<venv>/Scripts/python.exe`` or
    ``<venv>/bin/python``); the marker lives at the venv root. Used by the
    Chatterbox engine's ``check_status`` to refuse a venv that is mid-install
    or was interrupted.
    """
    try:
        venv_root = Path(venv_python).resolve(strict=False).parent.parent
        return (venv_root / INSTALL_INCOMPLETE_MARKER).exists()
    except (OSError, ValueError):
        return False


def is_base_revision_pinned(venv_python) -> bool:
    """False only when the venv's chatterbox library still carries the
    unpatched ``revision="main"`` for the base-model download.

    The install pins ``ChatterboxMultilingualTTS.from_pretrained``'s hardcoded
    ``revision="main"`` to a validated SHA (see
    :meth:`ChatterboxInstaller._pin_base_model_revision`). If that patch step
    never ran — an interrupted install, or a graceful skip that still let the
    install complete and clear its marker — synthesis re-downloads the floating
    ``main`` weights: multi-GB, the wrong (unvalidated) revision, and silent.
    This lets :meth:`ChatterboxEngine.check_status` surface it as "needs
    repair" instead of letting a Convert quietly pull the wrong model.

    Conservative: returns ``True`` (pinned / OK) whenever the library source
    can't be read, so a working engine is never wrongly blocked — only a
    positive ``revision="main"`` sighting reports unpinned. Cheap (one file
    read), matching ``check_status``'s "no heavy imports" contract.

    Reads the standard ``site-packages`` layout the in-app installer produces
    (a normal ``pip install`` of ``chatterbox-tts`` into the venv). A dev
    editable install puts the source outside the venv where this can't reach
    it, so it conservatively reads as pinned there — the runner's ``--selftest``
    (which follows the actual import) is the stricter check for that case.
    """
    try:
        venv_root = Path(venv_python).resolve(strict=False).parent.parent
    except (OSError, ValueError):
        return True
    path = _chatterbox_pkg_file(venv_root, "mtl_tts.py")
    if path is None:
        return True
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        # ValueError covers UnicodeDecodeError (a corrupt/non-UTF-8 source) —
        # an unreadable file must honour the conservative "treat as pinned"
        # contract, not crash check_status with an unhandled decode error.
        return True
    return 'revision="main"' not in source


# Smoke-test error substrings that mean missing/broken PACKAGES — the failure a
# clean rebuild can actually fix. Anything else (e.g. a CUDA-runtime error from
# torch.zeros(1).cuda() on a machine whose driver is down) is environmental, so
# a repair does NOT escalate to a ~30-min rebuild that would re-fail the same way.
_CORRUPTION_SMOKE_SIGNATURES = (
    "importerror",
    "modulenotfounderror",
    "no module named",
    "dll load failed",
    "cannot import",
    "failed to import",
    # Windows: a missing/half-written dependency DLL (e.g. torch's fbgemm.dll)
    # surfaces as OSError [WinError 126/127] "Error loading ..." rather than an
    # ImportError — still a corruption a clean rebuild fixes. A CUDA-availability
    # failure reads differently ("Found no NVIDIA driver" / "CUDA error"), so
    # these don't re-introduce the wasted-rebuild-on-CUDA-down case.
    "winerror 126",
    "winerror 127",
    "error loading",
    # A CPU-only torch wheel (wrong BUILD, not missing hardware) reports this —
    # e.g. after a bad force-reinstall clobbered the CUDA wheel. A clean
    # rebuild reinstalls the CUDA wheel picked for the GPU and fixes it.
    # Distinct from a
    # genuine "Found no NVIDIA driver" / "CUDA error", which a rebuild can't fix
    # and which therefore is NOT in this list.
    "torch not compiled with cuda enabled",
    # Files cut short or filled with zeros by a crash or a power cut.
    "null bytes",
    "syntaxerror",
)


def _smoke_error_looks_like_corruption(err) -> bool:
    """True when a smoke-test error looks like broken packages (rebuild fixes it)
    rather than an environmental problem like CUDA being unavailable."""
    low = (err or "").lower()
    return any(sig in low for sig in _CORRUPTION_SMOKE_SIGNATURES)


# Upper bound on the smoke-test subprocess. Long enough to cover a cold
# torch import on a slow machine; short enough that a hung process does
# not freeze the install dialog indefinitely.
_SMOKE_TEST_TIMEOUT_S = 120


def _allowed_venv_roots() -> list[Path]:
    """Directories under which a Chatterbox venv is allowed to live.

    A venv_path that resolves outside every one of these roots is rejected
    before it gets passed to ``subprocess.run(... -m venv ...)`` — otherwise
    a malicious or corrupt config value ("../../Windows/System32") would
    drop a Python environment anywhere on disk.

    The roots cover the three legitimate locations:

    * The canonical install root ``C:\\AudiobookMaker\\`` (Inno Setup default
      and ``DEFAULT_VENV_PATH`` parent).
    * The repo / app root — ``.venv-chatterbox`` next to a dev checkout or
      next to the frozen executable.
    * ``%LOCALAPPDATA%`` — future fallback when the install root is
      read-only.
    """
    roots: list[Path] = []

    # 1. DEFAULT_VENV_PATH's parent: C:\AudiobookMaker\
    roots.append(DEFAULT_VENV_PATH.parent.resolve(strict=False))

    # 2. Dev / frozen app root. In dev the engine_installer module lives in
    #    <repo>/src/, so repo root is two parents up. In frozen mode the
    #    resolved root is where the .exe lives.
    try:
        roots.append(Path(__file__).resolve().parent.parent)
    except (OSError, ValueError):
        pass

    # 3. LOCALAPPDATA (Windows per-user root).
    localappdata = os.environ.get("LOCALAPPDATA")
    if localappdata:
        try:
            roots.append(Path(localappdata).resolve(strict=False))
        except (OSError, ValueError):
            pass

    # 4. The OS temp dir — pytest's tmp_path lives here. Valid in tests
    #    only, but the cost of allowing it is zero in production because
    #    no real config points a venv at TEMP. TEMP/TMP cover Windows;
    #    TMPDIR covers macOS/Linux, where the Mac dev loop runs this
    #    same suite.
    for var in ("TEMP", "TMP", "TMPDIR"):
        tmp = os.environ.get(var)
        if tmp:
            try:
                roots.append(Path(tmp).resolve(strict=False))
            except (OSError, ValueError):
                pass

    return roots


def _canonicalize_venv_path(venv_path: Path) -> Path:
    """Resolve ``venv_path`` and verify it sits under an allowed root.

    Raises ``ValueError`` on a path-traversal or a path that escapes every
    allowed root. The resolved Path is returned so every downstream caller
    (mkdir, subprocess.run ``-m venv``) operates on the canonical form and
    cannot be fooled by symlinks or ``..`` segments sneaking through.
    """
    resolved = Path(venv_path).resolve(strict=False)
    roots = _allowed_venv_roots()
    for root in roots:
        try:
            resolved.relative_to(root)
        except ValueError:
            continue
        return resolved
    raise ValueError(
        f"venv_path {venv_path!r} (resolved to {resolved}) is outside every "
        f"allowed root: {[str(r) for r in roots]}"
    )


# ---------------------------------------------------------------------------
# User-facing strings (bilingual)
# ---------------------------------------------------------------------------

_STRINGS = {
    "fi": {
        "disk_under_200mb": "Levytilaa alle 200 MB",
        "no_nvidia_gpu": "NVIDIA-näytönohjainta ei löytynyt",
        "low_vram": "Näytönohjaimessa vain {vram} MB muistia (suositus 8 GB+)",
        "low_disk": "Levytilaa vain {free} GB (tarvitaan vähintään {need} GB)",
        "python_install_failed": "Python-asennus epäonnistui (koodi {code})",
        "venv_create_failed": "Ympäristön luonti epäonnistui: {err}",
        "torch_install_failed": "torch-asennus epäonnistui",
        "torch_build_gpu": "Näytönohjaimelle valitaan torch {build}.",
        "torch_build_cpu_no_match": (
            "Mikään tämän version asentamista torch-versioista ei tue tätä "
            "näytönohjainta (laskentakyky {caps}), joten asennetaan "
            "CPU-versio {build}. "
            "Muunnos toimii, mutta on paljon hitaampi."
        ),
        "torch_build_cpu_no_gpu": (
            "NVIDIA-näytönohjainta ei löytynyt, joten asennetaan CPU-versio "
            "{build}. Muunnos toimii, mutta on paljon hitaampi."
        ),
        "chatterbox_install_failed": "chatterbox-asennus epäonnistui",
        "downloading": "Ladataan {name}",
        "ready": "Valmis",
        "piper_step": "Ladataan Piper Harri -ääni",
        "piper_done": "Piper-ääni asennettu.",
        "step_python": "Varmistetaan Python 3.11",
        "step_venv": "Luodaan Python-ympäristö",
        "step_torch": "Asennetaan torch + CUDA",
        "step_packages": "Asennetaan torch + chatterbox-tts",
        "step_models": "Ladataan AI-mallit",
        "step_patch": "Sovelletaan korjaukset",
        "step_check": "Tarkistetaan asennus",
        "step_rebuild": "Rakennetaan ympäristö uudelleen",
        "step_broken": "Asennus ei toimi",
        "step_pip": "Päivitetään pip",
        "step_torch_build": "Asennetaan torch {build}",
        "step_chatterbox_deps": "Asennetaan chatterbox + riippuvuudet",
        "step_chatterbox": "Asennetaan chatterbox",
        "step_python_found": "Python 3.11 löytyi",
        "step_python_download": "Ladataan Python 3.11",
        "step_python_install": "Asennetaan Python 3.11",
        "step_venv_found": "Python-ympäristö löytyi",
        "msg_target": "Kohde: {path}",
        "msg_path": "Polku: {path}",
        "msg_reusing": "Käytetään olemassa olevaa: {path}",
        "msg_takes_long": "Tämä voi kestää 15-30 minuuttia...",
        "msg_models": "Ladataan ~5 GB mallitiedostoja...",
        "msg_patch": "Korjataan suomen kielen gemination...",
        "msg_loading": "Yritetään ladata torch ja Chatterbox...",
        "msg_rebuild": "Korjaus ei riittänyt, joten ympäristö asennetaan alusta.",
        "msg_check_failed": "Asennus valmistui, mutta tarkistus epäonnistui. Lähetä alla oleva virhe kehittäjälle.",
        "chatterbox_done": "Chatterbox (Isoäiti + Grandmom) asennettu ja toimii.",
        "msg_python_download": "Ladataan python.org:sta (~{mb} MB)...",
        "msg_python_install": "Hiljainen asennus käynnissä...",
        "python_missing": "Python 3.11 ei löytynyt. Asenna se manuaalisesti.",
        "python_missing_after": "Python 3.11 ei löytynyt asennuksen jälkeen",
        "venv_python_missing": "Ympäristön python ei löytynyt: {path}",
        "models_failed": "Mallien lataus epäonnistui. Tarkista internet-yhteys.",
        "no_internet": "Internet-yhteyttä ei ole ({error}). Asennettuun moottoriin ei koskettu. Yritä uudelleen, kun yhteys toimii.",
        "patch_skipped": "Korjaus ohitettu",
        "patch_present": "Korjaus jo sovellettu",
        "patch_done": "Korjaus sovellettu",
        "msg_patch_missing": "alignment_stream_analyzer.py ei löytynyt",
        "msg_patch_present": "Gemination-korjaus on jo paikallaan.",
        "msg_patch_upstream": "Lähdekoodia on muutettu upstreamissa.",
        "msg_patch_done": "Gemination-korjaus asennettu.",
    },
    "en": {
        "disk_under_200mb": "Less than 200 MB of disk space",
        "no_nvidia_gpu": "No NVIDIA graphics card found",
        "low_vram": "Graphics card has only {vram} MB of memory (8 GB+ recommended)",
        "low_disk": "Only {free} GB of disk space (at least {need} GB required)",
        "python_install_failed": "Python install failed (code {code})",
        "venv_create_failed": "Virtualenv creation failed: {err}",
        "torch_install_failed": "torch install failed",
        "torch_build_gpu": "Choosing torch {build} for this graphics card.",
        "torch_build_cpu_no_match": (
            "None of the torch builds this version installs supports this "
            "graphics card (compute capability {caps}), so the CPU build "
            "{build} is installed. Conversion works, but much more slowly."
        ),
        "torch_build_cpu_no_gpu": (
            "No NVIDIA graphics card found, so the CPU build {build} is "
            "installed. Conversion works, but much more slowly."
        ),
        "chatterbox_install_failed": "chatterbox install failed",
        "downloading": "Downloading {name}",
        "ready": "Done",
        "piper_step": "Downloading the Piper voice Harri",
        "piper_done": "Piper voice installed.",
        "step_python": "Checking Python 3.11",
        "step_venv": "Creating the Python environment",
        "step_torch": "Installing torch + CUDA",
        "step_packages": "Installing torch + chatterbox-tts",
        "step_models": "Downloading the AI models",
        "step_patch": "Applying fixes",
        "step_check": "Checking the install",
        "step_rebuild": "Rebuilding the environment",
        "step_broken": "The install does not work",
        "step_pip": "Updating pip",
        "step_torch_build": "Installing torch {build}",
        "step_chatterbox_deps": "Installing chatterbox + dependencies",
        "step_chatterbox": "Installing chatterbox",
        "step_python_found": "Python 3.11 found",
        "step_python_download": "Downloading Python 3.11",
        "step_python_install": "Installing Python 3.11",
        "step_venv_found": "Python environment found",
        "msg_target": "Folder: {path}",
        "msg_path": "Path: {path}",
        "msg_reusing": "Using the existing one: {path}",
        "msg_takes_long": "This can take 15-30 minutes...",
        "msg_models": "Downloading ~5 GB of model files...",
        "msg_patch": "Fixing long Finnish consonants...",
        "msg_loading": "Trying to load torch and Chatterbox...",
        "msg_rebuild": "The repair was not enough, so the environment is installed from scratch.",
        "msg_check_failed": "The install finished, but the check failed. Send the error below to the developer.",
        "chatterbox_done": "Chatterbox (Isoäiti + Grandmom) is installed and works.",
        "msg_python_download": "Downloading from python.org (~{mb} MB)...",
        "msg_python_install": "Installing in the background...",
        "python_missing": "Python 3.11 was not found. Install it yourself.",
        "python_missing_after": "Python 3.11 was not found after installing it",
        "venv_python_missing": "The environment's python was not found: {path}",
        "models_failed": "Downloading the models failed. Check the internet connection.",
        "no_internet": "There is no internet connection ({error}). The installed engine was not touched. Try again when the connection works.",
        "patch_skipped": "Fix skipped",
        "patch_present": "Fix already applied",
        "patch_done": "Fix applied",
        "msg_patch_missing": "alignment_stream_analyzer.py was not found",
        "msg_patch_present": "The long consonant fix is already there.",
        "msg_patch_upstream": "The source code has changed upstream.",
        "msg_patch_done": "The long consonant fix was installed.",
    },
}


def _s(key: str, ui_lang: str = "fi", **fmt) -> str:
    """Look up a user-facing string. Falls back to Finnish on unknown language."""
    table = _STRINGS.get(ui_lang, _STRINGS["fi"])
    text = table.get(key, _STRINGS["fi"][key])
    if fmt:
        return text.format(**fmt)
    return text


# ---------------------------------------------------------------------------
# Progress reporting
# ---------------------------------------------------------------------------


@dataclass
class InstallStep:
    """Description of one install step for display."""

    name: str
    label: str
    estimated_size_mb: int = 0
    estimated_minutes: int = 0


@dataclass
class InstallProgress:
    """Progress event pushed to the GUI queue during install."""

    step: int = 0
    total_steps: int = 0
    step_label: str = ""
    bytes_done: int = 0
    bytes_total: int = 0
    percent: float = 0.0
    message: str = ""
    error: str = ""
    done: bool = False


ProgressCallback = Callable[[InstallProgress], None]


# ---------------------------------------------------------------------------
# Base class
# ---------------------------------------------------------------------------


class EngineInstaller(ABC):
    """Abstract base for engine installers."""

    engine_id: str = ""
    display_name: str = ""

    # UI language for user-facing error strings. Callers may override this
    # (e.g. the engine dialog sets it from the app config) before invoking
    # check_prerequisites() or install().
    ui_lang: str = "fi"

    def _t(self, key: str, **fmt) -> str:
        return _s(key, self.ui_lang, **fmt)

    @abstractmethod
    def check_prerequisites(self, ui_lang: str = "fi") -> list[str]:
        """Return list of unmet prerequisites (empty = all OK)."""

    @abstractmethod
    def get_steps(self) -> list[InstallStep]:
        """Return the planned install steps for display."""

    def installed_files(self) -> Iterable[Path]:
        """The files the engine takes up on disk, for the size shown."""
        return ()

    @abstractmethod
    def install(
        self,
        progress_cb: ProgressCallback,
        cancel_event: threading.Event,
    ) -> None:
        """Run the full install. Call from a background thread.

        Must push InstallProgress events via progress_cb. Must check
        cancel_event between steps and abort cleanly if set.
        """

    def force_reinstall(
        self,
        progress_cb: ProgressCallback,
        cancel_event: threading.Event,
    ) -> None:
        """Reinstall the engine to repair a broken/partial install.

        Default is a plain reinstall — adequate for engines whose assets are
        self-contained. Engines whose pip dependency tree can drift (e.g.
        Chatterbox, where a too-new transformers breaks model loading)
        override this to force the pinned versions back into place.
        """
        self.install(progress_cb, cancel_event)

    def has_leftovers(self) -> bool:
        """True when an unfinished install takes up space that remove() frees."""
        return False

    def models_size(self) -> int:
        """Bytes of model files that remove() leaves on the disk."""
        return 0

    def remove_models(self) -> None:
        """Delete the files that :meth:`models_size` counts."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _download_file(
    url: str,
    dest: Path,
    progress_cb: Optional[ProgressCallback] = None,
    step: int = 0,
    total_steps: int = 1,
    step_label: str = "",
    cancel_event: Optional[threading.Event] = None,
) -> None:
    """Download a file with progress reporting."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")

    try:
        # Context manager guarantees the HTTP response handle is closed on
        # exception or cancellation, not just on the happy path. Without this
        # a cancelled download leaks the underlying socket until GC runs.
        with urllib.request.urlopen(url, timeout=30) as response:
            total_bytes = int(response.headers.get("Content-Length", 0))
            downloaded = 0
            chunk_size = 256 * 1024  # 256 KB

            with open(tmp, "wb") as f:
                while True:
                    if cancel_event and cancel_event.is_set():
                        raise InterruptedError("Cancelled")
                    chunk = response.read(chunk_size)
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb:
                        progress_cb(
                            InstallProgress(
                                step=step,
                                total_steps=total_steps,
                                step_label=step_label,
                                bytes_done=downloaded,
                                bytes_total=total_bytes,
                                percent=(downloaded / total_bytes * 100)
                                if total_bytes
                                else 0,
                                message=f"{downloaded // (1024 * 1024)}"
                                f" / {total_bytes // (1024 * 1024)} MB",
                            )
                        )

        if total_bytes and downloaded != total_bytes:
            # A server that closes early raises nothing by itself.
            raise RuntimeError(
                f"The download of {dest.name} stopped at {downloaded} of "
                f"{total_bytes} bytes. Try again.")
        os.replace(tmp, dest)

    except InterruptedError:
        if tmp.exists():
            tmp.unlink()
        raise
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise


# No console window for pip and Python started from the windowed app.
_NO_WINDOW = (
    {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
)


def _why(output: str) -> str:
    """The end of a failed command's output, to put under its error."""
    lines = [line for line in (output or "").splitlines() if line.strip()]
    return "\n\n" + "\n".join(lines[-12:]) if lines else ""


def _stop_process(proc: subprocess.Popen) -> None:
    """End a child process, by force if it does not go by itself."""
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def _run_subprocess(
    cmd: list[str],
    progress_cb: Optional[ProgressCallback] = None,
    step: int = 0,
    total_steps: int = 1,
    step_label: str = "",
    cancel_event: Optional[threading.Event] = None,
    env: Optional[dict] = None,
) -> subprocess.CompletedProcess:
    """Run a subprocess and stream its output to progress_cb.

    Raises ``InterruptedError`` within a second of ``cancel_event``, also
    while the child is silent. There is no time limit: pip prints nothing
    while it downloads gigabytes, and a slow line is not a hung one.
    """
    # Every caller runs the venv python (pip, the model prefetch), so it gets
    # the environment synthesis gets: nothing that points it at another
    # Python's packages, and UTF-8 output (pip prints install paths).
    from src.launcher_bridge import isolated_python_env

    merged_env = {**isolated_python_env(), **(env or {})}
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=merged_env,
        **_NO_WINDOW,
    )

    finished = threading.Event()

    def stop_when_cancelled() -> None:
        while not finished.is_set():
            if cancel_event.wait(0.2):
                _stop_process(proc)
                return

    if cancel_event is not None:
        threading.Thread(
            target=stop_when_cancelled, daemon=True, name="install-cancel",
        ).start()

    output_lines: list[str] = []
    # Wrap the stdout iteration in try/finally: if the progress_cb
    # raises, the pipe still gets closed. Without this the read end would
    # linger until GC and the child could block on a full PIPE buffer.
    try:
        for line in proc.stdout:  # type: ignore[union-attr]
            line = line.rstrip()
            output_lines.append(line)
            if progress_cb:
                progress_cb(
                    InstallProgress(
                        step=step,
                        total_steps=total_steps,
                        step_label=step_label,
                        message=line,
                    )
                )
            if cancel_event and cancel_event.is_set():
                _stop_process(proc)
                break

        proc.wait()
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("Cancelled")
    except BaseException:
        # Without a console of its own the child never sees Ctrl-C.
        _stop_process(proc)
        raise
    finally:
        finished.set()
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
    result = subprocess.CompletedProcess(
        cmd, proc.returncode, "\n".join(output_lines), ""
    )
    return result


# ---------------------------------------------------------------------------
# Piper installer
# ---------------------------------------------------------------------------


PIPER_VOICE_FILES = [
    "fi_FI-harri-medium.onnx",
    "fi_FI-harri-medium.onnx.json",
]
PIPER_VOICE_BASE_URL = (
    # Pinned to an immutable commit SHA (was floating `main`): an upstream
    # reorg of the voice tree can no longer change what this downloads.
    "https://huggingface.co/rhasspy/piper-voices/resolve/"
    "b710b0ba0740da88dc36e1ab8fa6b310d43a3a48/"
    "fi/fi_FI/harri/medium/"
)


class PiperInstaller(EngineInstaller):
    """Downloads Piper Finnish voice files (~60 MB)."""

    engine_id = "piper"
    display_name = "Piper (offline)"

    def __init__(self) -> None:
        # The folder the engine reads, not one of our own.
        from src.tts_piper import _cache_dir
        self._voice_dir = _cache_dir()

    def check_prerequisites(self, ui_lang: str = "fi") -> list[str]:
        issues = []
        disk = check_disk_space(str(Path.home()))
        if disk.free_gb < 0.2:
            issues.append(_s("disk_under_200mb", ui_lang))
        return issues

    def get_steps(self) -> list[InstallStep]:
        return [
            InstallStep(
                name="download_voice",
                label=self._t("piper_step"),
                estimated_size_mb=60,
                estimated_minutes=2,
            )
        ]

    def is_installed(self) -> bool:
        return all(
            (self._voice_dir / f).exists() for f in PIPER_VOICE_FILES
        )

    def installed_files(self) -> Iterable[Path]:
        return [self._voice_dir / name for name in PIPER_VOICE_FILES]

    def remove(self) -> bool:
        """Delete the installed voice files. Returns True if anything was removed."""
        removed = False
        for name in PIPER_VOICE_FILES:  # other voices share the folder
            path = self._voice_dir / name
            if path.exists():
                path.unlink()
                removed = True
        return removed

    def force_reinstall(
        self,
        progress_cb: ProgressCallback,
        cancel_event: threading.Event,
    ) -> None:
        """Download the voice again. A good file stays until the new one is
        complete, so a repair without a connection changes nothing."""
        self.install(progress_cb, cancel_event, force=True)

    def install(
        self,
        progress_cb: ProgressCallback,
        cancel_event: threading.Event,
        force: bool = False,
    ) -> None:
        total = 1
        step = 1

        for i, filename in enumerate(PIPER_VOICE_FILES):
            dest = self._voice_dir / filename
            if dest.exists() and not force:
                continue

            url = PIPER_VOICE_BASE_URL + filename
            label = self._t("downloading", name=filename)
            progress_cb(
                InstallProgress(
                    step=step,
                    total_steps=total,
                    step_label=label,
                    message=f"{label}...",
                )
            )
            _download_file(
                url,
                dest,
                progress_cb=progress_cb,
                step=step,
                total_steps=total,
                step_label=label,
                cancel_event=cancel_event,
            )

        progress_cb(
            InstallProgress(
                step=step,
                total_steps=total,
                step_label=self._t("ready"),
                done=True,
                message=self._t("piper_done"),
            )
        )


# ---------------------------------------------------------------------------
# Chatterbox installer
# ---------------------------------------------------------------------------


def _hf_cache_dir() -> Path:
    """Where huggingface_hub keeps its downloads, for every program."""
    if folder := os.environ.get("HF_HUB_CACHE"):
        return Path(folder)
    home = os.environ.get("HF_HOME") or Path.home() / ".cache" / "huggingface"
    return Path(home) / "hub"


def _model_snapshots() -> list[tuple[Path, list[str]]]:
    """The folder of each pinned model revision, and the files we need in it."""
    return [
        (_hf_cache_dir() / f"models--{repo.replace('/', '--')}" / "snapshots" / sha,
         files)
        for repo, files, sha in HF_REPOS
    ]


def _delete_snapshot(snapshot: Path) -> None:
    """Delete one revision of a model, and what only that revision uses."""
    repo = snapshot.parent.parent
    others = [p for p in snapshot.parent.iterdir() if p != snapshot]
    if not others:
        shutil.rmtree(repo)
        return
    # The files are links to blobs/, or on Windows as a rule the files themselves.
    def blobs(folder: Path) -> set[Path]:
        return {p.resolve() for p in folder.rglob("*") if p.is_symlink()}

    unused = blobs(snapshot).difference(*map(blobs, others))
    shutil.rmtree(snapshot)
    for blob in unused:
        if blob.parent == (repo / "blobs").resolve():
            blob.unlink(missing_ok=True)
    for ref in (repo / "refs").rglob("*"):
        if ref.is_file() and ref.read_text().strip() == snapshot.name:
            ref.unlink()


def _delete_venv(root: Path) -> None:
    """Delete an environment so that half of one never looks usable.

    Its Python goes first. Windows refuses that while the engine runs, and
    then nothing has changed. When a file in use stops the deletion later, an
    environment without a Python counts as not installed.
    """
    for python in (root / "Scripts" / "python.exe", root / "bin" / "python"):
        python.unlink(missing_ok=True)
    shutil.rmtree(root)


def _checkout_venv() -> Optional[Path]:
    """The engine folder a source checkout uses, or None.

    Convert takes the environment ``resolve_chatterbox_python`` finds. In a
    checkout that can be another one than the installed app's, and repairing
    that one would not help. The installed app has a single managed folder.
    """
    if getattr(sys, "frozen", False):
        return None
    from src.launcher_bridge import resolve_chatterbox_python

    python = resolve_chatterbox_python()
    root = Path(python).parent.parent if python is not None else None
    return root if root is not None and (root / "pyvenv.cfg").is_file() else None


class ChatterboxInstaller(EngineInstaller):
    """Installs Chatterbox-Finnish: Python 3.11 + venv + torch + models + patch."""

    engine_id = "chatterbox_grandmom"
    # Single Chatterbox install handles BOTH the Finnish Isoäiti voice
    # (T3 finetune) and the English Grandmom voice (base multilingual
    # model + bundled reference clip). Same persona, two pipelines —
    # see memory/project_isoaiti_finnish_grandmom.md. Label reflects
    # that the install covers both languages so users do not look for
    # a separate "Chatterbox English" entry. The canonical engine id
    # was renamed from ``chatterbox_fi`` to ``chatterbox_grandmom`` on
    # 2026-05-17 because the ``_fi`` suffix misled users into thinking
    # the engine was Finnish-only — the alias in tts_chatterbox_bridge.py
    # keeps the old id working for back-compat.
    display_name = "Chatterbox (Isoäiti + Grandmom)"

    def __init__(self, venv_path: Optional[Path] = None) -> None:
        # Canonicalize before storing: every downstream use — mkdir,
        # subprocess.run for `python -m venv`, is_installed() — operates
        # on the resolved path. A traversal value ("C:/AudiobookMaker/
        # ../Windows/System32/foo") now fails fast at construction
        # instead of causing subprocess.run to write outside the intended
        # install root.
        self._venv_path = (
            _checkout_venv() if venv_path is None else None
        ) or _canonicalize_venv_path(venv_path or DEFAULT_VENV_PATH)
        self._kept_venv = False

    @property
    def _venv_python(self) -> Path:
        if sys.platform == "win32":
            return self._venv_path / "Scripts" / "python.exe"
        return self._venv_path / "bin" / "python"

    @property
    def _install_marker(self) -> Path:
        """In-progress/incomplete sentinel inside the venv (see module docstring)."""
        return self._venv_path / INSTALL_INCOMPLETE_MARKER

    def _mark_incomplete(self) -> None:
        """Mark the venv as not-yet-usable (best-effort)."""
        try:
            self._venv_path.mkdir(parents=True, exist_ok=True)
            self._install_marker.write_text("installing\n", encoding="utf-8")
        except OSError:
            pass

    def _clear_incomplete(self) -> None:
        """Clear the incomplete marker once the install is verified."""
        try:
            self._install_marker.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

    def check_prerequisites(self, ui_lang: str = "fi") -> list[str]:
        issues = []
        gpu = detect_gpu()
        if not gpu.has_nvidia:
            issues.append(_s("no_nvidia_gpu", ui_lang))
        elif 0 < gpu.vram_mb < 6000:  # 0 = could not be read
            issues.append(_s("low_vram", ui_lang, vram=gpu.vram_mb))
        disk = check_disk_space(str(self._venv_path.parent))
        # The packages take about 7 GB with their downloads, the models 5 GB.
        # An environment that exists is reused, but torch is unpacked again.
        if all((folder / name).exists()
               for folder, names in _model_snapshots() for name in names):
            need = 8
        else:
            need = 12 if self._venv_python.exists() else 16
        if disk.free_gb < need:
            issues.append(_s("low_disk", ui_lang, free=disk.free_gb, need=need))
        return issues

    def get_steps(self) -> list[InstallStep]:
        return [
            InstallStep("python311", self._t("step_python"), 25, 3),
            InstallStep("venv", self._t("step_venv"), 0, 1),
            InstallStep("torch", self._t("step_torch"), 5000, 20),
            InstallStep("models", self._t("step_models"), 5000, 20),
            InstallStep("patch", self._t("step_patch"), 0, 1),
        ]

    def is_installed(self) -> bool:
        # Check the default path first, then fall back to the bridge resolver
        # which searches every location we've ever used (repo root, D: drive
        # dev setup, common C:\AudiobookMaker\, sibling of the running exe…).
        # A venv counts as installed only if its python exists AND it is not
        # mid-install or interrupted — i.e. the .install-incomplete marker is
        # absent. Pre-marker installs never carry it, so they still read as
        # installed (backward-compatible).
        if self._venv_python.exists():
            return not self._install_marker.exists()
        try:
            from src.launcher_bridge import resolve_chatterbox_python
            resolved = resolve_chatterbox_python()
        except Exception:
            return False
        if resolved is None:
            return False
        return not is_install_incomplete(resolved)

    def installed_files(self) -> Iterable[Path]:
        for folder, _dirs, names in os.walk(self._venv_path):
            for name in names:
                yield Path(folder, name)

    def remove(self) -> bool:
        """Delete the Chatterbox venv. Returns True if anything was removed.

        Symmetric with :meth:`is_installed`: try the default location
        first, then fall back to ``resolve_chatterbox_python()`` so a
        venv at a non-default path (D-drive dev install, sibling-of-exe
        bundle, ``CHATTERBOX_PYTHON`` override) is still removable via
        the CLI. Without this, the engines list would say "available"
        and ``engines remove chatterbox_grandmom`` would refuse with
        "not installed" — a confusing UX gap.
        """
        if self._venv_path.exists():
            _delete_venv(self._venv_path)
            return True
        try:
            from src.launcher_bridge import resolve_chatterbox_python
            resolved = resolve_chatterbox_python()
        except Exception:
            return False
        if resolved is None:
            return False
        # resolve_chatterbox_python() returns the path to python.exe
        # inside the venv (<venv>/Scripts/python.exe on Windows,
        # <venv>/bin/python on POSIX). Walk two levels up to get the
        # venv root.
        venv_root = Path(resolved).parent.parent
        # Defense against a misconfigured CHATTERBOX_PYTHON env var
        # pointing at a system python (e.g. /usr/bin/python3): in that
        # case parent.parent is /usr, and rmtree(/usr) is catastrophic.
        # pyvenv.cfg is created by `python -m venv` at the venv root
        # and exists in every legitimate venv; system directories never
        # carry one. Refuse to delete anything that does not look like
        # an actual venv.
        if not (venv_root / "pyvenv.cfg").is_file():
            return False
        if venv_root.exists() and venv_root.is_dir():
            _delete_venv(venv_root)
            return True
        return False

    def has_leftovers(self) -> bool:
        return self._venv_path.exists() and not self.is_installed()

    def models_size(self) -> int:
        size = 0
        for folder, _names in _model_snapshots():
            for path in folder.rglob("*"):
                try:
                    if path.is_file():
                        size += path.stat().st_size
                except OSError:
                    pass
        return size

    def remove_models(self) -> None:
        for folder, _names in _model_snapshots():
            if folder.is_dir():
                _delete_snapshot(folder)

    def force_reinstall(
        self,
        progress_cb: ProgressCallback,
        cancel_event: threading.Event,
    ) -> None:
        """Repair a drifted Chatterbox venv by force-reinstalling the pins.

        The venv is reused (not deleted) but the main pip step runs with
        ``--force-reinstall`` so a transformers that drifted past the pin is
        replaced, and the smoke test re-verifies the engine loads.
        """
        self.install(progress_cb, cancel_event, force=True)

    def install(
        self,
        progress_cb: ProgressCallback,
        cancel_event: threading.Event,
        force: bool = False,
        _allow_clean_rebuild: bool = True,
    ) -> None:
        """Install the Chatterbox engine.

        ``force`` re-runs the main pip step with ``--force-reinstall`` so an
        existing, drifted venv is pulled back to the pinned versions even when
        pip would otherwise consider a package "already satisfied". Used by
        :meth:`force_reinstall` (the ``engines repair`` path).

        ``_allow_clean_rebuild`` (internal) lets an install into an existing
        environment that still fails its smoke test escalate ONCE to deleting
        it and rebuilding from scratch — the only way to fix a corrupt torch,
        which the in-place ``--force-reinstall`` does not touch. The recursive
        rebuild passes ``False`` to stop further escalation.
        """
        total = INSTALL_STEPS
        reused = force or self._venv_python.exists()
        was_complete = not self._install_marker.exists()
        if self._venv_python.exists():
            # Offline, pip would fail after the engine was marked unusable.
            self._require_network()

        # Step 1: Python 3.11
        progress_cb(
            InstallProgress(1, total, self._t("step_python"))
        )
        python_exe = self._ensure_python311(progress_cb, cancel_event)

        if cancel_event.is_set():
            return

        # Step 2: Create venv
        progress_cb(
            InstallProgress(
                2, total, self._t("step_venv"),
                message=self._t("msg_target", path=self._venv_path),
            )
        )
        # Marked before anything in it changes: is_installed()/check_status()
        # refuse to treat it as usable until the smoke test passes, which is
        # what keeps a half-built venv from looking like a working engine.
        self._mark_incomplete()
        venv_py = self._create_venv(python_exe, progress_cb)

        if cancel_event.is_set():
            return

        # Step 3: pip install
        progress_cb(
            InstallProgress(
                3, total, self._t("step_packages"),
                message=self._t("msg_takes_long"),
            )
        )
        # Forcing leaves out the dependencies of the pinned packages, so it is
        # only for an environment that has them: not a new one, and not one
        # whose install was cut off.
        self._pip_install(
            venv_py, progress_cb, cancel_event,
            force=force and was_complete and self._kept_venv)

        if cancel_event.is_set():
            return

        # Step 4: Prefetch models
        progress_cb(
            InstallProgress(
                4, total, self._t("step_models"),
                message=self._t("msg_models"),
            )
        )
        # Asked apart from the download, whose failure is one of the network.
        broken = self._import_error(venv_py)
        if broken is not None:
            if reused and _allow_clean_rebuild and not cancel_event.is_set():
                self._rebuild(progress_cb, cancel_event)
                return
            raise RuntimeError(
                self._t("chatterbox_install_failed") + _why(broken))
        self._prefetch_models(venv_py, progress_cb, cancel_event)

        if cancel_event.is_set():
            return

        # Step 5: Gemination patch + base-model revision pin
        progress_cb(
            InstallProgress(
                5, total, self._t("step_patch"),
                message=self._t("msg_patch"),
            )
        )
        self._apply_patch(progress_cb)
        # Pin the base-model revision UNCONDITIONALLY here — not nested inside
        # _apply_patch, which early-returns (and so skipped the pin) when the
        # gemination patch is already applied. A reused venv that is geminated
        # but unpinned (e.g. installed before the pin patch existed) must still
        # get pinned on a plain Install, or the step-6 smoke test fails and the
        # user is told Install failed with only Repair able to recover.
        self._pin_base_model_revision()
        # Clamp out-of-range s3gen flow tokens (prevents a CUDA device-side
        # assert that aborts a whole synthesis run). Also self-healed by the
        # runner at startup, so existing venvs get it without a Repair; applied
        # here too so a freshly built venv is correct before first synthesis.
        self._patch_flow_token_clamp()

        if cancel_event.is_set():
            return

        # Step 6: Smoke test — actually load torch + Chatterbox so any
        # broken-venv failure surfaces here, while the user is still
        # watching the install dialog, instead of much later mid-Convert.
        progress_cb(
            InstallProgress(
                6, total, self._t("step_check"),
                message=self._t("msg_loading"),
            )
        )
        smoke_error = self._smoke_test(venv_py, cancel_event)
        if smoke_error is not None:
            if (
                reused and _allow_clean_rebuild
                and not cancel_event.is_set()
                and _smoke_error_looks_like_corruption(smoke_error)
            ):
                # A reused venv that still fails the smoke test after a
                # force-reinstall, with a package/import-shaped error, is
                # corrupt beyond repair-in-place: the main --force-reinstall
                # step does not touch torch, so a broken torch survives it.
                # Delete the venv and rebuild from scratch once — a fresh venv
                # reinstalls torch too. (A non-corruption failure such as CUDA
                # being unavailable is NOT rebuilt — see
                # _smoke_error_looks_like_corruption.)
                self._rebuild(progress_cb, cancel_event)
                return
            progress_cb(
                InstallProgress(
                    6, total, self._t("step_broken"),
                    error=smoke_error,
                    message=self._t("msg_check_failed"),
                )
            )
            return

        # Re-check cancel: if the user cancelled during the smoke test,
        # _smoke_test may have returned None (the early-return sentinel)
        # rather than a real error, which would cause us to declare
        # "installed and working" on a cancelled run.
        if cancel_event.is_set():
            return

        # Install verified — clear the incomplete marker so the engine reports
        # ready.
        self._clear_incomplete()
        from src.chatterbox_fast_decode import clear_markers

        clear_markers(self._venv_path)
        progress_cb(
            InstallProgress(
                6, total, self._t("ready"),
                done=True,
                message=self._t("chatterbox_done"),
            )
        )

    def _rebuild(
        self, progress_cb: ProgressCallback, cancel_event: threading.Event,
    ) -> None:
        """Delete the environment and install once more, from nothing."""
        progress_cb(InstallProgress(
            INSTALL_STEPS, INSTALL_STEPS, self._t("step_rebuild"),
            message=self._t("msg_rebuild")))
        self.remove()
        self.install(progress_cb, cancel_event, _allow_clean_rebuild=False)

    def _import_error(self, venv_py: Path) -> Optional[str]:
        """Why the model download cannot even start, or None when it can."""
        result = _run_subprocess(
            [str(venv_py), "-c", "from huggingface_hub import snapshot_download"])
        return None if result.returncode == 0 else result.stdout

    def _require_network(self) -> None:
        """Raise when pip's package index cannot be reached."""
        try:
            urllib.request.urlopen("https://pypi.org/simple/pip/", timeout=20).close()
        except urllib.error.HTTPError:
            pass  # it answered
        except OSError as exc:
            raise RuntimeError(self._t("no_internet", error=exc)) from exc

    def _smoke_test(
        self,
        venv_python: Path,
        cancel_event: threading.Event,
    ) -> Optional[str]:
        """Verify the freshly-installed venv can actually load Chatterbox.

        Returns ``None`` on success, or a captured error string on
        failure. The probe:
          1. Imports torch and exercises CUDA (allocates a real tensor so
             a broken CUDA DLL surfaces now, not at first synthesis).
          2. Imports every package installed by PIP_PACKAGES_MAIN that the
             runner depends on, so a partial pip install is caught here.

        Cancellation is honoured mid-execution: the subprocess is
        terminated when ``cancel_event`` fires, matching the pattern used
        by ``_pip_install`` / ``_run_subprocess``. The caller is
        responsible for checking ``cancel_event`` after this returns to
        avoid treating a cancelled run as a success (see ``install()``).
        """
        if cancel_event.is_set():
            return None

        # Prefer probing through the REAL runner script's --selftest: same
        # file, same sys.path setup, same imports as an actual synthesis run —
        # so the smoke test can never pass while Convert fails (the
        # false-green class observed in the field: `-c` import probes
        # succeeded while the script's own code path did not). Fall back to
        # the inline probe when the script isn't present (unit tests, partial
        # checkouts).
        if RUNNER_SCRIPT_PATH.exists():
            argv = [str(venv_python), str(RUNNER_SCRIPT_PATH), "--selftest"]
        else:
            probe = (
                "import torch\n"
                # Run a real kernel on the GPU: a broken CUDA wheel, or one
                # without kernels for this GPU ("no kernel image is
                # available"), fails here rather than mid-conversion. A plain
                # copy to the device would pass on the latter. A CPU build
                # has no GPU to check.
                "if torch.version.cuda:\n"
                "    torch.ones(8, device='cuda').mul(2).sum().item()\n"
                "from chatterbox.mtl_tts import ChatterboxMultilingualTTS\n"
                "import silero_vad\n"
                "import pydub\n"
                "import huggingface_hub\n"
                "import safetensors\n"
                "import peft\n"
                "import accelerate\n"
                "print('OK')\n"
            )
            argv = [str(venv_python), "-c", probe]

        # Same isolated env the synthesis runner uses — the smoke test must
        # verify the environment synthesis will actually run in.
        from src.launcher_bridge import isolated_python_env

        output_lines: list[str] = []
        try:
            proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                # The child writes UTF-8 (isolated_python_env sets it). The
                # default here is the ANSI codepage, which would garble a
                # non-ASCII path and can raise on bytes it has no mapping for.
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=isolated_python_env(),
                **_NO_WINDOW,
            )
        except Exception as exc:
            return f"Smoke test could not run: {exc}"

        # The deadline and the cancel check used to live INSIDE the read loop
        # below, which meant neither could fire while the loop was blocked in
        # readline(). A child that produced no newline - the exact shape of a
        # wedged interpreter, which is what a smoke test is looking for - hung
        # the install modal indefinitely. A watchdog enforces both from
        # outside, so the read loop ends on EOF either way.
        import threading
        import time

        watchdog_fired: dict = {"reason": None}
        smoke_done = threading.Event()

        def _watchdog() -> None:
            # Must stop when the run does. A watchdog that keeps waiting out
            # its full budget after a normal finish fires against a process
            # object that is already reaped, and any exception it raises there
            # surfaces as an unhandled thread exception far from its cause.
            try:
                deadline_at = time.monotonic() + _SMOKE_TEST_TIMEOUT_S
                while not smoke_done.is_set():
                    if cancel_event is not None and cancel_event.wait(0.2):
                        watchdog_fired["reason"] = "cancelled"
                        break
                    if cancel_event is None:
                        time.sleep(0.2)
                    if time.monotonic() >= deadline_at:
                        watchdog_fired["reason"] = "timeout"
                        break
                else:
                    return  # finished normally; nothing to stop
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            except Exception:
                # Never let the watchdog itself take the install down. The
                # in-loop checks are still there for every case where the
                # child does produce output.
                logger.debug("smoke-test watchdog failed", exc_info=True)

        watcher = threading.Thread(target=_watchdog, daemon=True,
                                   name="smoke-test-watchdog")
        watcher.start()

        try:
            deadline = _SMOKE_TEST_TIMEOUT_S
            start = time.monotonic()
            for line in proc.stdout:  # type: ignore[union-attr]
                output_lines.append(line.rstrip())
                if cancel_event.is_set():
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    return None  # caller re-checks cancel_event
                elapsed = time.monotonic() - start
                if elapsed >= deadline:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        # After kill() the OS reaps quickly; bound so a
                        # zombie window cannot freeze the install flow.
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            pass
                    return f"Smoke test timed out after {_SMOKE_TEST_TIMEOUT_S}s"
            proc.wait(timeout=10)
            # The loop can also end because the WATCHDOG stopped the child,
            # which is the path taken when it never emitted a newline for the
            # in-loop checks to run on. Report that as the same outcome.
            if watchdog_fired["reason"] == "timeout":
                return f"Smoke test timed out after {_SMOKE_TEST_TIMEOUT_S}s"
            if watchdog_fired["reason"] == "cancelled":
                return None  # caller re-checks cancel_event
        except Exception as exc:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
            return f"Smoke test could not run: {exc}"
        finally:
            # Stop the watchdog whichever way the run ended. Left running it
            # waits out its full budget against an already-reaped process.
            smoke_done.set()
            watcher.join(timeout=1.0)
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass

        if proc.returncode != 0:
            captured = "\n".join(output_lines).strip()
            # An OLD runner script doesn't know --selftest and dies with
            # argparse usage text. That means the app's installed files are
            # mixed versions (a half-applied update left a stale synthesis
            # script behind) — a venv rebuild can't fix it, so say exactly
            # what the user should do instead of showing raw usage text.
            if "unrecognized arguments: --selftest" in captured:
                return (
                    "The installed app files are mismatched versions: the "
                    "synthesis script on disk is older than the app. "
                    "Download the installer from the GitHub releases page "
                    "and run it once to refresh the installation.\n"
                    "Sovelluksen asennustiedostot ovat keskenään eri "
                    "versioista. Lataa asennusohjelma GitHubista ja aja se "
                    "kerran, niin asennus korjaantuu."
                )
            return captured or f"Smoke test exited with code {proc.returncode}"
        return None

    def _ensure_python311(
        self,
        progress_cb: ProgressCallback,
        cancel_event: threading.Event,
    ) -> Path:
        """Find or install Python 3.11."""
        info = find_python311()
        if info.found and info.path:
            progress_cb(
                InstallProgress(
                    1, INSTALL_STEPS, self._t("step_python_found"),
                    message=self._t("msg_path", path=info.path),
                )
            )
            return info.path

        if sys.platform != "win32":
            raise RuntimeError(self._t("python_missing"))

        # Download and install silently.
        progress_cb(
            InstallProgress(
                1, INSTALL_STEPS, self._t("step_python_download"),
                message=self._t("msg_python_download", mb=PYTHON_INSTALLER_SIZE_MB),
            )
        )

        installer_dir = Path(os.environ.get("TEMP", "/tmp")) / "audiobookmaker-py311"
        installer_dir.mkdir(parents=True, exist_ok=True)
        installer_path = installer_dir / f"python-{PYTHON_VERSION}-amd64.exe"

        if not installer_path.exists():
            _download_file(
                PYTHON_INSTALLER_URL,
                installer_path,
                progress_cb=progress_cb,
                step=1,
                total_steps=INSTALL_STEPS,
                step_label=self._t("step_python_download"),
                cancel_event=cancel_event,
            )

        if cancel_event.is_set():
            raise InterruptedError("Cancelled")

        # Silent install (per-user, no UAC).
        progress_cb(
            InstallProgress(
                1, INSTALL_STEPS, self._t("step_python_install"),
                message=self._t("msg_python_install"),
            )
        )
        result = subprocess.run(
            [
                str(installer_path),
                "/quiet",
                "InstallAllUsers=0",
                "PrependPath=1",
                "Include_launcher=1",
                "InstallLauncherAllUsers=0",
                "Include_doc=0",
                "Include_test=0",
                "Include_pip=1",
                "Include_tcltk=1",
                "SimpleInstall=1",
            ],
            capture_output=True,
            timeout=300,
        )

        if result.returncode != 0:
            # An older version could keep a download that was cut short.
            installer_path.unlink(missing_ok=True)
            raise RuntimeError(
                _s("python_install_failed", self.ui_lang, code=result.returncode)
            )

        # Re-detect after install.
        info = find_python311()
        if not info.found or not info.path:
            # Check known path directly.
            known = (
                Path(os.environ.get("LOCALAPPDATA", ""))
                / "Programs" / "Python" / "Python311" / "python.exe"
            )
            if known.exists():
                return known
            raise RuntimeError(self._t("python_missing_after"))
        return info.path

    def _create_venv(
        self,
        python_exe: Path,
        progress_cb: ProgressCallback,
    ) -> Path:
        """Create the Chatterbox venv, or reuse one whose Python works."""
        from src.launcher_bridge import isolated_python_env

        self._kept_venv = False
        if self._venv_python.exists():
            if self._pip_works():
                self._kept_venv = True
                progress_cb(
                    InstallProgress(
                        2, INSTALL_STEPS, self._t("step_venv_found"),
                        message=self._t("msg_reusing", path=self._venv_path),
                    )
                )
                return self._venv_python
            # Cut off while it was created, or its Python 3.11 is gone. No
            # package install can fix that.
            log.warning("Rebuilding %s: its Python does not start", self._venv_path)
            self.remove()
            self._mark_incomplete()
        elif (self._venv_path / "Lib" / "site-packages").is_dir():
            # The rest of a removal that a file in use stopped. pip would take
            # its half-deleted packages for installed ones.
            self.remove()
            self._mark_incomplete()

        result = subprocess.run(
            [str(python_exe), "-m", "venv", str(self._venv_path)],
            capture_output=True,
            text=True,
            # Its error text can carry the venv path; see _smoke_test.
            encoding="utf-8",
            errors="replace",
            env=isolated_python_env(),
            **_NO_WINDOW,
        )
        if result.returncode != 0:
            err = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(self._t("venv_create_failed", err=err))
        if not self._venv_python.exists():
            raise RuntimeError(
                self._t("venv_python_missing", path=self._venv_python))
        return self._venv_python

    def _pip_works(self) -> bool:
        from src.launcher_bridge import isolated_python_env

        try:
            return subprocess.run(
                [str(self._venv_python), "-m", "pip", "--version"],
                capture_output=True, timeout=120, env=isolated_python_env(),
                **_NO_WINDOW,
            ).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _select_torch_build(
        self, installed: Optional[str] = None
    ) -> tuple[TorchBuild, str]:
        """The torch build for this machine's GPU, and a line telling the user.

        ``installed`` is the venv's current torch build, kept when it still
        fits. The table lives in src/torch_builds.py.
        """
        gpu = detect_gpu()
        caps = detect_compute_capabilities()
        build = select_torch_build(gpu.has_nvidia, caps, installed)
        if build.is_cuda:
            key = "torch_build_gpu"
        elif gpu.has_nvidia:
            key = "torch_build_cpu_no_match"
        else:
            key = "torch_build_cpu_no_gpu"
        caps_text = ", ".join(f"{a}.{b}" for a, b in caps) or "?"
        return build, _s(key, self.ui_lang, build=build.local_version, caps=caps_text)

    def _installed_torch_version(self, venv_py: Path) -> Optional[str]:
        """``torch.__version__`` in the venv (e.g. ``"2.6.0+cu124"``), or None.

        None when torch is missing, broken or can't be probed — the normal
        install and the smoke-test + rebuild path handle those.
        """
        from src.launcher_bridge import isolated_python_env

        try:
            proc = subprocess.run(
                [str(venv_py), "-c", "import torch; print(torch.__version__)"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                **_NO_WINDOW,
                # The venv's own torch, as synthesis would import it.
                env=isolated_python_env(),
            )
        except Exception:
            return None
        if proc.returncode != 0:
            return None
        return proc.stdout.strip() or None

    def _pip_install(
        self,
        venv_py: Path,
        progress_cb: ProgressCallback,
        cancel_event: threading.Event,
        force: bool = False,
    ) -> None:
        """Install torch + chatterbox packages.

        torch comes from the build :meth:`_select_torch_build` picks for this
        GPU, which replaces whatever build the venv held before (a CPU wheel a
        bad repair pulled in, or a cu124 wheel on a GPU that cu124 has no
        kernels for).

        ``force`` adds ``--force-reinstall --no-deps`` to the main package step
        so a drifted venv is repaired (a too-new transformers is pulled back to
        the pin) WITHOUT re-resolving dependencies. ``--no-deps`` is essential:
        plain ``--force-reinstall`` also reinstalls chatterbox-tts's ``torch``
        dependency from PyPI (a CPU wheel), clobbering the CUDA torch
        installed just above — which then fails synth/smoke with "Torch not
        compiled with CUDA enabled". Every runtime dependency is already pinned
        in PIP_PACKAGES_MAIN, so re-pinning just the listed packages is the
        correct, torch-safe repair.
        """
        # Upgrade pip.
        _run_subprocess(
            [str(venv_py), "-m", "pip", "install", "--upgrade", "pip"],
            progress_cb=progress_cb,
            step=3,
            total_steps=INSTALL_STEPS,
            step_label=self._t("step_pip"),
            cancel_event=cancel_event,
        )

        if cancel_event.is_set():
            return

        installed = self._installed_torch_version(venv_py)
        build, build_msg = self._select_torch_build(installed)
        log.info("Chatterbox torch build: %s", build.local_version)
        progress_cb(InstallProgress(
            3, INSTALL_STEPS, self._t("step_torch"), message=build_msg))

        torch_cmd = [
            str(venv_py), "-m", "pip", "install",
            f"torch=={build.version}",
            f"torchaudio=={build.version}",
            "--index-url", build.index_url,
        ]
        # pip upgrades or downgrades a different version on its own, but sees
        # the same version with another build tag (2.6.0+cpu, or PyPI's
        # untagged CPU 2.6.0, against 2.6.0+cu124) as already satisfied, and
        # that wrong build would survive every reinstall.
        if (
            installed is not None
            and installed != build.local_version
            and installed.split("+")[0] == build.version
        ):
            log.info("Replacing torch %s with %s", installed, build.local_version)
            torch_cmd.append("--force-reinstall")
        result = _run_subprocess(
            torch_cmd,
            progress_cb=progress_cb,
            step=3,
            total_steps=INSTALL_STEPS,
            step_label=self._t("step_torch_build", build=build.local_version),
            cancel_event=cancel_event,
        )
        if result.returncode != 0:
            raise RuntimeError(
                self._t("torch_install_failed") + _why(result.stdout))

        if cancel_event.is_set():
            return

        # Main packages.
        main_cmd = [str(venv_py), "-m", "pip", "install"]
        packages = PIP_PACKAGES_MAIN
        chatterbox_separately = False
        if force:
            # Repair: re-pin the whole set even if pip thinks it is satisfied,
            # so a drifted transformers is replaced by the pinned version.
            # --no-deps is REQUIRED alongside --force-reinstall: without it pip
            # also reinstalls chatterbox-tts's torch dependency from PyPI (a CPU
            # wheel), clobbering the CUDA torch and breaking synth with
            # "Torch not compiled with CUDA enabled". The whole runtime chain is
            # already pinned in PIP_PACKAGES_MAIN, so deps need no resolution.
            main_cmd += ["--force-reinstall", "--no-deps"]
        elif build.overrides_chatterbox_pin:
            # chatterbox-tts declares torch==2.6.0. Resolving it next to a
            # different build makes pip swap that build for PyPI's torch 2.6.0
            # (CPU-only on Windows), so it goes in on its own, without deps,
            # after everything else. Every dependency it declares is pinned in
            # PIP_PACKAGES_MAIN except gradio, which only its demo app uses.
            chatterbox_separately = True
            packages = [
                p for p in PIP_PACKAGES_MAIN if not p.startswith("chatterbox-tts==")
            ]
        main_cmd += packages
        result = _run_subprocess(
            main_cmd,
            progress_cb=progress_cb,
            step=3,
            total_steps=INSTALL_STEPS,
            step_label=self._t("step_chatterbox_deps"),
            cancel_event=cancel_event,
        )
        if result.returncode != 0:
            raise RuntimeError(
                self._t("chatterbox_install_failed") + _why(result.stdout))

        if chatterbox_separately and not cancel_event.is_set():
            chatterbox_pin = next(
                p for p in PIP_PACKAGES_MAIN if p.startswith("chatterbox-tts==")
            )
            result = _run_subprocess(
                [str(venv_py), "-m", "pip", "install", "--no-deps", chatterbox_pin],
                progress_cb=progress_cb,
                step=3,
                total_steps=INSTALL_STEPS,
                step_label=self._t("step_chatterbox"),
                cancel_event=cancel_event,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    self._t("chatterbox_install_failed") + _why(result.stdout))

    def _prefetch_models(
        self,
        venv_py: Path,
        progress_cb: ProgressCallback,
        cancel_event: threading.Event,
    ) -> None:
        """Download HuggingFace model weights."""
        code_lines = ["from huggingface_hub import snapshot_download"]
        for repo_id, allow, revision in HF_REPOS:
            code_lines.append(
                f"snapshot_download({repo_id!r}, repo_type='model', "
                f"allow_patterns={list(allow)!r}, revision={revision!r})"
            )
        code = "; ".join(code_lines)

        result = _run_subprocess(
            [str(venv_py), "-c", code],
            progress_cb=progress_cb,
            step=4,
            total_steps=INSTALL_STEPS,
            step_label=self._t("step_models"),
            cancel_event=cancel_event,
        )
        if result.returncode != 0:
            raise RuntimeError(self._t("models_failed") + _why(result.stdout))

    def _apply_patch(self, progress_cb: ProgressCallback) -> None:
        """Apply Finnish gemination patch to alignment_stream_analyzer.py."""
        # Reuse logic from post_install_chatterbox.py.
        path = _chatterbox_pkg_file(
            self._venv_path,
            "models", "t3", "inference", "alignment_stream_analyzer.py",
        )

        if path is None:
            progress_cb(
                InstallProgress(
                    5, INSTALL_STEPS, self._t("patch_skipped"),
                    message=self._t("msg_patch_missing"),
                )
            )
            return

        original = path.read_text(encoding="utf-8")
        old_window = "len(set(self.generated_tokens[-2:])) == 1"
        new_window = "len(set(self.generated_tokens[-10:])) == 1"
        old_guard = "len(self.generated_tokens) >= 3 and"
        new_guard = "len(self.generated_tokens) >= 10 and"
        old_buffer = "if len(self.generated_tokens) > 8:"
        new_buffer = "if len(self.generated_tokens) > 10:"

        if new_window in original and new_guard in original:
            progress_cb(
                InstallProgress(
                    5, INSTALL_STEPS, self._t("patch_present"),
                    message=self._t("msg_patch_present"),
                )
            )
            return

        if old_window not in original:
            progress_cb(
                InstallProgress(
                    5, INSTALL_STEPS, self._t("patch_skipped"),
                    message=self._t("msg_patch_upstream"),
                )
            )
            return

        patched = original.replace(old_window, new_window)
        patched = patched.replace(old_guard, new_guard)
        if old_buffer in patched:
            patched = patched.replace(old_buffer, new_buffer)

        path.write_text(patched, encoding="utf-8")
        progress_cb(
            InstallProgress(
                5, INSTALL_STEPS, self._t("patch_done"),
                message=self._t("msg_patch_done"),
            )
        )
        # NOTE: the base-model revision pin is NOT applied here — install()
        # calls _pin_base_model_revision() unconditionally so it runs even on
        # this method's early-return paths (gemination already applied, etc.).

    def _pin_base_model_revision(self) -> None:
        """Pin the base-model download revision in the chatterbox library.

        ChatterboxMultilingualTTS.from_pretrained hardcodes revision="main"
        for the ResembleAI/chatterbox download, so an upstream rename of the
        weight files on main would break loading. Rewrite it to the validated
        SHA (matching the prefetch). Fully graceful — every miss is a no-op
        skip, so this can never break the install (worst case the base model
        stays on main, exactly as before this patch existed).
        """
        path = _chatterbox_pkg_file(self._venv_path, "mtl_tts.py")
        if path is None:
            log.warning(
                "[base-pin] chatterbox/mtl_tts.py not found under %s; base "
                "model left on 'main' (check_status will flag needs-repair)",
                self._venv_path,
            )
            return
        try:
            original = path.read_text(encoding="utf-8")
        except OSError as exc:
            log.warning("[base-pin] could not read %s: %s", path, exc)
            return
        new = f'revision="{CHATTERBOX_BASE_REVISION}"'
        if new in original:
            return  # already pinned
        old = 'revision="main"'
        # Only patch when there is exactly one occurrence — more than one means
        # the source shape changed and a blind replace could mis-pin a
        # different repo's download. Log loudly: combined with check_status now
        # gating on the pin, a silent skip here would look like a Repair that
        # does nothing. This needs the pin patch updated for the new upstream.
        count = original.count(old)
        if count != 1:
            log.warning(
                "[base-pin] expected exactly one revision=\"main\" in %s, found "
                "%d; cannot pin the base model — it will follow upstream main. "
                "The pin patch needs updating for this chatterbox version.",
                path,
                count,
            )
            return
        path.write_text(original.replace(old, new), encoding="utf-8")

    def _patch_flow_token_clamp(self) -> None:
        """Clamp out-of-range s3gen flow tokens instead of crashing.

        ``chatterbox/models/s3gen/flow.py::inference()`` detects out-of-range
        speech tokens (it logs "out-of-range special tokens found in flow") but
        then feeds them straight into an ``nn.Embedding`` lookup unclamped. An
        index >= ``vocab_size`` is an out-of-bounds read -> CUDA device-side
        assert -> the whole multi-hour synthesis run dies mid-book. The sibling
        ``forward()`` already clamps ``min=0``; clamp both ends in ``inference``
        so a single bad T3 token degrades one frame instead of aborting the run.

        Fully graceful — every miss is a no-op skip, so this can never break the
        install (worst case the library stays unclamped, exactly as before this
        patch existed). The runner self-heals the same edit at startup for venvs
        that an app update refreshed without re-running the installer.
        """
        path = _chatterbox_pkg_file(
            self._venv_path, "models", "s3gen", "flow.py",
        )
        if path is None:
            log.warning(
                "[flow-clamp] chatterbox/models/s3gen/flow.py not found under "
                "%s; out-of-range flow tokens will still crash synthesis",
                self._venv_path,
            )
            return
        try:
            original = path.read_text(encoding="utf-8")
        except OSError as exc:
            log.warning("[flow-clamp] could not read %s: %s", path, exc)
            return
        old = "token = self.input_embedding(token.long()) * mask"
        new = (
            "token = self.input_embedding("
            "token.clamp(0, self.vocab_size - 1).long()) * mask"
        )
        if new in original:
            return  # already clamped
        # Only patch when there is exactly one occurrence — more than one (or
        # zero) means the source shape changed upstream and a blind replace
        # could mis-edit. Log loudly so a drifted chatterbox version is visible.
        count = original.count(old)
        if count != 1:
            log.warning(
                "[flow-clamp] expected exactly one embedding lookup in %s, "
                "found %d; cannot clamp flow tokens — the patch needs updating "
                "for this chatterbox version.",
                path,
                count,
            )
            return
        path.write_text(original.replace(old, new), encoding="utf-8")


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def get_installer(engine_id: str) -> Optional[EngineInstaller]:
    """Return an installer for the given engine (resolving aliases), or None.

    Engine ids are canonicalised through the registry alias map before
    lookup, so legacy ids like ``chatterbox_fi`` still resolve to the
    current ChatterboxInstaller. Add new installers under their
    canonical id only; alias entries are surfaced automatically.
    """
    from src.tts_base import canonical_engine_id

    installers = {
        "piper": PiperInstaller,
        "chatterbox_grandmom": ChatterboxInstaller,
    }
    cls = installers.get(canonical_engine_id(engine_id))
    return cls() if cls else None


def list_installable() -> list[EngineInstaller]:
    """Return all available engine installers."""
    return [PiperInstaller(), ChatterboxInstaller()]
