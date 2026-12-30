# OCR fallback for scanned PDFs

> This document covers both the **architectural side** (what the code does and
> why) and the **operational side** (how to actually run the conversion for a
> scanned PDF). For a short user-facing recipe see section *"Operational
> recipe"* near the end of the file.

## 1. What this feature does

Scanned PDFs used to dead-end the Convert path. PyMuPDF would extract zero
text, the parser would raise `EmptyPDFError`, and the user got "the file
may be scanned — try OCR first" with no path forward. Now, when a page
of a PDF shows an image but has no text, the parser automatically runs
[ocrmypdf](https://ocrmypdf.readthedocs.io/) on those pages
(which itself wraps Tesseract + Ghostscript), re-opens the resulting
text-bearing PDF, re-extracts, and feeds the text into the rest of the
synthesis pipeline. The OCR'd PDF is cached on disk keyed by source-file
SHA-256 and the language, so a second run over the same input skips
Tesseract entirely. Text-bearing PDFs are unaffected, and so are blank
pages. Pages that stay unreadable are listed in `ParsedBook.unread_pages`,
and the log names them, so a missing page is never silent.

## 2. When it fires

The trigger contract is per page. Inside
[_extract_pages](../src/pdf_parser.py#L282) every page is asked for text;
a page that returns an empty string after `.strip()` but contains an image
(or enough vector shapes to be outlined text) goes on a list. If the list is
not empty, or the whole document has no text,
[parse_pdf](../src/pdf_parser.py#L378) calls
[_run_ocr_fallback](../src/pdf_parser.py#L324) on the original file.

`_run_ocr_fallback` invokes `ocrmypdf.ocr(..., skip_text=True)`. The
`--skip-text` mode is important: pages that already carry a text layer
are left untouched, only the image-only pages get OCR'd. So a mixed PDF
(text body with a cover image, or a few scanned inserts in an otherwise
born-digital book) gets the right treatment — the OCR'd output keeps the
original embedded text and only adds a new text layer where one was
missing. After OCR succeeds, `_extract_pages` runs a second time against
the OCR'd PDF, replacing the earlier (incomplete) `pages_text` list
before chapter splitting.

If the parser still finds zero total characters after the fallback,
`EmptyPDFError` fires with the same "may be scanned" message — that path
is now only reachable when OCR was unavailable or failed.

## 3. Pipeline diagram

```mermaid
flowchart TD
    A[PDF file] --> B[fitz.open]
    B --> C[_extract_pages]
    C --> D{any empty page?}
    D -- no --> H[_split_into_chapters]
    D -- yes --> E[_run_ocr_fallback]
    E --> F{cache hit?}
    F -- yes --> G[return cached OCR'd PDF]
    F -- no --> I[ocrmypdf.ocr skip_text=True]
    I --> J[write to cache path]
    G --> K[_extract_pages on OCR'd PDF]
    J --> K
    K --> H
    H --> L[ParsedBook] --> M[synth pipeline]
    E -- unavailable / crashed --> N[EmptyPDFError]
```

## 4. Code map

| Concept | File | Function |
|---|---|---|
| Per-page extract + empty count | [pdf_parser.py](../src/pdf_parser.py#L282) | `_extract_pages` |
| Trigger decision | [pdf_parser.py](../src/pdf_parser.py#L422) | `parse_pdf` |
| OCR runner (ocrmypdf wrapper) | [pdf_parser.py](../src/pdf_parser.py#L324) | `_run_ocr_fallback` |
| Cache key (sha256 of bytes) | [pdf_parser.py](../src/pdf_parser.py#L300) | `_sha256_file` |
| Cache path resolver | [pdf_parser.py](../src/pdf_parser.py#L311) | `_ocr_cache_path` |
| Tooling availability check | [ocr_path.py](../src/ocr_path.py#L108) | `is_ocr_available` |
| PATH + TESSDATA_PREFIX export | [ocr_path.py](../src/ocr_path.py#L123) | `setup_ocr_path` |
| Bundled-binary search order | [ocr_path.py](../src/ocr_path.py#L29) | `_candidate_dirs` |
| TTS-lang -> Tesseract-lang map | [ocr_path.py](../src/ocr_path.py#L103) | `tesseract_lang_for` |
| Convert with Chatterbox: scans are read before the runner starts | [synthesis_orchestrator.py](../src/synthesis_orchestrator.py) | `needs_ocr`, `build_chatterbox_runner` |
| The other engines | [synthesis_orchestrator.py](../src/synthesis_orchestrator.py) | `run_inprocess_synthesis` |
| Check of the built program | [bundle_check.py](../src/bundle_check.py) | `run` |
| Dispatcher signature | [synthesis_orchestrator.py](../src/synthesis_orchestrator.py#L45) | `parse_book` |
| PATH setup at boot | [main.py](../src/main.py#L39) | `main` |
| Bundle wiring | [audiobookmaker.spec](../audiobookmaker.spec#L241) | `_OCR_SRC` block |
| Tests | [tests/test_ocr_fallback.py](../tests/test_ocr_fallback.py) | `TestOCRTriggering` et al |

## 5. Caching strategy

OCR is slow (Tesseract runs on every image-only page; ~25 s for a 32-page
document on a developer laptop). Caching turns the second run over the
same source into a near-instant operation.

The cache key is `sha256(source_pdf_bytes)` plus the OCR language, because
Finnish read as English loses its letters. Same bytes -> same key, so
a renamed copy of the same PDF hits the cache. Any byte change (re-export
from the source app, a page added, annotations stamped on) misses and
re-OCRs. Filename and mtime are deliberately not part of the key.

Two storage modes:

- **`ocr_cache_dir` passed in:** the OCR'd PDF lives at
  `<cache_dir>/<sha256>_<language>.pdf` and survives across sessions. The directory
  is created on demand. No GUI surface today plumbs a cache directory
  in — the parameter exists so a future "Settings -> OCR cache" knob can
  add one without a parser change.
- **`ocr_cache_dir` omitted (today's default):** the OCR'd PDF lands in
  the OS temp dir as `audiobookmaker_ocr_<first16hex>_<language>.pdf`. Same-session
  de-dupe works; survival across reboots is at the OS's discretion (most
  Windows installs sweep temp dirs occasionally).

The app deletes results in the temp dir that are older than 14 days when
it starts. A cache directory that was passed in is never cleaned. Deleting
the cache file or the cache directory simply forces the next run to re-OCR,
which is safe at any time.

## 6. Failure modes and graceful degradation

OCR is opportunistic. Every failure mode falls back to the pre-OCR
behaviour: `EmptyPDFError` with the "may be scanned — try OCR first"
message. The app never crashes because OCR was missing or broken.

| Symptom | Detection | What the user sees |
|---|---|---|
| `ocrmypdf` not installed (dev machine, requirements not synced) | `is_ocr_available()` returns `False` because `import ocrmypdf` raises `ImportError` | `EmptyPDFError` on scanned input; text-bearing PDFs unaffected |
| Tesseract or Ghostscript binary missing (frozen build without OCR bundle, or PATH without choco/winget install) | `is_ocr_available()` returns `False` because `get_tesseract_exe()` / `get_ghostscript_exe()` return `None` | Same as above |
| `ocrmypdf.ocr()` crashes mid-run (corrupt PDF, missing `tessdata/configs/`, image preprocessing fails) | Exception caught at [pdf_parser.py:368](../src/pdf_parser.py#L368); partial output file deleted; warning logged | `EmptyPDFError` on the original input; cache stays clean so a retry is honest |

The exception handler at the bottom of `_run_ocr_fallback` deletes the
partial OCR PDF on failure, and the file gets its final name only when it
is complete. Without that, a crashed run would leave a
zero-byte or truncated PDF at the cache path, and the next attempt would
treat that broken file as a cache hit and skip OCR forever.

## 7. Frozen vs dev mode

The frozen `.exe` and the dev tree expect Tesseract + Ghostscript in
different places. [_candidate_dirs](../src/ocr_path.py#L29) encodes the
search order:

1. `sys._MEIPASS/ocr` when running from a PyInstaller one-folder build.
   The folder must stay separate from the rest of the app: pygame ships
   other versions of `libpng16-16.dll`, `zlib1.dll` and `freetype.dll`
   under the same names, and `tesseract.exe` does not start next to them
2. `Path(sys.executable).parent` — the install root, same place
   `ffmpeg.exe` lands
3. `<repo>/dist/ocr/` — the dev-mode staging dir, populated either by CI
   or by a developer who manually mirrored the CI step
4. `<repo>/../` — parent-of-repo, kept for parity with `ffmpeg_path` to
   support the Chatterbox subprocess case
5. Whatever `shutil.which("tesseract" / "gswin64c.exe")` resolves to —
   the user's PATH, populated by `winget install UB-Mannheim.TesseractOCR`
   + `winget install ArtifexSoftware.GhostScript` on dev boxes

Frozen builds ship `tesseract.exe` + DLLs + `tessdata/*.traineddata` +
`tessdata/configs/` + `gswin64c.exe` + `gsdll64.dll` next to the install
root. Dev installs that want to test OCR need to either drop those files
under `dist/ocr/` or `winget install` the equivalent system packages.

## 8. Build and CI

The "Bundle Tesseract + Ghostscript for OCR fallback" step in
[build-release.yml](../.github/workflows/build-release.yml#L99) stages
`dist/ocr/` before PyInstaller runs:

- **Tesseract binary + DLLs + `configs/`:** installed via
  `choco install tesseract`. Chocolatey is preinstalled on GHA Windows
  runners. The choco package drops everything under
  `C:\Program Files\Tesseract-OCR`; the step copies the exe, every DLL,
  and the `tessdata/configs/` subdirectory.
- **Trained data (`eng.traineddata`, `fin.traineddata`):** pulled from
  the [tessdata_fast](https://github.com/tesseract-ocr/tessdata_fast)
  GitHub repo at the **4.1.0 tag** (the latest tagged release as of
  2026-05-12 — that repo's release cadence tracks Tesseract major
  bumps, so a re-check is overdue only when a new Tesseract major lands).
  Both files are SHA-256-verified inline against pinned hashes in the
  step's `env:` block, matching the shape of the ffmpeg pin in the
  step above.
- **Ghostscript:** installed via `choco install ghostscript`. The step
  globs the version-prefixed install dir (`/c/Program Files/gs/gs*/bin`)
  so a Ghostscript point release doesn't break the copy.

The spec block ([audiobookmaker.spec:241](../audiobookmaker.spec#L241))
is conditional on `dist/ocr/` existing. If a developer runs `pyinstaller`
locally without populating that dir, the build still succeeds — the
frozen exe simply ships without OCR support and the runtime falls back
to "no OCR available" mode. CI populates the dir on `push` events
(tagged releases); pull-request builds skip the step intentionally to
keep PR builds fast.

After the build, the workflow runs both programs once with
`--check-bundle <file>` ([bundle_check.py](../src/bundle_check.py)). It
loads Piper, and it reads a page that is only a picture, in English and in
Finnish. The release stops if either fails. Without this check OCR was
broken in every installed app up to 3.24.4, for three separate reasons:
modules that ocrmypdf imports were excluded, Tesseract's DLLs were replaced
by pygame's, and ocrmypdf's plugins were packed twice.

The app is also checked from a folder with an `ä` in its name. Tesseract
5.5.3 cannot read its data there and 5.5.6 can, so a build made at home may
pass where the release build stops. `ascii_folder` in
[file_moves.py](../src/file_moves.py) gives it a plain path.

The `tessdata/configs/` subdirectory is non-obvious but load-bearing.
Without it, ocrmypdf reaches 100% then crashes trying to parse empty
`.hocr` output. The PR #26 smoke test caught this against a 32-page
scanned document; the fix is one extra `glob` loop at
[audiobookmaker.spec:259](../audiobookmaker.spec#L259).

## 9. GUI surface

There is no new control. OCR happens transparently inside the existing
Convert path. The language passed to Tesseract is derived from the TTS
book Language picker — Finnish-selected -> `fin.traineddata`,
English-selected -> `eng.traineddata`, anything else -> `eng` as the
safe default ([ocr_path.py:103](../src/ocr_path.py#L103)).

This is a deliberate Phase 1 design. An explicit OCR-language override
would invite the user to mismatch it against the TTS Voice picker, which
breaks chapter detection (a Finnish book OCR'd as English produces
diacritic-stripped text that the heading regexes miss). When a real use
case shows up — bilingual sources, scanned with embedded English
headings — a separate combobox can join the Language strip without
touching the parser API.

## 10. Performance characteristics

- **Text-bearing PDF:** zero overhead. No page is listed as
  scanned, no fallback called.
- **Cold OCR run, 32-page scanned PDF on a dev laptop:** ~25 seconds
  (PR #26 smoke test). Most of that is Tesseract; ocrmypdf's overhead
  on top is small.
- **Cache hit:** under 100 ms. PyMuPDF reopens the cached OCR'd PDF and
  extracts text the same way it would for any born-digital PDF.
- **Mixed PDF (cover image + text body):** ocrmypdf only OCRs the
  image-only pages thanks to `skip_text=True`, so wall time scales with
  the count of scanned pages, not document length.

### Scaling to long PDFs

OCR is page-bounded: each Tesseract worker handles one page at a time
so per-process RAM stays near-constant. Peak RAM is `jobs` × per-page
footprint — bounded by CPU-core count, not by document length. Wall
clock is roughly linear in pages.

Reference rate: **~1-2 s/page wall-clock** with ocrmypdf's default
parallelism on a multi-core CPU. The 32-page PR #26 smoke test landed
at the fast end (25 s end-to-end ≈ 0.8 s/page on a fast multi-core dev
box).

| Pages | OCR wall-clock | Notes |
|-------|----------------|-------|
| < 50  | under 2 min    | unnoticeable |
| 50-200 | 1-7 min       | "this'll take a minute" territory |
| 200-500 | 5-20 min     | brew coffee |
| 500-1000 | 15-35 min   | dedicated step recommended |
| 1000+ | 30 min+        | run OCR independently, ear-check sample text, then synth |

ocrmypdf 17.x uses all available CPU cores by default
(`multiprocessing.cpu_count()`), so a multi-core box parallelises page
jobs up to the per-page Tesseract bottleneck (~8 effective jobs in
practice). On a long source, the dominant cost is still per-page
Tesseract; CPU-core count helps but doesn't change the order of
magnitude.

Disk-side: ocrmypdf writes intermediate PNGs into the OS temp dir.
Rough order of magnitude: up to 30 MB per scanned page, so a 1000-page
source can take tens of GB in TEMP before the OCR'd output is finalised.
Closing the app during OCR deletes these pictures; any that Tesseract still
has open go at a start of the app two days later or more. If `TEMP` is on a small partition, set `TMPDIR` to a
roomier location BEFORE invoking `parse_pdf`. Cache files in
`.local/ocr/cache/<sha256>.pdf` add another source-PDF's worth of
disk (~the same size as the input).

### What the user sees during a long OCR

The log and the status line say that scanned pages are being read and that
it can take several minutes. The work runs on a thread, so the window stays
alive and Cancel works. With Chatterbox the text is read before the engine
starts; the engine's own Python has no OCR.

Choosing a file, the time estimate and the disk check never start OCR. They
use `parse_book(..., ocr=False)`.

### Cancellation and resume on long runs

ocrmypdf is a synchronous Python call inside `_run_ocr_fallback`. If
the user presses Cancel, the app is free at once and the pass finishes in
the background, so its result is cached. If the process is killed, only a
`.part.pdf` file is left behind, which is never reused. No
per-page checkpointing — restart re-OCRs from page 1. For multi-hour
sources, split OCR into its own dedicated step so a synth-time crash
doesn't cost the OCR pass: run OCR explicitly first (e.g. via
`ocrmypdf` on the command line, or any pre-OCR'd PDF you supply),
then feed the already-OCR'd PDF into `audiobookmaker-cli convert`,
which will skip the OCR fallback because PyMuPDF can now extract
text directly.

## 11. Known deferred work

These are intentional Phase 1 omissions. They are listed here so future
sessions don't try to "fix" them again without context.

- **The time estimate and the disk check skip OCR.** They pass `ocr=False`,
  so a fully scanned PDF has no estimate until Convert has read it.
- **No OCR-confidence filtering.** Tesseract emits confidence scores
  per word; we currently use every word it emits. If real-world OCR
  garbage starts producing false chapter headings (the
  `_looks_like_heading` regex is lenient), add a confidence floor at
  the page-text level before `_split_into_chapters` runs. Defer until
  a concrete failure surfaces.

## 12. AI-session checklist — before touching this code

- Did `is_ocr_available()` change behaviour? Run
  `python -m pytest tests/test_ocr_fallback.py -q` — both
  `TestOCRTriggering` and `TestOCRPathResolver` cover the contract.
- Did the spec's `datas[]` still include `tessdata/configs/`? The
  configs subdir is the silent-failure-magnet; check
  [audiobookmaker.spec:259](../audiobookmaker.spec#L259) is intact.
- Does the workflow's `tessdata_fast 4.1.0` pin still verify? The
  SHA-256 lines at
  [build-release.yml:115](../.github/workflows/build-release.yml#L115)
  must match the upstream files at that tag. If the tag moves, both
  the tag string and both SHAs change together.
- Does `parse_book` still take `ocr_language=` and `ocr_cache_dir=`
  kwargs? Any new caller of `parse_book` should pass `ocr_language`
  derived from `tesseract_lang_for(cfg.language)` (or a hardcoded
  language in the single-language launcher case).
- Is `setup_ocr_path()` still called from `src/main.py` before any
  GUI / parser code runs? Without it the bundled binaries aren't on
  PATH and ocrmypdf's Tesseract subprocess call fails.
- Did the `ocrmypdf` pin in `requirements.txt` move? `ocrmypdf` renamed
  public API entry points between 16.x and 17.x; a blind major bump
  risks breaking `_run_ocr_fallback` silently. Re-run the test suite
  AND a real-PDF smoke test before bumping past 17.x.
