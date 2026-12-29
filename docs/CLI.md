# AudiobookMaker — command-line interface

The `audiobookmaker-cli` command converts books to speech, manages voices and
engines, and exposes every conversion capability that the GUI provides —
without a window.

> **Why the hyphen?** The installed Windows app ships `AudiobookMaker.exe`. On
> the case-insensitive Windows filesystem that exe shadows a bare
> `audiobookmaker.exe` console script on PATH, so typing `audiobookmaker ...`
> can silently launch the GUI on machines that have both installed. The
> hyphenated `audiobookmaker-cli` has no such collision. A back-compat
> `audiobookmaker` script is still registered for users who only have the
> dev tree on PATH, but every example in this document uses the safe form.

---

## Quick start

From a clone of the repo: install, verify that it works, and convert your first
book.

```bash
pip install -r requirements.txt
pip install -e .
audiobookmaker-cli doctor
audiobookmaker-cli convert book.pdf
```

`doctor` checks that ffmpeg is on the PATH, that at least one TTS engine is
ready, and that you have free disk space. If everything is green you are
ready to convert.

The output MP3 lands in the configured output directory. In dev mode
(running from source) the default is `.local/audiobooks/` inside the repo.
In frozen mode (installed `.exe`) the default is next to the running
executable. Either way, the exact path is printed on the last line of the
output.

---

## Installation

### From source (recommended for developers)

Clone the repo and install in editable mode:

```bash
git clone https://github.com/MikkoNumminen/AudiobookMaker
cd AudiobookMaker
pip install -r requirements.txt
pip install -e .
```

The first line installs the packages the app needs, the second one the command.
The `audiobookmaker-cli` console script (and the back-compat `audiobookmaker`
alias) is registered by `pyproject.toml`. After installation both are on your
PATH so you can run them from any directory.

### Standalone binary

Every release has a Windows zip that needs neither Python nor ffmpeg:
`AudiobookMaker-CLI-<version>-windows-x64.zip` on the
[releases page](https://github.com/MikkoNumminen/AudiobookMaker/releases).
Unpack it into a folder of its own and add that folder to your PATH.

The program in it is called `audiobookmaker.exe`, so write `audiobookmaker`
where this page says `audiobookmaker-cli`. The installed app's program has the
same name on Windows. If both folders are on the PATH, the one that comes first
is started.

---

## Common workflows

### 1. Convert one book end-to-end with the default engine

```bash
audiobookmaker-cli convert book.epub
```

AudiobookMaker reads the engine, language, and voice from
`~/.audiobookmaker/config.json`. On a fresh install the engine defaults to
`edge` (Edge-TTS, no GPU needed, no extra install). The output path is
printed when synthesis finishes.

Override any setting for a single run without changing your saved config:

```bash
audiobookmaker-cli convert book.epub --engine piper --language fi --voice fi_FI-harri-medium
```

Chatterbox supports both Finnish (Isoäiti) and English (Grandmom). The voice
id is `grandmom` for both — only `--language` differs:

```bash
# Finnish Grandmom (Isoäiti)
audiobookmaker-cli convert book.txt --engine chatterbox_grandmom --language fi

# English Grandmom voice
audiobookmaker-cli convert book.txt --engine chatterbox_grandmom --language en
```

### 2. A/B test engines with `sample`

`sample` synthesizes only the first ~500 characters of a book — enough to
hear what an engine sounds like without waiting for a full run.

```bash
audiobookmaker-cli sample book.pdf --engine edge --output edge.mp3
audiobookmaker-cli sample book.pdf --engine piper --output piper.mp3
```

Each call adds `_sample` to the output name, so this makes `edge_sample.mp3`
and `piper_sample.mp3`. Without `--output` both calls write the same
`<book-stem>_sample.mp3`. Compare the two files in any audio player.

### 3. Switch the default engine via `config set`

Set your preferred engine once so every subsequent `convert` call uses it
without extra flags:

```bash
audiobookmaker-cli config set engine_id piper
audiobookmaker-cli config set language fi
audiobookmaker-cli config show
```

From this point `audiobookmaker-cli convert book.epub` uses Piper without any
`--engine` flag.

To check what your active config is in a shell script:

```bash
audiobookmaker-cli config show --quiet
# Output: one key=value line per field
```

### 4. Batch convert a folder

`audiobookmaker-cli convert` takes one file at a time, but a shell loop covers
a whole folder:

```bash
# bash / zsh
for f in ~/books/*.epub; do
    audiobookmaker-cli convert "$f" --quiet
done
```

```powershell
# PowerShell
Get-ChildItem ~/books -Filter *.epub | ForEach-Object {
    audiobookmaker-cli convert $_.FullName --quiet
}
```

`--quiet` suppresses the per-chunk progress lines and prints only the final
output path, which makes the batch output readable. Warnings about missing
speech, and the reason when a run fails, still go to stderr.

Windows PowerShell 5.1 reads a program's output in the console's own code page,
so a captured path with letters such as ä or ö comes out garbled. The `--json`
output is safe there:

```powershell
$done = audiobookmaker-cli convert book.pdf --json | ConvertFrom-Json | Where-Object kind -eq done
$done.output_path
```

### 5. Stream `--json` progress through jq

Every synthesis subcommand accepts `--json`, which emits one JSON object per
line (NDJSON). This lets you pipe progress events into any JSON-aware tool.

Show only the percentage done as synthesis runs:

```bash
audiobookmaker-cli convert book.pdf --json | jq -r 'select(.kind=="chunk") | "\(.total_done)/\(.total_chunks)"'
```

Wait for completion and print the output path:

```bash
out=$(audiobookmaker-cli convert book.pdf --json | jq -r 'select(.kind=="done") | .output_path')
echo "Written to: $out"
```

### 6. Import and use a voice pack

Install a pack you built (or received) with `packs import`, then pass it to
`convert` with `--voice-pack`:

```bash
# Install from a folder…
audiobookmaker-cli packs import /path/to/my_voice_pack/

# …or from a portable .abvpack.zip someone sent you
audiobookmaker-cli packs import /path/to/my_voice.abvpack.zip

# Use it in a conversion (pack name or full path both work)
audiobookmaker-cli convert book.txt --engine chatterbox_grandmom --voice-pack my_voice_pack
```

`packs import` copies the pack into the app's pack store and validates its
metadata. It accepts either a pack folder or a `.abvpack.zip` archive. After
that, `--voice-pack <name>` selects it by the slug shown in `packs list`.
Without the flag, a pack you chose as the Voice in the app is used.

To move a voice to another machine, bundle an installed pack into a single
shareable file with `packs export`:

```bash
# Writes my_voice.abvpack.zip in the current directory
audiobookmaker-cli packs export my_voice

# …or choose where it goes
audiobookmaker-cli packs export my_voice --out /path/to/send/my_voice.zip
```

Send that `.zip` to the other machine and `packs import` it there. The pack
carries only the voice layer (a reference clip or LoRA adapter), not the
multi-gigabyte base TTS weights — those download automatically on first use.

---

## Subcommand reference

Each subcommand has its own `--help`. The table below is a quick index;
the auto-generated detail follows.

| Subcommand | What it does |
|---|---|
| `convert INPUT` | Convert a PDF, EPUB, TXT, or DOCX file to an MP3 audiobook |
| `sample INPUT` | Synthesize the first ~500 characters as a quick quality check |
| `preview TEXT` | Speak a short string through the system audio output (no file saved) |
| `voices list` | List all voices across installed engines, with optional filters |
| `engines list` | List all registered TTS engines and their availability |
| `engines install ID` | Download and install a TTS engine |
| `engines repair ID` | Repair a broken/drifted engine by force-reinstalling its pinned versions |
| `engines remove ID` | Remove an installed engine's assets |
| `engines check ID` | Report whether a specific engine is ready to use |
| `packs list` | List installed voice packs |
| `packs import SOURCE` | Validate and install a voice pack from a folder or .abvpack.zip |
| `packs export SLUG` | Bundle an installed voice pack into a portable .abvpack.zip |
| `packs remove SLUG` | Delete an installed voice pack |
| `packs info SLUG` | Print metadata for an installed voice pack |
| `config show` | Print all persistent config fields (or one field) |
| `config set KEY VALUE` | Set one config field and save |
| `config reset` | Reset config (or one field) to defaults |
| `config path` | Print the path to the config file |
| `update check` | Query GitHub Releases for a newer version |
| `update apply` | Show where to get the latest version and how to install it |
| `doctor` | Run system health checks and report engine readiness |

> **GPU required for Chatterbox.**
> `engines install chatterbox_grandmom` requires an NVIDIA GPU with at least 6 GB
> VRAM and a CUDA 12-compatible driver. On Mac or on machines without an
> NVIDIA GPU, the install command will refuse to run. All other engines
> (`edge`, `piper`) work without a GPU.

<!-- BEGIN_GENERATED_REFERENCE -->
<!-- This block is auto-generated by scripts/render_cli_help.py.
     Do not edit by hand; edit the argparse parsers and re-run the
     renderer (or the pre-commit hook will re-run it for you). -->
### `audiobookmaker-cli convert`

**Aliases:** `c`

Convert a book file (PDF, EPUB, TXT, or DOCX) to an MP3 audiobook.

| Flag | Description |
|------|-------------|
| `INPUT` | Path to a PDF, EPUB, TXT, or DOCX file, or '-' to read from stdin. When '-' is used, --input-format must also be provided. |
| `--engine ID` | TTS engine to use (e.g. edge, piper, chatterbox_grandmom). Default from config; fallback: edge. Env: AUDIOBOOKMAKER_ENGINE. |
| `--language LANG` | Language code (e.g. fi, en). The Language picker in the GUI exposes fi + en; other codes route through to the engine, which will reject anything it doesn't speak. Default from config; fallback: auto-detect from locale. Env: AUDIOBOOKMAKER_LANGUAGE. |
| `--voice ID` | Voice id (engine-specific). Default: engine's default voice for the chosen language. Env: AUDIOBOOKMAKER_VOICE. |
| `--output PATH` | Output MP3 path. With --output-mode per-chapter this is a directory that receives one MP3 per chapter; with the default --output-mode single it is a single MP3 file. Default: <output_dir>/<book-stem>.mp3. Env: AUDIOBOOKMAKER_OUTPUT. |
| `--speed KEYWORD` | Playback speed. One of: slow (-25%%), normal (+0%%), fast (+25%%), xfast (+50%%). Engines that do not support speed control ignore this flag. Default from config (GUI Speed setting); fallback: normal. Env: AUDIOBOOKMAKER_SPEED. |
| `--voice-description TEXT` | Free-text voice style prompt for engines that support it (e.g. 'a warm baritone elderly male voice'). Ignored by engines that do not support voice descriptions. Default from config (GUI Voice style field). Env: AUDIOBOOKMAKER_VOICE_DESCRIPTION. |
| `--input-format FMT` | File format when reading from stdin ('-'). Required when INPUT is '-'; not valid otherwise. Choices: pdf, epub, txt, docx. |
| `--ref-audio PATH` | Reference audio file for voice-cloning engines. |
| `--voice-pack PACK` | Voice pack: the name from 'packs list', or a pack folder (Chatterbox only). Default: the pack chosen in the app. |
| `--chunk-chars N` | Characters per synthesis chunk (Chatterbox only; 100 to 450, default: the one set in the app, 300 at first). |
| `--dry-run` | Print what would happen without synthesizing. |
| `--overwrite MODE` | What to do when output already exists. 'replace' (default): overwrite the output file, reuse cached chunks. 'skip': exit 0 immediately if the finished audiobook exists; nothing is synthesized. Useful in batch loops. 'fresh': make every chunk again instead of reusing cached ones; overwrite the output file. With one MP3 per chapter, a run that was cut off goes on after its last finished chapter, unless 'fresh' is given. |
| `--output-mode MODE` | Output mode: 'single' (one combined MP3) or 'per-chapter' (one MP3 per chapter in a directory). Per-chapter is currently only supported with the Edge-TTS engine. Default from config; fallback: single. Env: AUDIOBOOKMAKER_OUTPUT_MODE. |
| `--json` | Emit one ProgressEvent per line (NDJSON); see docs/CLI.md for the event schema. |
| `--quiet` | Suppress progress; print only the final output path (or directory in per-chapter mode). |

**Example:**

```bash
audiobookmaker-cli convert mybook.pdf --engine edge --language en
```

---

### `audiobookmaker-cli sample`

**Aliases:** `s`

Convert the first ~500 characters of a book to MP3 as a quick quality check before running the full conversion.

| Flag | Description |
|------|-------------|
| `INPUT` | Path to a PDF, EPUB, TXT, or DOCX file, or '-' to read from stdin. When '-' is used, --input-format must also be provided. |
| `--engine ID` | TTS engine to use (e.g. edge, piper, chatterbox_grandmom). Default from config; fallback: edge. Env: AUDIOBOOKMAKER_ENGINE. |
| `--language LANG` | Language code (e.g. fi, en). The Language picker in the GUI exposes fi + en; other codes route through to the engine, which will reject anything it doesn't speak. Default from config; fallback: auto-detect from locale. Env: AUDIOBOOKMAKER_LANGUAGE. |
| `--voice ID` | Voice id (engine-specific). Default: engine's default voice for the chosen language. Env: AUDIOBOOKMAKER_VOICE. |
| `--output PATH` | Output MP3 path. With --output-mode per-chapter this is a directory that receives one MP3 per chapter; with the default --output-mode single it is a single MP3 file. Default: <output_dir>/<book-stem>.mp3. Env: AUDIOBOOKMAKER_OUTPUT. |
| `--speed KEYWORD` | Playback speed. One of: slow (-25%%), normal (+0%%), fast (+25%%), xfast (+50%%). Engines that do not support speed control ignore this flag. Default from config (GUI Speed setting); fallback: normal. Env: AUDIOBOOKMAKER_SPEED. |
| `--voice-description TEXT` | Free-text voice style prompt for engines that support it (e.g. 'a warm baritone elderly male voice'). Ignored by engines that do not support voice descriptions. Default from config (GUI Voice style field). Env: AUDIOBOOKMAKER_VOICE_DESCRIPTION. |
| `--input-format FMT` | File format when reading from stdin ('-'). Required when INPUT is '-'; not valid otherwise. Choices: pdf, epub, txt, docx. |
| `--ref-audio PATH` | Reference audio file for voice-cloning engines. |
| `--voice-pack PACK` | Voice pack: the name from 'packs list', or a pack folder (Chatterbox only). Default: the pack chosen in the app. |
| `--chunk-chars N` | Characters per synthesis chunk (Chatterbox only; 100 to 450, default: the one set in the app, 300 at first). |
| `--dry-run` | Print what would happen without synthesizing. |
| `--overwrite MODE` | What to do when the sample output already exists. 'replace' (default): overwrite. 'skip': exit 0 immediately without synthesizing. 'fresh': make every chunk again. |
| `--output-mode MODE` | Output mode: 'single' (one combined MP3) or 'per-chapter' (one MP3 per chapter in a directory). Per-chapter is currently only supported with the Edge-TTS engine. Default from config; fallback: single. Env: AUDIOBOOKMAKER_OUTPUT_MODE. |
| `--json` | Emit one ProgressEvent per line (NDJSON); see docs/CLI.md for the event schema. |
| `--quiet` | Suppress progress; print only the final output path. |

**Example:**

```bash
audiobookmaker-cli sample mybook.epub --engine chatterbox_grandmom --language fi
```

---

### `audiobookmaker-cli preview`

**Aliases:** `p`

Synthesize a short text string and play it through the system audio output. Nothing is saved to disk.

| Flag | Description |
|------|-------------|
| `TEXT` | The text to speak, or '-' to read text from stdin. |
| `--engine ID` | TTS engine to use (e.g. edge, piper, chatterbox_grandmom). Default from config; fallback: edge. Env: AUDIOBOOKMAKER_ENGINE. |
| `--language LANG` | Language code (e.g. fi, en). The Language picker in the GUI exposes fi + en; other codes route through to the engine, which will reject anything it doesn't speak. Default from config; fallback: auto-detect from locale. Env: AUDIOBOOKMAKER_LANGUAGE. |
| `--voice ID` | Voice id (engine-specific). Default: engine's default voice for the chosen language. Env: AUDIOBOOKMAKER_VOICE. |
| `--output PATH` | Output MP3 path. With --output-mode per-chapter this is a directory that receives one MP3 per chapter; with the default --output-mode single it is a single MP3 file. Default: <output_dir>/<book-stem>.mp3. Env: AUDIOBOOKMAKER_OUTPUT. |
| `--speed KEYWORD` | Playback speed. One of: slow (-25%%), normal (+0%%), fast (+25%%), xfast (+50%%). Engines that do not support speed control ignore this flag. Default from config (GUI Speed setting); fallback: normal. Env: AUDIOBOOKMAKER_SPEED. |
| `--voice-description TEXT` | Free-text voice style prompt for engines that support it (e.g. 'a warm baritone elderly male voice'). Ignored by engines that do not support voice descriptions. Default from config (GUI Voice style field). Env: AUDIOBOOKMAKER_VOICE_DESCRIPTION. |
| `--no-play` | Synthesize only — do not play audio. Prints the tempfile path on stdout. The caller is responsible for deleting the file. |
| `--json` | Emit one ProgressEvent per line (NDJSON); see docs/CLI.md for the event schema. |
| `--quiet` | Suppress progress; print only the tempfile path (with --no-play) or nothing (when audio is played and the file is deleted). |

**Example:**

```bash
audiobookmaker-cli preview "This is a quick preview."
```

---

### `audiobookmaker-cli voices list`

List voices across all engines, or filtered by engine / language.

| Flag | Description |
|------|-------------|
| `--engine ID` | Filter to voices of a specific engine (e.g. edge, piper, chatterbox_grandmom). |
| `--language LANG` | Filter to voices for a specific language (fi or en). |
| `--json` | Emit one voice object per line (NDJSON) with fields: engine, id, language, gender, display_name. |
| `--quiet` | Print only voice ids, one per line. |

**Example:**

```bash
audiobookmaker-cli voices list --language fi
```

---

### `audiobookmaker-cli engines list`

| Flag | Description |
|------|-------------|
| `--installed-only` | Only show engines that are currently available. |
| `--json` | Emit one engine object per line (NDJSON) with fields: id, display_name, available, reason. |
| `--quiet` | Print only engine ids, one per line. |

**Example:**

```bash
audiobookmaker-cli engines list --installed-only
```

---

### `audiobookmaker-cli engines install`

| Flag | Description |
|------|-------------|
| `ID` | Engine id (e.g. piper, chatterbox_grandmom). |
| `--yes` | Skip prompts. |
| `--json` | Emit one progress object per line (NDJSON) with fields: kind, step, total_steps, step_label, percent, message, error, done. |
| `--quiet` | Suppress progress; print only the final result. |

**Example:**

```bash
audiobookmaker-cli engines install chatterbox_grandmom
```

---

### `audiobookmaker-cli engines repair`

| Flag | Description |
|------|-------------|
| `ID` | Engine id (e.g. chatterbox_grandmom). |
| `--yes` | Skip prompts. |
| `--json` | Emit one progress object per line (NDJSON) with fields: kind, step, total_steps, step_label, percent, message, error, done. |
| `--quiet` | Suppress progress; print only the final result. |

**Example:**

```bash
audiobookmaker-cli engines repair chatterbox_grandmom
```

---

### `audiobookmaker-cli engines remove`

| Flag | Description |
|------|-------------|
| `ID` | Engine id to remove. |
| `--yes` | Skip confirmation. |
| `--models` | Also delete the engine's downloaded model files. |
| `--json` | Emit a single result object with fields: ok, id. Also bypasses the interactive confirmation prompt. |
| `--quiet` | Suppress the removal confirmation message. |

**Example:**

```bash
audiobookmaker-cli engines remove piper --yes
```

---

### `audiobookmaker-cli engines check`

| Flag | Description |
|------|-------------|
| `ID` | Engine id to check. |
| `--json` | Emit a single check object with fields: id, display_name, available, reason. |
| `--quiet` | Suppress detail; print only "available" or nothing (uses exit code). |

**Example:**

```bash
audiobookmaker-cli engines check chatterbox_grandmom
```

---

### `audiobookmaker-cli packs list`

| Flag | Description |
|------|-------------|
| `--json` | Emit one pack object per line (NDJSON) with fields: slug, name, language, tier, path. |
| `--quiet` | Print only pack slugs, one per line. |

**Example:**

```bash
audiobookmaker-cli packs list
```

---

### `audiobookmaker-cli packs import`

| Flag | Description |
|------|-------------|
| `SOURCE` | Source pack directory or .abvpack.zip archive. |
| `--replace` | Replace the pack if it is already installed. |
| `--json` | Emit a single result object with fields: ok, slug, path. |
| `--quiet` | Print only the installed path on success. |

**Example:**

```bash
audiobookmaker-cli packs import ./mypack/
```

---

### `audiobookmaker-cli packs export`

| Flag | Description |
|------|-------------|
| `SLUG` | Pack slug (folder name). |
| `--out FILE` | Output archive path, or a folder to put it in (default: <slug>.abvpack.zip in the current directory). |
| `--json` | Emit a single result object with fields: ok, slug, path. |
| `--quiet` | Print only the written archive path on success. |

**Example:**

```bash
audiobookmaker-cli packs export mypack --out ./mypack.abvpack.zip
```

---

### `audiobookmaker-cli packs remove`

| Flag | Description |
|------|-------------|
| `SLUG` | Pack slug (folder name). |
| `--yes` | Skip confirmation prompt. |
| `--json` | Emit a single result object with fields: ok, slug. Also bypasses the interactive confirmation prompt. |
| `--quiet` | Suppress the removal confirmation message. |

**Example:**

```bash
audiobookmaker-cli packs remove mypack --yes
```

---

### `audiobookmaker-cli packs info`

| Flag | Description |
|------|-------------|
| `SLUG` | Pack slug (folder name). |
| `--json` | Emit a single metadata object (all fields from pack manifest plus slug and path). |
| `--quiet` | Print compact metadata (same as default; --quiet is a no-op for this subcommand). |

**Example:**

```bash
audiobookmaker-cli packs info mypack
```

---

### `audiobookmaker-cli config show`

| Flag | Description |
|------|-------------|
| `KEY` | Field name to show. Omit to show all fields. |
| `--json` | Emit the entire config as a single JSON object (or a one-key object when KEY is given). |
| `--quiet` | Print one key=value line per field with shell-safe quoting (or the bare value when KEY is given). |

**Example:**

```bash
audiobookmaker-cli config show engine_id
```

---

### `audiobookmaker-cli config set`

| Flag | Description |
|------|-------------|
| `KEY` | Field name. |
| `VALUE` | New value. |
| `--json` | Emit a single result object with fields: key, value. |
| `--quiet` | Suppress output; exit code indicates success. |

**Example:**

```bash
audiobookmaker-cli config set engine_id piper
```

---

### `audiobookmaker-cli config reset`

| Flag | Description |
|------|-------------|
| `KEY` | Field name to reset. Omit to reset entire config. |
| `--json` | Emit a single result object with fields: key, value (or status for full reset). |
| `--quiet` | Suppress output; exit code indicates success. |

**Example:**

```bash
audiobookmaker-cli config reset engine_id
```

---

### `audiobookmaker-cli config path`

| Flag | Description |
|------|-------------|
| `--json` | Emit a single object with field: path. |
| `--quiet` | Print only the config file path (same as default; --quiet is a no-op here). |

**Example:**

```bash
audiobookmaker-cli config path
```

---

### `audiobookmaker-cli update check`

Query GitHub Releases and report whether this build is current.

| Flag | Description |
|------|-------------|
| `--json` | Emit a single object with fields: current_version, latest_version, update_available, release_url. |
| `--quiet` | Suppress detail; print only the latest version when an update is available, or nothing when already up to date. |

**Example:**

```bash
audiobookmaker-cli update check
```

---

### `audiobookmaker-cli update apply`

Say where to download the latest version and how to install it.

| Flag | Description |
|------|-------------|
| `--json` | Emit a single object with fields: current_version, latest_version, update_available, release_url, message. |
| `--quiet` | Print only the download page when an update is available, or nothing when already up to date. |

**Example:**

```bash
audiobookmaker-cli update apply
```

---

### `audiobookmaker-cli doctor`

Run system health checks and report which engines are ready.

| Flag | Description |
|------|-------------|
| `--json` | Emit one check object per line (NDJSON) with fields: name, status, required, detail; followed by a summary object with fields: kind, status, required_missing, exit_code. |
| `--quiet` | Print only "doctor: OK" or "doctor: FAIL — required components missing". |

**Example:**

```bash
audiobookmaker-cli doctor
```

---

### `audiobookmaker-cli report-bug`

Build a GitHub 'new issue' URL pre-filled with app version, OS, and active engine, then open it in the default browser.

| Flag | Description |
|------|-------------|
| `--json` | Emit one JSON object per line (NDJSON). |
| `--quiet` | Suppress progress; print only the final result. |
| `--print` | Print the URL to stdout without opening a browser. |

**Example:**

```bash
audiobookmaker-cli report-bug --print
```
<!-- END_GENERATED_REFERENCE -->

---

## Exit codes

Every subcommand follows this table.

| Code | Meaning |
|------|---------|
| 0 | Success |
| 1 | Bad input or validation failure |
| 2 | Missing dependency (engine not installed, ffmpeg absent, disk too full), or a command line that could not be understood |
| 3 | User cancelled (Ctrl-C or answered "N" at a prompt) |
| 4 | Runtime failure (network, GPU, synthesis error) |
| 5 | Unexpected internal error |

`engines check` is an exception: it exits 2 when the engine is not available,
not because a dependency is broken but because the check itself is the
question. Use it in scripts to guard conditional installs:

```bash
audiobookmaker-cli engines check piper || audiobookmaker-cli engines install piper --yes
```

---

## Configuration

AudiobookMaker stores user preferences in `~/.audiobookmaker/config.json`.
The GUI and the CLI read and write the same file, so changing a setting in
one surface affects the other.

### Reading and writing config

```bash
# Show everything
audiobookmaker-cli config show

# Show one field
audiobookmaker-cli config show engine_id

# Set the default engine
audiobookmaker-cli config set engine_id piper

# Reset one field to its built-in default
audiobookmaker-cli config reset engine_id

# Reset everything
audiobookmaker-cli config reset

# Find the file
audiobookmaker-cli config path
```

### Environment variable overrides

Each flag that participates in the precedence chain has a corresponding
`AUDIOBOOKMAKER_*` environment variable. Set these in your shell profile or
in a process supervisor to override config without editing the JSON file.

| Flag | Env var |
|------|---------|
| `--engine` | `AUDIOBOOKMAKER_ENGINE` |
| `--language` | `AUDIOBOOKMAKER_LANGUAGE` |
| `--voice` | `AUDIOBOOKMAKER_VOICE` |
| `--output` | `AUDIOBOOKMAKER_OUTPUT` |
| `--output-mode` | `AUDIOBOOKMAKER_OUTPUT_MODE` |
| `--speed` | `AUDIOBOOKMAKER_SPEED` |
| `--voice-description` | `AUDIOBOOKMAKER_VOICE_DESCRIPTION` |

### Precedence

Highest priority wins:

1. Command-line flag (e.g. `--engine chatterbox_grandmom`)
2. Environment variable (e.g. `AUDIOBOOKMAKER_ENGINE=chatterbox_grandmom`)
3. Persisted config (`~/.audiobookmaker/config.json`)
4. Built-in default (`edge` for engine; for language, `fi` on a Finnish system
   and `en` elsewhere, as in the app)

A saved voice is only used with the engine and language it belongs to. With
`--language en`, a saved Finnish voice or voice pack gives way to the engine's
English default.

What the app has saved as the voice counts only when the command names none. A
saved reference recording comes before the saved voice, as in the app, and the
command says so. `--voice`, `--voice-pack` and `--ref-audio` switch it off.

`config set` accepts only values the app can use, and refuses to write over a
`config.json` it cannot read.

This means you can set a global default in config, override it per-session
with an env var, and override that further with a CLI flag for a single run.

### Script-friendly config reads

`config show --quiet` emits one `key=value` line per field with
shell-safe quoting. Values containing spaces or special characters are
wrapped in single quotes:

```bash
eval "$(audiobookmaker-cli config show --quiet)"
echo "Current engine: $engine_id"
```

---

## JSON output

Pass `--json` to any synthesis or list subcommand to get NDJSON output
(one JSON object per line, flushed immediately). This is designed for
piping into `jq`, logging to a file, or consuming from another process.

The event shape matches the `ProgressEvent` dataclass from
[`src/launcher_bridge.py`](src/launcher_bridge.py):

```json
{"kind": "chunk", "raw_line": "chunk 12/340", "output_path": null, "total_done": 12, "total_chunks": 340, "chapter_idx": 0, "chapter_total": 1, "chunk_idx": 12, "chunk_total": 340, "elapsed_s": 14.2, "eta_s": 383.0, "rtf": 0.11, "returncode": null, "text": null}
```

Event kinds:

| Kind | When |
|------|------|
| `log` | Informational message |
| `chunk` | One synthesis chunk completed |
| `chunk_skipped` | The engine could not speak a chunk, so its text is missing from the MP3; `text` has the start of it |
| `chapter_start` | A chapter is starting |
| `chapter_done` | A chapter finished |
| `full_done` | All chapters merged into the final MP3 |
| `done` | Synthesis complete; `output_path` is set |
| `skipped` | `--overwrite skip` short-circuited the run because `output_path` already existed; no synthesis happened, `output_path` is set to the existing file |
| `error` | The run failed; `raw_line` has the message. The exit code is 4, or 5 for an unexpected error |
| `exit` | Subprocess exited; `returncode` is set |

The `done` event carries the final output path:

```json
{"kind": "done", "output_path": "/home/user/.audiobookmaker/book.mp3", ...}
```

`--dry-run` with `--json` emits a single object describing what would
happen without synthesizing:

```json
{"dry_run": true, "kind": "convert", "input": "book.pdf", "engine": "edge", "language": "fi", "voice": null, "output": "/home/user/.audiobookmaker/book.mp3", "ref_audio": null, "voice_pack": null, "chunk_chars": null}
```

`voices list --json` and `engines list --json` emit one object per row
(same shape as the human-readable columns). `doctor --json` emits one
object per check.

---

## Out of scope / future work

The following capabilities exist in the repo but are not part of the
`audiobookmaker-cli` CLI surface described in this document.

**Voice-cloning pipeline.** The scripts under `scripts/` —
`voice_pack_analyze.py`, `voice_pack_export.py`, `voice_pack_train.py`,
`voice_pack_package.py` — are developer tools for creating new voice packs
from audio sources. They run directly as `python scripts/voice_pack_*.py`
and are documented separately. They are not wrapped under the
`audiobookmaker-cli` entry point.

---

## Appendix — Architecture and design rationale

This section is for maintainers who want to understand how the CLI is
structured and why.

### Why a separate CLI layer

The GUI is the primary surface for end users. A dedicated CLI serves three
additional audiences:

- **Power users and sysadmins.** Batch-converting a shelf of books without
  clicking through dialogs, or running on headless servers.
- **Pipeline integrators.** Feeding AudiobookMaker into a larger automation
  flow — cron jobs, Makefiles, other scripts.
- **Developers and testers.** Reproducing bugs, comparing engines, or
  running stress tests against the backend directly.

The CLI does not own synthesis logic. It is a presentation layer over the
same backend modules the GUI calls: `synthesis_orchestrator`,
`engine_registry`, `voice_pack`, `app_config`, `auto_updater`, and
`system_checks`. If the GUI fixes a bug, the CLI picks it up automatically.

### Module layout

```
src/cli/
  __init__.py
  __main__.py       entry point; dispatches subcommands
  _common.py        exit codes, shared flags, ProgressEvent printer
  convert.py        wraps synthesis_orchestrator
  sample.py         wraps sample_helpers + convert.run()
  preview.py        wraps engine.synthesize + _audio_player
  voices.py         reads engine_registry, calls list_voices
  engines.py        wraps src/engine_installer.py
  packs.py          wraps src/voice_pack/
  config.py         wraps src/app_config.py
  update.py         wraps src/auto_updater.py
  doctor.py         wraps src/system_checks.py + ffmpeg_path
```

Each module exposes `add_parser(subparsers)` and stores `run` as the
`func` default so `__main__.py` only needs to call `args.func(args)`.

### Subprocess vs. in-process engines

Edge-TTS and Piper run in-process via `synthesis_orchestrator.run_inprocess_synthesis()`.

Chatterbox (`chatterbox_grandmom`) runs as a subprocess because it requires a
separate virtualenv with PyTorch and an NVIDIA GPU. `convert.py` detects
which path to take via `engine.uses_subprocess` and dispatches accordingly.
The `preview` subcommand does not support subprocess engines — use `sample`
instead for a quick Chatterbox listen.

### Existing scripts

The scripts under `scripts/` that predate the CLI remain in place. They are
still the right tools for one-off diagnostics and ML pipeline stages. The
`audiobookmaker-cli` entry point wraps the user-facing conversion surface only.

Two earlier scripts have been removed because the CLI's `convert` now
covers their use cases: `scripts/generate_audiobook_parallel.py` (an
Edge-TTS parallel runner) and the repo-root `dev_qwen_tts.py` (an
abandoned Qwen3-TTS feasibility experiment).

### Versioning

The CLI ships under the same version string as the GUI
(`APP_VERSION` in [`src/auto_updater.py`](src/auto_updater.py)). One
version number, one set of engine semantics.
