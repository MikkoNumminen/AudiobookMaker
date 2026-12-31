# Findings and decided TODOs

One running log of everything development-relevant that turned up while
working on the repo: bugs found but not fixed yet, review findings that
were deferred, doc drift, workarounds, and TODOs that were agreed on.
If it would save the next person (or the next AI session) from finding
it again, it goes here.

How to use this file:

- **Add an entry** the moment something is found or decided. Do not
  wait for the fix. Give it the next free number.
- **Close an entry** by setting its status to `fixed` or `dropped` and
  naming the commit, PR, or reason. Leave it in place, so the history of
  why stays readable.
- **Keep it neutral and anonymous.** Entries describe how the code and
  pipeline behave, never the material that exposed it. Nothing about
  any source clip, recording, or text: no titles, names, URLs, paths,
  lengths, speech content, setting, or speaking style. Nothing about
  voice packs or voice banks either: no names, no contents. The
  copyright rule in `CLAUDE.md` applies here like everywhere else.
- **Keep it factual.** What was observed, where in the code, and what
  the fix or workaround is.

`TODO.md` is still the local, untracked scratch list. Anything that
becomes a real finding or an agreed TODO moves here.

Status values: `open`, `fixed`, `dropped`.

## Index

| # | Status | Area | Summary |
|---|---|---|---|
| F-001 | fixed | voice-pack train | Finnish adapters were trained on the wrong base model |
| F-002 | fixed | voice-pack train | Adapter metadata does not record which base it was trained on |
| F-003 | fixed | tests | Analyze CLI test uses the real machine-wide ML lock |
| F-004 | fixed | voice-pack analyze | Chunked analyze orchestrator is gone but docs and skill still use it |
| F-005 | fixed | voice-pack analyze | ECAPA without a speaker count can give every chunk its own speaker |
| F-006 | fixed | voice-pack export | Training data is dominated by 2-second ASR fragments |
| F-007 | fixed | synthesis | LoRA packs break down at the end of long chunks |
| F-008 | fixed | synthesis | Single takes with a LoRA pack sometimes drop words |
| F-009 | fixed | verification | Whisper writes dialect in standard Finnish |
| F-010 | fixed | runner logging | Runner INFO lines, including "adapter applied", are never shown |
| F-011 | fixed | resource lock | Synthesis scripts do not take the one-heavy-ML-process lock |
| F-012 | fixed | runner logging | The adapter load line reports base weights as missing |
| F-013 | fixed | cleanup | Removing an old install runs its uninstaller, which shares the current install's AppId |
| F-014 | fixed | fast decode | One input-caused error turns fast decode off for the rest of the run |
| F-015 | open | output | Chunk caches under old random `tmpXXXXXXXX` folders are never cleaned up |
| F-016 | open | update | The update that heals a garbled install folder shows one "Windows cannot find" box |
| F-017 | open | output | After the heal, a fresh Convert does not find caches left in the garbled folder |
| F-018 | fixed | resume | Continue neither restores nor checks the saved reference audio |
| F-019 | fixed | resume | The automatic retry does not check that its job is still the one to run |
| F-020 | fixed | GUI | The Speed dropdown has no effect on any engine |
| F-021 | fixed | GUI | The Chatterbox time estimate predates fast decode and is far too long |
| F-022 | fixed | docs | `docs/CLI.md` both documents `--speed` and calls it deferred |
| F-023 | fixed | runner | A failed write of `.progress.json` ends the whole conversion |
| F-024 | fixed | GUI | "One MP3 per chapter" in the GUI does not make one MP3 per chapter |
| F-025 | open | auto-update | Smaller leftovers from the 2026-12-27 auto-update review |
| F-026 | fixed | time estimate | The Finnish Chatterbox audio length estimate is about a fifth too short |
| F-027 | fixed | runner | A chapter of fewer than eight chunks can lose a sentence without a retry |
| F-028 | open | voice packs | Adapters trained with the old loss should be trained again |
| F-029 | open | OCR | After Cancel, another scanned book waits for the abandoned reading |
| F-030 | open | command line | ffmpeg reads the standard input of a shell loop as key presses |
| F-031 | open | command line | Smaller command line faults: late checks, silent defaults, exit codes |
| F-032 | open | GUI | Smaller window faults around updates, Continue and the engine page |
| F-033 | open | engines | Engine states that the app does not notice, and `[[...]]` in Piper |
| F-034 | open | runner | Trimming silence can cut soft sounds |
| F-035 | open | text recognition | Scans that are refused or skipped without the real reason |
| F-036 | open | parsers | Page layouts that are still read in the wrong order or not split |
| F-037 | open | normalizer (en) | English forms that are still read wrong |
| F-038 | open | normalizer (fi) | Finnish forms that are still read wrong |
| F-039 | open | developer tools | Voice pack and narration tools: weak checks |
| F-040 | open | GUI | Rare window faults from the last review before the release |
| F-041 | open | runner | A garbled clause of normal length is not noticed |
| F-042 | open | release build | Every release adds an empty line to the README |
| F-043 | open | runner (fi) | The default Finnish voice sinks and turns hoarse within every chunk |
| F-044 | open | runner (fi) | "Sh" at the start of a Finnish chunk is often garbled |

## Entries

### F-001: Finnish adapters were trained on the wrong base model

- **Status:** fixed in PR #212.
- **Found:** 2026-12-05.
- **What:** `scripts/voice_pack_train.py` always loaded the plain
  multilingual T3. `scripts/generate_chatterbox_audiobook.py` loads the
  Finnish T3 finetune for `--language fi` and then applies the adapter on
  top. The adapter carried the voice but dropped whole clauses. A
  reference-clip-only run of the same text kept every word.
- **Fix:** the trainer loads the same Finnish checkpoint at the same
  pinned revision for `--language fi`. A test keeps the constants in
  sync with the runner. Finnish packs trained before the fix should be
  retrained.

### F-002: Adapter metadata does not record which base it was trained on

- **Status:** fixed on branch `fix/voice-pack-train-base-metadata`. The run's
  `config.json` and `training.log` record `base_weights`, and
  `voice_pack_package.py` copies it into the pack's `base_model` unless
  `--base-model` is given. Packs from before the fix have no record.
- **Originally:** deferred from the PR #212 review.
- **What:** `TrainConfig.base_model` stays `chatterbox-multilingual` and
  no revision is recorded, so Finnish adapters from before and after
  F-001 look identical in `config.json` and pack `meta.yaml`.
- **Fix idea:** when `language == "fi"`, record the Finnish repo, file,
  and revision in the run config and carry it into the pack metadata.

### F-003: Analyze CLI test uses the real machine-wide ML lock

- **Status:** fixed on branch `fix/findings-quick-wins`. A session-scoped
  fixture in `tests/conftest.py` gives the lock a test-only default name.
- **What:** `tests/test_voice_pack_analyze.py::test_main_returns_zero_on_success`
  goes through `single_ml_subprocess_lock` for real. While any voice-pack
  train or synth runs on the same machine, the test exits 1 and the
  pre-commit hook fails.
- **Fix idea:** patch the lock in that test, as the other CLI tests do,
  or point the lock at a temp path.

### F-004: Chunked analyze orchestrator is gone but docs and skill still use it

- **Status:** fixed on branch `fix/findings-quick-wins`. The skill now
  describes manual slicing, and the audit record is marked superseded.
- **What:** `.claude/skills/voice-pack-finnish/SKILL.md` tells sessions
  to use `run_chunked_analyze` for long sources, and
  `docs/audits/chunked-analyze-threshold.md` describes
  `src/voice_pack_chunked_subproc.py` and `--chunked/--chunk-seconds/--workers`
  flags. None of these exist any more. `src/voice_pack/chunked.py` and
  `reconcile.py` (the pure planning parts) are still there.
- **Workaround used:** slice the 16 kHz WAV into 8 min pieces with
  ffmpeg, run `voice_pack_analyze.py` on each piece one at a time, then
  shift timestamps by the slice offset and merge.
- **Fix idea:** either restore a small orchestrator script on top of
  `chunked.py` + `reconcile.py`, or rewrite the skill and the audit doc
  to describe the manual slicing.

### F-005: ECAPA without a speaker count can give every chunk its own speaker

- **Status:** fixed on branch `fix/findings-ecapa-adapter-count`.
  `voice_pack_analyze.py` warns on stderr and in `report.md` when ecapa
  runs without `--num-speakers`, and when there are fewer than two chunks
  per speaker on average.
- **What:** `--diarizer ecapa` with no `--num-speakers` uses distance
  threshold clustering, which can give every chunk its own speaker on
  noisy input. Passing a speaker count avoids it. A small extra label
  can still be the same speaker, so labels are checked by transcript.
- **Fix idea:** always pass a speaker count to ECAPA (the skill already
  asks the operator for one), and have analyze warn when the number of
  speakers is close to the number of chunks.

### F-006: Training data is dominated by 2-second ASR fragments

- **Status:** fixed on branch `feat/export-join-fragments`:
  `voice_pack_export.py --join-fragments` applies the join below.
- **What:** the analyze step can emit long runs of segments that are
  exactly 2.0 s long, cut mid-sentence, and they can make up most of a
  dataset. Training on them is a likely cause of synthesis that stops
  early.
- **Workaround used:** join consecutive chunks when the gap is under
  0.35 s, the earlier chunk does not end a sentence, and the joined clip
  stays under 12 s. The retrained adapter kept whole sentences.

### F-007: LoRA packs break down at the end of long chunks

- **Status:** fixed on branch `feat/pack-max-chunk-chars`. Packs record
  `max_chunk_chars` in `meta.yaml` (120 by default for LoRA tiers, none
  for few-shot) and the runner lowers `--chunk-chars` to it. Packs made
  before the fix have no limit; repackage them or pass `--chunk-chars 120`.
  `scripts/voice_pack_say.py` still renders one line per generation.
- **What:** with a LoRA pack, a two-sentence chunk can end in garbled
  sound before the last word. The same text at `--chunk-chars 120` (one
  sentence per chunk) ended cleanly.
- **Fix idea:** let a voice pack declare a maximum chunk length in its
  metadata and have the runner respect it.

### F-008: Single takes with a LoRA pack sometimes drop words

- **Status:** fixed on branch `feat/runner-best-of-takes`. The runner
  has `--takes N`: every chunk is rendered N times, transcribed with
  faster-whisper, and the best match kept. Without faster-whisper (the
  shipped engine does not carry it) the run falls back to one take, so
  the GUI is unaffected. `scripts/voice_pack_say.py` does the same per line.
- **What:** single-sentence takes with a LoRA pack still lose the end
  of the sentence some of the time. Picking the best of 3 takes per
  sentence by transcript similarity gave complete results.
- **Fix idea:** a best-of-N mode in the runner for voice packs, scored
  by transcript coverage the same way Pass R already checks duration.

### F-009: Whisper writes dialect in standard Finnish

- **Status:** fixed on branch `feat/runner-best-of-takes`, as far as
  scoring goes. `src/take_scoring.py` compares letters instead of whole
  words, so a dialect word heard in standard form costs only the letters
  that differ, and `voice_pack_say.py` keeps the better of the line and its
  gloss. The recogniser itself still writes standard Finnish, so dialect is
  still judged by ear.
- **What:** faster-whisper large-v3 often rewrites dialect spellings as
  standard Finnish, so comparing a dialect synthesis against its dialect
  input text under-scores good takes. Long-context transcription keeps
  more dialect spellings than short clips do.
- **Workaround used:** keep a standard-Finnish version of the dialect
  test text and score transcripts against that. Judge the dialect itself
  by ear.

### F-010: Runner INFO lines are never shown

- **Status:** fixed on branch `fix/findings-quick-wins`. The adapter lines
  are printed, and a test checks they reach stdout.
- **What:** `scripts/generate_chatterbox_audiobook.py` logs
  "applying packaged LoRA adapter" and "adapter merged" at INFO, but no
  handler is configured, so they never reach the log. A run with an
  adapter cannot be told from one without it by reading the log.
- **Fix idea:** print those two lines like the rest of the runner's
  `[tts]` output.

### F-011: Synthesis scripts do not take the one-heavy-ML-process lock

- **Status:** fixed. The runner waits for the lock before loading the
  engine (PR #218); `build_word_bank.py` takes it and refuses a second
  run (PR #217, on `feat/word-bank-generator`, not yet in master).
- **Found:** 2026-12-05.
- **What:** `src/process_lock.single_ml_subprocess_lock` is taken by
  `voice_pack_analyze.py` and `voice_pack_train.py` only. Neither
  `generate_chatterbox_audiobook.py` nor `build_word_bank.py` takes it,
  so two synthesis runs, or a synthesis run next to an analyze, can share
  the GPU unnoticed. Two sessions on one machine did this, each unaware of
  the other's run, and together they used about 10 GB of a 12 GB card.
- **Fix idea:** take the lock in both scripts around engine loading and
  synthesis. The runner is a separately bundled file, so the lock import
  must tolerate an older install that lacks `src/process_lock.py`.

### F-012: The adapter load line reports base weights as missing

- **Status:** fixed on branch `fix/findings-ecapa-adapter-count`. The
  line now reads `missing LoRA weights=N, unexpected=M` and counts only
  keys containing `lora_`.
- **Found:** 2026-12-05.
- **What:** `_apply_lora_adapter` prints `loaded adapter state
  (missing=272, unexpected=0)` for a complete adapter. The count comes from
  `set_peft_model_state_dict` and covers every non-LoRA weight of the
  wrapped model, not missing LoRA weights. Checked by comparing attention
  weights before and after applying a complete rank-32 adapter: all 120
  changed, and none of the 272 missing keys contained `lora_`. The number
  reads like a partial load when there is none.
- **Fix idea:** count only keys containing `lora_` and print that.

### F-013: Removing an old install runs its uninstaller, which shares the current install's AppId

- **Status:** fixed on branch `fix/open-findings`. Cleanup never runs another
  copy's uninstaller, and it leaves alone the copy the installer has on
  record. Confirmed first with a throwaway installer: running the old copy's
  uninstaller removed the new copy's registry key and Start-menu shortcut.
- **Found:** 2026-12-13, while fixing the garbled-folder update loop.
- **What:** `src/cleanup.remove_old_install` runs the old copy's
  `unins000.exe /VERYSILENT`. Every copy is installed under the same Inno
  AppId, so that uninstaller works on the one shared uninstall record: it
  can delete the uninstall registry key (and with it "Inno Setup: App
  Path", which `installer/keep_install_dir.iss` reads) and the Start-menu
  shortcuts that now belong to the running install. Not seen in a field
  log yet.
- **Fix idea:** do not run another copy's uninstaller. Delete its program
  files directly, as `_remove_program_files` already does for a folder
  that holds conversion work, and leave the registry to the current
  install.

### F-014: One input-caused error turns fast decode off for the rest of the run

- **Status:** fixed on branch `fix/open-findings`. When the library loop fails with the
  same error, the text is at fault and the fast path stays on. No buffers had
  to be kept: a released decoder allocates its cache again on next use.
- **Found:** 2026-12-13.
- **What:** the wrapper in `src/chatterbox_fast_decode.install` sets
  `state["enabled"] = False` and releases the decoder on any exception,
  then falls back to the library loop. An error caused by the input (the
  alignment-analyzer crash on a very short chunk was one) fails the library
  loop the same way, yet the fast path stays off for the remaining hours.
  The short-chunk case is now prevented in the runner, so this costs speed
  only for errors not seen yet.
- **Fix idea:** when the library loop then fails with the same exception
  type, treat the input as the cause and keep the fast path. That needs a
  way to keep the decoder's buffers instead of releasing them first.

### F-015: Chunk caches under old random `tmpXXXXXXXX` folders are never cleaned up

- **Status:** open. Decided 2026-12-13 not to delete them automatically.
- **Found:** 2026-12-13.
- **What:** before the fix in this change, every Chatterbox run of a
  `.docx` cached its chunks in a new `tmpXXXXXXXX` folder inside the output
  folder, and nothing ever removed them. A user who converts long
  documents can have many full-book chunk caches there. The runner now
  hard-links (or copies) any chunk it needs out of those folders
  (`_adopt_chunks_from_other_runs`) but never deletes them, because
  they may also hold the only copy of finished chapter MP3s.
- **Fix idea:** an explicit, user-confirmed "remove old conversion caches"
  action, or deleting a `tmp*` folder only once every chunk in it has been
  adopted and its MP3s exist elsewhere.

### F-016: The update that heals a garbled install folder shows one "Windows cannot find" box

- **Status:** open.
- **Found:** 2026-12-13, in review of the garbled-folder heal.
- **What:** the relaunch `.bat` of updaters up to 3.24.0 ends with
  `start "" "<garbled folder>\AudiobookMaker.exe"`. `installer/keep_install_dir.iss`
  installs into the real folder instead and starts the app from there, so
  nothing is left at the garbled path (check 1: the folder never existed;
  check 2: the twin's program files were just retired). cmd's START hands a
  missing file to the shell, which shows a modal "Windows cannot find" box.
  Checked on Windows 11: a hidden `cmd /c start "" "<missing>.exe"` stays
  blocked on it. It happens once, on the update that heals; the app is
  already running from the right folder.
- **Why not avoided:** keeping the stale app at the garbled path makes the
  `.bat` start it next to the healed one; the single-instance check then asks
  whether to open a second window, and a "yes" restarts the loop.
- **Fix idea:** none that does not need a file at the garbled path. A small
  signed stub that only starts the real copy would do it.

### F-017: After the heal, a fresh Convert does not find caches left in the garbled folder

- **Status:** open.
- **Found:** 2026-12-13.
- **What:** a frozen install's default output folder is its install folder.
  Conversions made while an install was caught in the garbled-folder loop
  wrote their MP3s and chunk caches into the garbled twin. After the heal
  the default output folder is the real folder, and the runner only adopts
  chunks from `tmp*` folders next to its own output folder. Continue still
  works, because the saved job keeps its own output folder. A fresh Convert
  of the same document starts over, and nothing in the app points at the
  MP3s in the twin.
- **Fix idea:** a one-time note in the app after the heal that names the
  old folder, or an explicit "find earlier conversions" action.

### F-018: Continue neither restores nor checks the saved reference audio

- **Status:** fixed on branch `fix/open-findings`. Continue puts the saved reference
  back and refuses, with a reason, when that file is gone or its content
  changed. It also refuses when another engine is selected.
- **Found:** 2026-12-13, in review (predates the resume fix).
- **What:** the saved job keeps the reference-audio choice, but
  `_on_continue_click` in `src/gui_unified.py` restores and checks only
  the source, the output folder, the language and the voice pack. If the
  reference WAV was changed in between, Continue passes every check, the
  runner's cache keys (which include the reference) miss, the run starts
  over, and `_discard_orphaned_chunks` deletes the chunks made with the
  original reference.
- **Fix idea:** restore the saved reference before starting, or refuse
  Continue with an explanation when it differs, the way a changed
  language is handled.

### F-019: The automatic retry does not check that its job is still the one to run

- **Status:** fixed on branch `fix/open-findings`. The scheduled retry is dropped when
  another conversion, an update or another job has taken its place, and a
  conversion started from Convert no longer inherits a spent retry.
- **Found:** 2026-12-13, in review (predates the resume fix).
- **What:** after a failed run the GUI goes idle and schedules the
  automatic retry about 1.5 s later. The callback loads whatever job is
  saved at that moment and changes GUI fields before `_on_convert_click`
  sees that a run is already going. A Convert or sample started in that
  window can have its fields changed under it. The runner-origin filter
  does not cover this, because the callback is not a runner event.
- **Fix idea:** capture the failed job's identity when scheduling, and
  drop the retry if another run has started or the saved job changed.

### F-020: The Speed dropdown has no effect on any engine

- **Status:** fixed on branch `fix/open-findings`. The chosen rate reaches Convert,
  Listen and the voice test, and the dropdown is greyed out for engines
  that ignore it.
- **Found:** 2026-12-27, by reading the code.
- **What:** `src/gui_unified.py` saves the Speed choice to the user config
  but never hands it to synthesis. The `InprocessRequest` built for Convert
  has no `rate`, and neither do the two direct `engine.synthesize` calls
  (voice test and Listen), so Edge-TTS always runs at `+0%`. The other
  engines ignore speed by design. The CLI does pass it, and it reads the
  GUI's saved value as its default, so the same setting changes the speed
  of a CLI run but not of a GUI run.
- **Fix idea:** read the rate on the main thread and pass it in all three
  places, and disable the dropdown for engines that ignore it.

### F-021: The Chatterbox time estimate predates fast decode and is far too long

- **Status:** fixed on branch `fix/open-findings`. Measured again with fast decode on and
  the constant raised from 0.85 to 1.7. Still one number for every machine:
  without fast decode, or on a slower card, the estimate before a run is too
  short until the live one takes over.
- **Found:** 2026-10-25, logged 2026-12-27.
- **What:** `_ENGINE_RTF["chatterbox_grandmom"]` in
  `src/duration_estimate.py` is still 0.85, measured before fast decode
  shipped in 3.24.3. With fast decode on, the estimate shown before a run
  is roughly three times too long. The live estimate during a run is
  measured and not affected.
- **Fix idea:** measure again and raise the constant. Fast decode can be
  unavailable on some machines, so the last measured speed on the same
  machine would be a better source than one constant.

### F-022: `docs/CLI.md` both documents `--speed` and calls it deferred

- **Status:** fixed on branch `fix/open-findings`; the section is gone.
- **Found:** 2026-12-27.
- **What:** the option tables describe a working `--speed`, while the
  "Deferred features" section says it is not wired because
  `TTSEngine.synthesize()` takes no speed parameter. It takes `rate`, and
  the CLI passes it.
- **Fix idea:** delete the "Deferred features" section.

### F-023: A failed write of `.progress.json` ends the whole conversion

- **Status:** fixed on branch `fix/open-findings`. The failure is a warning now. Chunk
  WAVs are also written to a temporary name first, so a run killed mid-write
  cannot leave half a chunk behind.
- **Found:** 2026-06-24, logged 2026-12-27 after checking it still holds.
- **What:** `_write_progress` in `scripts/generate_chatterbox_audiobook.py`
  replaces the file without catching `OSError`, and its callers do not
  catch it either. If another program holds the file open on Windows, the
  run dies after a finished chapter. Resuming does not read this file
  (the chunk cache decides what is reused), so nothing is lost, but the
  run stops for a file it does not need.
- **Fix idea:** catch `OSError`, print a `[warn]` line, and go on.

### F-024: "One MP3 per chapter" in the GUI does not make one MP3 per chapter

- **Status:** fixed on branch `fix/open-findings`. The files go in a folder named
  after the planned MP3, progress covers the whole book, and an engine that
  can only make one file says so in the log.
- **Found:** 2026-12-27, while fixing F-020.
- **What:** the Output dropdown is saved to the config and used by the
  folder picker, but the `InprocessRequest` built for Convert has no
  `output_mode`, so Edge-TTS always writes one file. If the person also
  picks an output folder in this mode, the output path is the folder
  itself, and the run tries to write one MP3 to that path. The CLI's
  `--output-mode per-chapter` works.
- **Fix idea:** pass the mode, give the run a folder in this mode, and say
  so when the chosen engine can only make one file.

### F-025: Smaller leftovers from the 2026-12-27 auto-update review

- **Status:** open.
- **Found:** 2026-12-27. The review's larger findings are fixed on branch
  `fix/open-findings`: an update could overlap a conversion, a hash quoted
  in the release notes could block every update, some install folder names
  could never update, a corrupt marker file could stop the launch, and the
  CLI's `update apply` could not work.
- **What:**
  - `build-release.yml` publishes the release first and checks the
    published installer after. A bad upload is visible to every app until
    someone acts on the red build. Publishing as a draft and releasing it
    after the checks would close that window.
  - `run_installer_visibly`, the fallback after a failed silent install,
    starts the downloaded installer without checking its SHA-256 again.
  - When an antivirus holds the downloaded file, the rename after the hash
    check fails with a raw Windows error message.
- **Fix idea:** the first needs a decision, because it changes the release
  process. The others are small.

### F-026: The Finnish Chatterbox audio length estimate is about a fifth too short

- **Status:** fixed in 3.25.1. The rate now depends on the engine and the
  language (`src/duration_estimate.py`).
- **Found:** 2026-12-28, while measuring F-021.
- **What:** one rate of 20 characters per second (English 22.5) was used for
  every engine. Measured with two synthetic texts per language: Edge-TTS 13.8
  and 15.6, Piper 14.2 and 18.7, Chatterbox 15.8 and 16.9. So the length
  shown before a run was too short for every engine, by up to a third. The
  speed factors were adjusted to match. The time estimate for Chatterbox gets
  a little shorter, since far fewer chunks are made twice (F-027).

### F-027: A chapter of fewer than eight chunks can lose a sentence without a retry

- **Status:** fixed in 3.25.1, in two parts.
- **Found:** 2026-12-28, while checking synthesized audio by transcript.
- **What:** in a two-chunk synthetic text the first chunk lost its last
  sentence at 0.0595 seconds per character. That is just above
  `MIN_AUDIO_S_PER_CHAR` (0.058), and the relative sweep needed
  `MEDIAN_SWEEP_MIN_CHUNKS` (8) chunks in the chapter, so nothing was retried.
- **Cause:** the engine stops a voice that repeats a sound token, and a pause
  between sentences repeats one too. `chatterbox-tts` 0.1.7 allows 2 in a row,
  and the installer edits that to 10. A development install from source had 3.
  Same chunks and seeds, first takes only: 19 of 39 Finnish and 9 of 36 English
  chunks fell below the limit with 3, none with 10. The standard decoder cut
  the same chunks short, so the fast decoder was not involved.
- **Fix:** the runner sets the limit itself (`_let_pauses_pass`), so it no
  longer depends on an edited file. A short chapter is compared with the
  chapters before it, or with the usual rate of the voice
  (`voice_rates.json`). A voice that is neither built in nor heard in a longer
  conversion has only the absolute floor until then.
- **Left:** F-041.

### F-028: Adapters trained with the old loss should be trained again

- **Status:** open. The loss itself is fixed on branch `fix/open-findings`.
- **Found:** 2026-12-28, in a review of the whole code base.
- **What:** `scripts/voice_pack_train.py` scored the output at each position
  against the token at the same position. In synthesis that output picks the
  next token, so training rewarded repeating the input. On made-up numbers, a
  model that always names the next token had a loss of 16.8 and one that
  repeats its input had 0. The training loop also saved the last state over
  the best one.
- **Effect:** a LoRA adapter trained before the fix learned the wrong task.
  This may be the cause behind F-007 and F-008, whose fixes work around the
  symptoms (short chunks, several takes). Loss values from before and after
  the fix cannot be compared.
- **Fix idea:** train one adapter again from an existing dataset, compare it
  with the old one by transcript and by ear, and then decide whether LoRA
  packs still need the 120-character chunk limit. Needs the GPU for about an
  hour per pack.

### F-029: After Cancel, another scanned book waits for the abandoned reading

- **Status:** open, low priority.
- **Found:** 2026-12-29, in the second review of the whole code base.
- **What:** Cancel gives up waiting for text recognition at once, but the
  reading itself goes on in the background, because the library cannot be
  stopped and runs one job at a time in a process. The same book converted
  again uses that result. A different scanned book waits until the first one
  has been read to the end.
- **Fix idea:** run text recognition in a process of its own that Cancel can
  end. The installed app has no Python to start for that, so it would need a
  hidden start option of its own program.

### F-030: ffmpeg reads the standard input of a shell loop as key presses

- **Status:** open, small fix, worth doing first.
- **Found:** 2026-12-29, in the third review of the whole code base. All of it
  is older than branch `fix/open-findings`, and every point was confirmed by
  a second check unless it says otherwise.
- **What:**
  - `combine_audio_files` starts ffmpeg without a `stdin`, so in `ls *.txt |
    while read f; do audiobookmaker-cli convert ...` ffmpeg reads the rest of
    the list. A `q` in a file name ends the MP3 early with exit code 0, and
    the next names are damaged. A `for` loop is not affected.
  - The start of the runner in `src/launcher_bridge.py`, the final join in the
    runner and the pydub decode in `src/tts_audio.py` have the same gap.
- **Fix idea:** `stdin=subprocess.DEVNULL` in the three calls and
  `parameters=["-nostdin"]` for the decode. Tested in a private copy.

### F-031: Smaller command line faults

- **Status:** open, low to medium.
- **Found:** 2026-12-29, in the third review of the whole code base. All of it
  is older than branch `fix/open-findings`, and every point was confirmed by
  a second check unless it says otherwise.
- **What:**
  - `convert` finds out that a folder cannot be written to, or that ffmpeg is
    missing, only after all the speech is made. `--dry-run` says that such
    runs are fine.
  - An English voice named with `--voice` and no `--language` reads the text
    with the rules of the app's language.
  - An unreadable `config.json` is replaced by defaults without a word, except
    in `config set`.
  - `config set speed` accepts `+10%`, which no part of the app can hold, and
    refuses `-10%`, because it looks like an option.
  - `engines check piper` succeeds before the voice is downloaded, so the
    documented `check || install` never installs it. `engines install` without
    a network ends with 2 instead of 4.
  - `packs export --out name.v2` writes a file without `.zip`, which `packs
    import` refuses.
  - `docs/CLI.md` shows doubled percent signs in the help of `--speed`, and
    the cheat sheet offers three options for `preview` that it does not have.
- **Fix idea:** each is a few lines. The folder check belongs after the
  `--overwrite skip` test, and the language of a voice should be taken only
  for Finnish and English.

### F-032: Smaller window faults

- **Status:** open, low to medium.
- **Found:** 2026-12-29, in the third review of the whole code base. All of it
  is older than branch `fix/open-findings`, and every point was confirmed by
  a second check unless it says otherwise.
- **What:**
  - Text typed in the Text tab is lost when an update closes the window.
    Nothing asks or warns.
  - Opening "What's new" pushes the tabs and Convert out of a low window, and
    long notes cannot be scrolled.
  - After an automatic retry is refused, the status strip still shows a finish
    time.
  - A continued run that fails before its first new part forgets how much was
    done.
  - After the PC has slept during a run, the time left is wrong for the rest
    of it.
  - When an engine install ends while the main page is shown, the page still
    says that the engine is missing or being installed.
  - The install progress bar is full after the first step when Python has to
    be installed too.
  - One log line is Finnish in the English window when the visible installer
    starts.
  - Convert saves every setting the window shows, also one that another window
    has changed since. Saving on close keeps the other window's value.
  - A Continue that the checks of Convert refuse (no engine, no space) leaves
    the book of the unfinished job in the window.
  - When the drive with the finished parts is away, a folder with the parts of
    another book whose name starts with the same 24 letters is accepted, and
    the job starts from zero there.
  - One MP3 per chapter of a book with a very long name can still pass the
    path length that Windows programs open.
- **Fix idea:** keep the text of the Text tab in a file next to `config.json`
  before the update starts. Writing it must never stop the update, and the
  file has to go when the update fails.

### F-033: Engine states that the app does not notice, and `[[...]]` in Piper

- **Status:** open, medium.
- **Found:** 2026-12-29, in the third review of the whole code base. All of it
  is older than branch `fix/open-findings`, and every point was confirmed by
  a second check unless it says otherwise.
- **What:**
  - Cancel in the first seconds of Repair marks a working engine as
    unfinished, although nothing was changed yet.
  - When the base Python of the engine is uninstalled, the engine is still
    shown as ready and every run ends with code 103.
  - An engine folder that is a junction to another drive stops the engine page
    from opening.
  - Closing the app during a run leaves the temporary text files of that run
    on the disk.
  - Piper takes text in double square brackets for phonemes, so the words come
    out garbled.
- **Fix idea:** write the marker right before the first step that changes
  packages, look for the `home` of `pyvenv.cfg`, and reduce repeated brackets
  to one before Piper gets the text.

### F-034: Trimming silence can cut soft sounds

- **Status:** open, medium.
- **Found:** 2026-12-29, in the third review of the whole code base. All of it
  is older than branch `fix/open-findings`, and every point was confirmed by
  a second check unless it says otherwise.
- **What:**
  - `_cap_internal_silences` drops up to about 120 ms before the end of a long
    pause, which can be the first soft consonant of the next word.
  - All three silence caps compare with a fixed -40 dBFS before the level is
    evened out. A voice that speaks at about -33 dBFS loses the edges of its
    words. This one was measured on made-up audio only.
  - Parts that an earlier run accepted after all its tries are made again when
    one word of a Word, EPUB or scanned document changes, because the list of
    accepted parts is not carried over.
- **Fix idea:** keep half of the pause at each end, use `max(-60, min(-40,
  level - 20))` as the limit, and read the list of the earlier folder too.
  Listen to the result before a release.

### F-035: Scans that are refused or skipped without the real reason

- **Status:** open, medium.
- **Found:** 2026-12-29, in the third review of the whole code base. All of it
  is older than branch `fix/open-findings`, and every point was confirmed by
  a second check unless it says otherwise.
- **What:**
  - A scan with a digital signature is refused as a file without text.
  - Recognition fails when the temporary folder has letters that the code page
    of the PC lacks and no short name.
  - A long scanned book needs several GB of temporary space. Nothing checks
    it, and a full drive is reported as a file without text.
  - A scanned page with three or more lines of stamped text counts as a text
    page and is not recognised. Nothing says so.
  - The unit in "3 l" is recognised as "3 |", and the sign is not spoken.
- **Fix idea:** `invalidate_digital_signatures` is safe, because only a
  private copy is changed. Reading the pages in small groups would solve the
  space. The folder names need Tesseract to start in its own folder.

### F-036: Page layouts that are still read in the wrong order or not split

- **Status:** open, low to medium.
- **Found:** 2026-12-29, in the third review of the whole code base. All of it
  is older than branch `fix/open-findings`, and every point was confirmed by
  a second check unless it says otherwise.
- **What:**
  - PDF chapters: a heading that is only a number, a number word or a Roman
    numeral, and "Chapter 2." with a title of more than four words, start no
    chapter. Every line in capitals does.
  - PDF order: a title drawn after the text of its page, a figure at the top
    of a page and footnotes marked `(1)`, `[1]` or `¹` are read in the middle
    of a sentence.
  - PDF text: accents stored as signs of their own (old TeX fonts) split the
    words, text drawn twice is read twice, a first letter behind a quotation
    mark is split off, and list items without a full stop run together.
  - PDF page edges: headers that change every few pages are partly read, and
    the numbers of a table at the edge of a page are dropped.
  - Word: a drop cap splits the first word, footnotes are left out, and a
    first line in the Title style turns off the search for typed chapter
    headings.
  - EPUB: several chapters in one file make one MP3, a first letter that is a
    picture is lost, the contents page of an EPUB 2 book is read aloud, and
    titles with soft hyphens or percent-encoded file names are not clean.
  - Text files: a heading right above its paragraph gets no pause, and a line
    that ends in the hyphen of a compound joins the two halves.
- **Fix idea:** no common cause. Test every rule on real books in both
  directions, because most of these rules can also remove or split text that
  is right today.

### F-037: English forms that are still read wrong

- **Status:** open, low to medium.
- **Found:** 2026-12-29, in the third review of the whole code base. All of it
  is older than branch `fix/open-findings`, and every point was confirmed by
  a second check unless it says otherwise.
- **What:**
  - Capitals: words outside the list (`COULD`, `WHO`) and Roman numerals after
    a name (`Mark VI`, `chapters II and IV`) are spelled.
  - Numbers: `the over-65s` and `747s` become seconds, `In March 20% of the
    staff` an ordinal, `At 5.30 the train` a decimal, and years as headings or
    behind a name quantities.
  - Money: a scale shared by two amounts is said once, and `AU$500`, `$1.5 bn`
    and `$50/night` are half read.
  - Dashes and signs: `555-0142` and `Figure 3-2` are read as ranges, a list
    item `-2 eggs` as minus, and `4" x 6"`, `x^2` and `5*` lose a word.
  - Rare forms: `the 2d of May`, a unit such as `5 h` at the end of a
    sentence, and the full stop after `U.S.` when an uncommon word follows.
- **Fix idea:** add a rule only together with the sentences it must leave
  alone (`tests/test_english_traps.py`). Narrower rules have gone wrong here
  more often than missing ones.

### F-038: Finnish forms that are still read wrong

- **Status:** open, low to medium.
- **Found:** 2026-12-29, in the third review of the whole code base. All of it
  is older than branch `fix/open-findings`, and every point was confirmed by
  a second check unless it says otherwise.
- **What:**
  - Case: a number agrees only with listed nouns (`5 talon`), a decimal never
    does (`2,5 prosentin`), and in `5 ja 7 vuoden` only the last number does.
  - Ordinals: `5. Suomen mestari`, `5. TOUKOKUUTA` and `I ja II maailmansota`
    keep a plain number or the letter.
  - Times and dates: `10:30` without `klo` is a ratio, and `2024-05-12` a
    number and a range.
  - Abbreviations: `mrd` without a full stop, `vko`, `pv` and `krt` stay as
    letters, `5 milj. euroon` keeps the partitive, and `Tri` at the start of a
    sentence is not read out.
  - Joins: `tammi-` at a line end before `ja` is glued to it, a number split
    over two lines is two numbers, `1:50 000` loses its colon, and endings
    after a decimal or a scale stay loose (`3,5:llä`).
- **Fix idea:** the noun lists in `data/` cover most of the first point.
  `tests/test_finnish_traps.py` has the sentences that must stay as they are.

### F-039: Voice pack and narration tools: weak checks

- **Status:** open, low to medium.
- **Found:** 2026-12-29, in the third review of the whole code base. All of it
  is older than branch `fix/open-findings`, and every point was confirmed by
  a second check unless it says otherwise.
- **What:**
  - `load_pack` lets an impossible date in `meta.yaml` through as an error of
    another kind, and then no pack at all is listed. Fix it together with the
    import, which could otherwise replace such a pack.
  - `build_word_bank.py` accepts a missing last letter for every word, so a
    different word can pass as verified.
  - `verify_words.py` calls a part clean when its last words are missing, and
    stops on a text file in the ANSI code page. `verify_narration.py
    --transcribe` stops when its output is piped.
  - The narration batch and the word bank end when one of their finished files
    is open in a player.
  - Some developer scripts load large models without the lock for heavy runs,
    and the narration skill describes a label and a cache rule that no longer
    exist.
  - `voice_pack_train.py` and `voice_pack_characters.py` still download the
    word splitter for Chinese on the first load, so they need the internet
    once. The narration runner leaves it out.
- **Fix idea:** small separate changes. In the word bank only `yksi`, `kaksi`,
  `viisi` and `kuusi` need the short form.

### F-040: Rare window faults from the last review before the release

- **Status:** open, low.
- **Found:** 2026-12-29, in a second reviewer's check of branch
  `fix/open-findings`. Read in the code, not reproduced.
- **What:**
  - The automatic retry waits 1.5 seconds. Continue and then Cancel within
    that time, while the book is still being read, do not call it off.
  - A voice pack can be replaced while its question is open in one window and
    a conversion with it starts in another. The check for a busy engine comes
    only before the question.
  - Convert reads the whole voice pack and reference clip to recognise them
    later. The window does not answer while a slow disk does that.
  - A Save to folder on a network share that is away delays the start of the
    app until Windows gives up on it.
- **Fix idea:** drop the retry when any run starts, check again after the
  question, and move the two slow reads to a thread.

### F-041: A garbled clause of normal length is not noticed

- **Status:** open. Was part of F-027.
- **Found:** 2026-12-29.
- **What:** a finished chunk had a garbled first clause at a normal 0.064
  seconds per character. No length check can see that. The same text with ten
  fixed seeds gave one slightly wrong word in one take, and bit-identical audio
  in 3.24.4 and 3.25.0, so it is the sampling of the voice model and no
  regression.
- **Workaround:** `--takes` picks the take whose transcript matches best, where
  faster-whisper is installed.

### F-042: Every release adds an empty line to the README

- **Status:** open, cosmetic.
- **Found:** 2026-12-31, after the 3.25.1 release.
- **What:** the "Update README version links" step in
  `.github/workflows/build-release.yml` reads the file with `Get-Content -Raw`
  and writes it back with `Set-Content`, which adds a line break. The README no
  longer has a version number in it, so that empty line is all the commit has.
- **Fix idea:** write with `-NoNewline`, or drop the step.

### F-043: The default Finnish voice sinks and turns hoarse within every chunk

- **Status:** open, high. Cause tested, repair not in the app yet.
- **Found:** 2026-12-31, by measuring finished chunks after listeners reported
  unclear speech and a changing voice.
- **What:** from the first to the last quarter of a chunk, the default Finnish
  voice falls 2.0 semitones, gets 5.7 dB quieter and loses clarity (harmonics
  to noise from 10.0 to 7.7). The next chunk starts high again, so the voice
  goes up and down through the whole book. 74 % of 175 chunks fell more than
  1.5 semitones. The default English voice falls 0.3 semitones and keeps its
  clarity (50 chunks, same sampling settings).
- **Cause:** two separate things, tested on 2026-12-31 with 48 texts, two seeds
  and ten variants (65 clips long enough to measure in all of them).
  - The pitch fall is not from the reference clip. The same clip with its pitch
    slope taken out gave the same fall (1.3 against 1.4 semitones). Neither did
    any other clip, temperature 0.3, CFG weight 0.5, repetition penalty 1.2 or
    exaggeration 0.3 change it measurably.
  - The hoarse end is partly from the reference clip. A clip joined from the
    voice's own steadiest speech raised the clarity at the end of a chunk from
    7.6 to 9.8, and the loudness fell 3.6 dB instead of 5.1.
- **Repair that works by measurement:** taking the steady slope out of pitch
  (Praat overlap-add) and loudness after synthesis. Chunks falling more than 1.5
  semitones: 42 % to 2 %. With the steadier clip as well: 2 %, loudness fall
  0.9 dB, clarity at the end 10.7. The transcripts of 96 clips match their texts
  about as well as before: 0.990 to 0.988 with the current clip, and 0.990 to
  0.991 with the steadier one.
- **Limits:** the steadier clip measures a little less like the approved voice
  (0.90 against 0.94), and it was made from three of the test texts. Neither
  change has been judged by ear, and neither is in the app.
- **Next step:** a listening test against the approved voice in
  `docs/finnish_grandmom.md`. Then the repair in the runner, which needs a pitch
  library that is not in the shipped engine environment, or the new clip, or both.

### F-044: "Sh" at the start of a Finnish chunk is often garbled

- **Status:** open. Related to F-041.
- **Found:** 2026-12-31, in the test for F-043.
- **What:** in two test texts that begin with "sh", the first word was
  transcribed wrong in 12 of 42 clips, usually with an "h" or an extra syllable
  in front. Over all texts the first word is wrong in 2.4 % of clips and the
  words in the middle in 1.8 %, so the start of a chunk is not a problem as such.
- **Next step:** test other respellings of the sound at the start of a chunk.
