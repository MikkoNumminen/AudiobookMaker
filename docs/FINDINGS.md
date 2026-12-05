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
