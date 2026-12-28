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
| F-026 | open | time estimate | The Finnish Chatterbox audio length estimate is about a fifth too short |
| F-027 | open | runner | A chapter of fewer than eight chunks can lose a sentence without a retry |
| F-028 | open | voice packs | Adapters trained with the old loss should be trained again |
| F-029 | open | OCR | After Cancel, another scanned book waits for the abandoned reading |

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

- **Status:** open.
- **Found:** 2026-12-28, while measuring F-021.
- **What:** `_CHARS_PER_SECOND_AUDIO["fi"]` is 20 characters per second for
  every engine. A synthetic Finnish text measured 15.8 with the default
  Chatterbox voice, so the length shown before a run is too short. The time
  estimate is not affected: F-021 was measured against the same constant.
- **Fix idea:** measure a second text and the other engines, then make the
  rate depend on the engine.

### F-027: A chapter of fewer than eight chunks can lose a sentence without a retry

- **Status:** open.
- **Found:** 2026-12-28, while checking synthesized audio by transcript.
- **What:** in a two-chunk synthetic text the first chunk lost its last
  sentence at 0.0595 seconds per character. That is just above
  `MIN_AUDIO_S_PER_CHAR` (0.058), and the relative sweep that would catch it
  needs `MEDIAN_SWEEP_MIN_CHUNKS` (8) chunks in the chapter, so nothing was
  retried or logged. Short chapters and short texts have only the absolute
  floor.
- **Fix idea:** use the whole book's median when a chapter is too short for
  its own, and a stored median per voice when the whole text is. Needs
  measured rates first, so that healthy fast chunks are not re-rolled.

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
