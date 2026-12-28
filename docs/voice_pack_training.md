# Voice pack training — end-to-end runbook

How to fine-tune a LoRA adapter on top of Chatterbox from a source audio
file. Tuned for a 12 GB RTX 3080 Ti.

Which model the adapter is trained on depends on `--language`. English
adapters train on the multilingual Chatterbox model. Finnish adapters
train on the Finnish T3 finetune, because that is the model synthesis
loads for Finnish before it applies the adapter. An adapter trained on
one and applied to the other drops words, so the two must always match.
Finnish adapters trained before this rule (before PR #212) were trained
on the wrong model and should be retrained.

## What you need

- CUDA 11.8+ GPU (12 GB is enough at the defaults below).
- A Python env with `torch`, `torchaudio`, `peft`, and `chatterbox`
  installed. In this repo, that's `.venv-chatterbox/`.
- Source audio: any format `ffmpeg` can read (`.m4b`, `.mp3`, `.wav`).

## Pipeline overview

```
<audio file>
   │  (1) ffmpeg extract
   ▼
<clip.wav, 16 kHz mono>
   │  (2) voice_pack_analyze.py      → transcripts.jsonl + speakers.yaml
   ▼
<per-speaker VoiceChunks>
   │  (2b, optional) voice_pack_characters.py
   │                → transcripts_with_characters.jsonl + characters.yaml
   ▼
<per-speaker, per-character VoiceChunks>
   │  (3) voice_pack_export.py       → manifest.json + wavs/
   ▼
<DatasetManifest>
   │  (4) voice_pack_train.py        → adapter/
   ▼
<LoRA adapter ready to load>
   │  (5) voice_pack_package.py      → voice pack directory
   ▼
<installable voice pack>
```

Stage 2b is optional. Skip it if one adapter per reader is enough.
Run it when the source audio has one reader performing multiple
characters (narrator + villain + hero) and you want a separate voice
clone for each character instead of a single averaged blend.

All stages are one-shot CLIs.

## Step-by-step — 1 hour sample

### 0. (Optional) Fetch the source from a web page

If the source is a video page instead of a file on disk, let the fetch
script grab the audio. It saves the best audio stream into
`.local/sources/` and writes the page address into
`.local/sources/SOURCES.md`, a private index that never leaves your
machine. Install `yt-dlp` in the venv once first.

```bash
.venv-chatterbox/Scripts/python.exe -m pip install yt-dlp
.venv-chatterbox/Scripts/python.exe scripts/voice_pack_fetch.py \
  "https://example.com/watch?v=abc123" --name speaker_source
```

Fetching the same address again does nothing, and the script refuses to
reuse a name that already belongs to a different address.

### 1. Extract 1 hour of mono 16 kHz audio

```bash
ffmpeg -i "D:/path/to/source_audiobook.m4b" \
  -t 3600 -ar 16000 -ac 1 sample_1h.wav
```

### 2. Analyze (ASR + diarization)

```bash
.venv-chatterbox/Scripts/python.exe scripts/voice_pack_analyze.py \
  --input sample_1h.wav \
  --language fi \
  --out analysis_1h/
```

`--language` is the language spoken in the recording. It must be right: with
the wrong one the transcripts do not match the audio, and no later step
notices. Give the same language to `voice_pack_train.py`.

Outputs:
- `analysis_1h/transcripts.jsonl` — one VoiceChunk per line.
- `analysis_1h/speakers.yaml` — speakers sorted by total seconds.
- `analysis_1h/report.md` — human summary with tier suggestions.

Open `report.md` and pick the speaker you want to clone. For a single-
narrator audiobook this is usually `SPEAKER_00` (the narrator), measured
in tens of minutes even in a 1 h sample.

**When you know the cast size, pin it.** Pyannote is good but not
perfect at distinguishing similar-register readers; telling it the
truth avoids the two most common failure modes (splitting one reader
into ghost speakers, or merging two readers into one):

```bash
# Solo narrator — force one speaker.
… voice_pack_analyze.py … --num-speakers 1

# Two-reader audiobook (M + F).
… voice_pack_analyze.py … --num-speakers 2

# Full-cast production, unknown exact size.
… voice_pack_analyze.py … --min-speakers 4 --max-speakers 8
```

`--num-speakers` is exact and overrides the min/max range when both
are supplied. Leave all three unset only when you genuinely don't
know the cast.

### 2b. (Optional) Cluster characters within each speaker

```bash
.venv-chatterbox/Scripts/python.exe scripts/voice_pack_characters.py \
  --transcripts analysis_1h/transcripts.jsonl \
  --source sample_1h.wav \
  --out characters_1h/ \
  --max-characters-per-speaker 3
```

Outputs under `characters_1h/`:

- `transcripts_with_characters.jsonl` — same chunks, each with a
  `character` field like `CHAR_A`, `CHAR_B`. Character ids are unique
  per speaker, not globally.
- `characters.yaml` — per-(speaker, character) stats, biggest first.
- `characters_report.md` — human summary with the table and a
  ready-to-paste `voice_pack_export.py` command.

What the knobs do:

- `--distance-threshold 0.25` — cosine distance at which two chunks
  are considered "same character voice". Lower splits subtly-different
  voices apart; higher merges them.
- `--min-character-seconds 60` / `--min-character-chunks 8` — quality
  floor. Clusters below these gates fold into the dominant (narrator)
  cluster so you don't end up with a "CHAR_D has 15 s of audio"
  dead slot.
- `--max-characters-per-speaker N` — budget cap. Keep at most N
  characters per reader, ranked by total duration. Smaller clusters
  fold into the dominant one. Use this to predictably bound GPU cost
  for voice-pack training: each surviving character gets its own LoRA
  adapter at ~30-60 min each on a 3080 Ti. Unset (default) to keep
  every cluster that passes the quality floor.
- `--max-chunks-per-speaker N` — optional cap on how many chunks per
  reader get embedded at all. Helpful for very long source files
  where the embedding step is the slow part. Evenly-spread sampling
  preserves timeline coverage.

After this stage, use `--transcripts` pointing at
`characters_1h/transcripts_with_characters.jsonl` and
`--character CHAR_A` (or whichever label you pick) in Stage 3.

### 3. Export a single-speaker dataset

```bash
.venv-chatterbox/Scripts/python.exe scripts/voice_pack_export.py \
  --transcripts analysis_1h/transcripts.jsonl \
  --source sample_1h.wav \
  --speaker SPEAKER_00 \
  --out dataset_1h/
```

If you ran the optional character-clustering stage, point at the
character-aware transcripts and add `--character`:

```bash
.venv-chatterbox/Scripts/python.exe scripts/voice_pack_export.py \
  --transcripts characters_1h/transcripts_with_characters.jsonl \
  --source sample_1h.wav \
  --speaker SPEAKER_00 \
  --character CHAR_A \
  --out dataset_char_a/
```

Run one export + train + package chain per character you want to
ship.

Outputs under `dataset_1h/`:
- `manifest.json` — ready for `voice_pack_train.py`.
- `wavs/NNNN.wav` — one clip per VoiceChunk for the chosen speaker.
- `metadata.csv` — LJSpeech-format companion (path|text|emotion|duration).

Every clip gets labelled `neutral` by default. Pass `--emotion-label
happy|sad|angry|unknown` to override for the whole set, or plug a real
emotion classifier in by re-exporting stage 2's chunks with per-clip
labels (the `TaggedChunk.from_chunk` helper is the hook point).

### 4. Train

```bash
.venv-chatterbox/Scripts/python.exe scripts/voice_pack_train.py \
  --manifest dataset_1h/manifest.json \
  --out runs/sample_1h/ \
  --batch-size 2 \
  --grad-accum 8 \
  --epochs 3 \
  --mixed-precision fp16 \
  -v
```

Why these knobs on a 3080 Ti:

- `--batch-size 2 --grad-accum 8` → effective batch of 16, stays inside
  12 GB VRAM even on longer clips.
- `--epochs 3` → the full_lora default; early stopping cuts it short if
  loss plateaus (patience 3 eval windows).
- `--mixed-precision fp16` → Ampere's native fast path; bf16 is slower on
  3080 Ti.

Outputs under `runs/sample_1h/`:

- `config.json` — effective hyperparameters.
- `manifest_snapshot.json` — frozen dataset spec.
- `run_command.txt` — exact argv to reproduce the run.
- `training.log` — per-step loss + LR + checkpoint markers.
- `adapter/`: the PEFT LoRA adapter with the lowest loss, ready to load.
- `adapter_last/`: the adapter as it was when the run ended.

Expected: ~30–60 min wall time for 1 h of source audio on a 3080 Ti.

### 5. Package as an installable voice pack

```bash
.venv-chatterbox/Scripts/python.exe scripts/voice_pack_package.py \
  --adapter runs/sample_1h/adapter/ \
  --name "my_narrator" \
  --tier full_lora \
  --tier-reason "about 60 min of audio" \
  --total-source-minutes 60 \
  --sample dataset_1h/wavs/0000.wav \
  --out .local/voice_packs
```

The pack gets a folder of its own in `--out`, named after `--name`. Its
language is the one the adapter was trained for. The voice is cloned from the
sample clip; pass `--reference` to use a better one for that.

LoRA packs record `max_chunk_chars: 120` in `meta.yaml`. A LoRA pack can
end a long chunk in garbled sound, so the audiobook runner splits text
into chunks of at most that many characters when the pack is used, even
if `--chunk-chars` asks for more. Pass `--max-chunk-chars N` to record a
different limit (60 or more), or `--max-chunk-chars 0` for none.

### 5b. Packaging — few-shot tier (short sources, no LoRA)

If you have less than five minutes of source audio, skip Steps 3 and 4
(export and train) entirely. The LoRA adapter cannot converge on such a
small dataset. Instead, package the reference clip directly:

```bash
.venv-chatterbox/Scripts/python.exe scripts/voice_pack_package.py \
  --tier few_shot \
  --reference .local/voice_runs/refs_short/SPEAKER_00.wav \
  --name "speaker_00_local" \
  --language fi \
  --tier-reason "source under 5 min, few-shot only, no LoRA" \
  --total-source-minutes 4 \
  --sample .local/voice_runs/refs_short/SPEAKER_00.wav \
  --out .local/voice_packs
```

No `--adapter` flag — the few-shot pack carries only the reference WAV.
At synthesis time, the engine clones the voice directly from that clip
without loading a LoRA adapter. Quality is lower than a full LoRA pack
but usable for short sources where training data is insufficient.

For sources over five minutes, use the `full_lora` (or `reduced_lora`)
path in Steps 3–5 above.

## Saying short lines in a pack's voice

For test lines, samples, or anything where every word must land, use
`scripts/voice_pack_say.py` instead of the audiobook runner. It renders
each line of a text file as its own generation (lines over 120
characters are refused, because long chunks are where packs end in
garbled sound), makes several takes of each, transcribes them, and keeps
the take whose words match best.

```bash
.venv-chatterbox/Scripts/python.exe scripts/voice_pack_say.py \
  --text-file lines.txt --voice-pack .local/voice_packs/<pack> \
  --out .local/voice_runs/say_test --takes 3
```

Takes are scored letter by letter rather than word by word, because the
recogniser writes dialect as standard Finnish: a dialect word heard in its
standard form then costs only the letters that differ, while a dropped
word costs all of its letters. For dialect text you can also add
`--gloss-file` with a standard-language version of each line, and each
take keeps the better of the two scores. The dialect itself still has to
be judged by ear. Output: every take, `best.mp3`, and `report.json` with
what was heard in each take.

For longer text, the audiobook runner has the same idea built in:
`--takes 3` renders every chunk three times and keeps the take whose
transcript matches best. It needs `faster-whisper` in the venv (the
chatterbox dev venv has it, the shipped engine does not) and turns off the
duration-based retries and Pass R for that run, because the transcript
has already chosen. A `--takes` run caches its chunks separately from a
one-take run, so rerunning an old output folder with `--takes` renders
everything again instead of reusing unchecked chunks.

```bash
.venv-chatterbox/Scripts/python.exe scripts/generate_chatterbox_audiobook.py \
  --text-file story.txt --out .local/audiobooks/story \
  --voice-pack .local/voice_packs/<pack> --takes 3
```

## What still needs a human

- **Speaker selection.** The analyzer gives you a report, not a pick.
  For multi-speaker audiobooks you run steps 3–5 once per speaker you
  want to clone.
- **Emotion tagging.** `voice_pack_export.py` labels every clip
  `neutral` by default. For expressive voices plug in a real emotion
  classifier upstream and write the per-clip labels into the manifest
  directly. Low-effort upgrade: heuristics on text punctuation (`!` →
  angry/happy, long ellipses → sad).
- **Listening check.** Nothing here measures audio quality. After
  training, synthesize a sample and listen. If it's overshooting the
  accent (buzzy, stiff), drop `--lr` to 5e-5 and retrain.

## Troubleshooting

**`NotImplementedError: LoRA training requires torch + peft + ...`** —
you're on a host without the GPU stack, or CUDA isn't visible. Run from
`.venv-chatterbox/` and check `torch.cuda.is_available()`.

**OOM during training** — drop `--batch-size` to 1, raise `--grad-accum`
to keep the effective batch constant.

**"No LoRA parameters found"** — base model's attention module names
don't match `q_proj/k_proj/v_proj/o_proj`. Inspect
`engine.t3.tfmr.named_modules()` and adjust `target_modules` in
`_run_training_impl`.

**Loss goes to `nan` with fp16** — switch to `--mixed-precision bf16`
(slower but numerically more stable on deep transformers).
