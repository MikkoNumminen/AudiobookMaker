# State files, locks and recovery

What the app writes to disk to survive a crash, a cancel or an update, who
reads it, and what must stay true. Read this before you change Continue, the
chunk caches, the updater, cleanup or anything that deletes a file.

The code is the authority. Each row names the constant or function to search
for, so check there when a detail matters.

## Rules

1. **Delete only what is certainly ours.** A name pattern is not proof. Match
   the exact name the app makes, or read a record the app wrote.
2. **Write the new thing before you clear the old one.** This goes for jobs,
   audio and records. If the write fails, the old one stays.
3. **A finished file gets its name in one step.** Write to `part_path()` and
   call `move_into_place()` (`src/file_moves.py`). Never encode straight to
   the final name.
4. **Unreadable means unknown.** A record that cannot be read never permits a
   deletion, and it never stops the app from starting.
5. **"Cannot be played" can mean that ffmpeg is broken.** Call `can_decode()`
   before you treat a chunk as damaged.
6. **Compare files with `os.path.samefile`, not only by name.** `01_ALKU.mp3`
   and `01_Alku.mp3` are one file on Windows and macOS.
7. **The runner can be older than the app.** Do not add a runner flag that the
   app depends on. See "Engine runner version skew" in `CLAUDE.md`.

## Per user: `~/.audiobookmaker/`

| File | Written by | Meaning |
|---|---|---|
| `config.json` | `app_config.save` | Settings. An unreadable one is kept as `config.json.bak`. |
| `unfinished/<job>.json` | `job_state.start`, `save` | One job per unfinished book, at most `_JOBS_KEPT`. Continue reads these. |
| `last_job.json` | versions up to 3.24 | The single job of older versions. Still read. |
| `update_pending.json` | `_write_pending_marker` | An update was started, and to which version. |
| `update_result.json` | the update script | `{"running": true}`, then `{"exit_code": n}`. |
| `voice_rates.json` | `_remember_voice_rate` in the runner | How fast each voice usually speaks. A short text is checked against it. Safe to delete. |
| `logs/audiobookmaker.log` | `error_log` | Diagnostic log with three older copies. |

A job that says `running` but whose lock nobody holds belongs to a process
that died. `job_state.runs_elsewhere` is the check.

## Chatterbox work folder: `<Save to>/<book>/`

| File | Meaning |
|---|---|
| `.chunks/chunk_<key>.wav` | One spoken chunk. The key covers text, language, voice contents, sampling settings and engine version, never the position. |
| `chunk_order.json` | Which chunk comes where. The narration tools read it. |
| `.progress.json` | Finished chapters and totals. |
| `.source.json` | Which documents use this folder. With more than one, unused chunks are not swept. |
| `.skipped_chunks.json` | Chunks that are stand-in silence. They are tried again on the next run and never copied to another folder. |
| `.accepted_chunks.txt` | Chunks of unusual length that all retries failed to improve. Not judged again. A chunk whose retries were cut short by an error does not belong here. |
| `.delivered.json` | The MP3 that already has a copy under its Save to name. |
| `.chunk_stats.jsonl` | One line per synthesis attempt, discarded ones too. Do not average it. |

A run looks for chunks it needs in the other work folders too
(`_adopt_chunks_from_other_runs`), so a renamed or corrected book does not
start over. It links or copies them and never moves them. To test real
synthesis, use a text that was never converted before: a new folder is not
enough.

## Other engines

- **Edge-TTS** keeps its chunks in `%TEMP%/abm_edge_<digest>`. The digest covers
  text, voice, speed and volume. The folder goes away after a finished run and
  after 14 days (`_WORK_DIR_PREFIXES` in `src/tts_engine.py`).
- **One MP3 per chapter** uses `<name>_chapters/`. `.abm_unfinished.json` is
  there until the last chapter is made, `.abm_finished.json` after that.

## Locks

| Lock | Held by | Used for |
|---|---|---|
| `audiobookmaker-ml-subprocess` | the runner and the voice pack tools | One heavy GPU job per machine. The runner waits for its turn. |
| `AudiobookMaker_Busy` (mutex) | `BusyMark`: conversions, engine installs | No update and no engine change while one runs, in any window or the CLI. |
| `AudiobookMaker_Setup` (mutex) | the installer | No app start while files are being replaced. |
| `abm_job_<id>` | the window that runs the job | Tells a live job from a dead one. |
| `abm_out_<hash>` | a run | Two windows never pick the same output name. |

The system releases all of them when their process ends. Never replace one
with a file that holds a process id.

## An update, step by step

1. The app downloads the installer and checks its SHA-256.
2. `apply_update` writes `update_pending.json` and starts a script. The app
   ends itself. All paths go to the script through the environment, because
   `cmd.exe` breaks on letters such as `ä` and on `&` and `(` in a path.
3. The script writes `{"running": true}`, closes other windows of the app and
   runs the installer silently into the same folder.
4. The installer replaces the files. `build_stamp.txt` comes last, so a stamp
   that equals `APP_VERSION` proves a complete install.
5. The script writes the exit code and starts the app with `--installed`.
6. An app that is started without `--installed` while an update is running
   closes at once (`update_is_being_installed`). Otherwise it would lock the
   files.
7. `verify_pending_update` clears the marker, or keeps it and offers the
   visible installer.

The script that runs is the one of the **old** version. A fix to it helps
users only from the next update on, so the new installer has to cope with the
scripts of all released versions.

## Engine folder

`.install-incomplete` in the engine folder means that an install or a repair
has not passed its test, so the engine counts as not installed. Its Python is
deleted first on removal: an environment without a Python never looks usable.

## Cleanup at start

`src/cleanup.py` runs on every start without asking. It never runs the
uninstaller of an old copy, because that one shares its registry entry and
shortcuts with the current install. It deletes the old copy's `.exe`, its known
program files and `_internal`, and leaves everything else in the folder.

## When you change something here

| Change | Check |
|---|---|
| A new state file | Add it to a table above. Decide what an unreadable one means. |
| The chunk key | Old chunks must be found under their old keys (`_old_style_keys`), or users lose hours of work. |
| The update script or the installer | Update a complete build with the script of the last release in a throwaway folder and with another `AppId`. Unit tests do not show locked files. |
| Text handling | Try a long line of one repeated character. A rule with two parts that match the same dots took minutes on 3000 of them. |
| A test that needs ffmpeg | Skip it when ffmpeg is missing. The build machine has none when the tests run. |
| A test that waits for a window | It must also pass in the selection and order of `build-release.yml`, not only alone. |

Open points are in [`FINDINGS.md`](FINDINGS.md).
