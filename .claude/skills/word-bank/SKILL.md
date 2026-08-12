---
name: word-bank
description: Render single spoken words as clean sample-bank clips with Chatterbox (Grandmom for English, Isoäiti for Finnish), across many expressions, for use as musical samples in the SongGenerator project. Use whenever the user asks for "a bank of words", "words for the song project", "sung/spoken samples", "words in many octaves", "voice samples for music", or wants to extend an existing word bank with new words. Synthesis happens here; the pitch ladder and the bank index are built in SongGenerator, which owns that format. CRITICAL — Chatterbox has no seed and no pitch control, so kept audio is the only artifact and a transcript check is the only quality gate that exists.
---

# word-bank

Render one word at a time, cleanly, as source material for music.

This is not narration. An audiobook chunk is a sentence to be listened to for
hours; a bank clip is a sample that will be transposed, sliced and layered.
`scripts/build_word_bank.py` therefore bypasses the audiobook post-chain
entirely: no 7 kHz low-pass, no −20 dBFS gain match, tight trimming instead of
the 500 ms tail pad that protects chapter seams.

## The two halves live in two repos

| Half | Where | Why there |
|---|---|---|
| Synthesize root takes | AudiobookMaker | Only this repo has Chatterbox and the Grandmom/Isoäiti routing |
| Pitch ladder + bank index | SongGenerator | It owns `words.json`, `pitchshift.py`, and the 44.1 kHz contract |

Never build the ladder here. SongGenerator already has a formant-preserving
shifter, a fold penalty, and a `build_bank` that measures every clip's pitch
off the audio. Reimplementing any of it produces a second source of truth.

## Delegate the run

Rendering is a long mechanical loop: roll takes, screen, transcribe, repeat.
Hand it to a **Fable** subagent so the tokens do not land on the main thread.

```
Agent(
  subagent_type: "general-purpose",
  model: "fable",
  description: "Render a spoken word bank",
  prompt: """
  Render single words as sample-bank clips. Work in
  D:/koodaamista/AudiobookMaker (adjust if the repo lives elsewhere).

  1. Check free VRAM: `nvidia-smi --query-gpu=memory.free --format=csv,noheader`
     Chatterbox needs ~6 GB. If less is free, STOP and report which PIDs hold
     it. Never kill a process yourself.

  2. Finnish first, then English. NEVER both at once — the Finnish path
     loads a T3 finetune into the engine and the two cannot share one:

     ./.venv-chatterbox/Scripts/python.exe scripts/build_word_bank.py \
         --language fi --words <FI_WORDS> --takes 4

     ./.venv-chatterbox/Scripts/python.exe scripts/build_word_bank.py \
         --language en --words <EN_WORDS> --takes 6

     English gets more takes: short English words trigger an engine crash
     (see below) more often than Finnish ones.

  3. Read the summary. Report, per word and expression: kept or failed, the
     duration, and what the transcript check heard. Quote every rejection
     verbatim — they are the most informative output the run produces.

  4. Report the LUFS and duration spread across expressions for each word.
     If the spread is small, the expressions did not actually differentiate
     and the caller needs to know that rather than being told "12 variations".

  Do NOT report success on a count of files. A clip that transcribes as a
  different word, or as two words, is not a keeper.
  """
)
```

## The script

`scripts/build_word_bank.py`, run with `./.venv-chatterbox/Scripts/python.exe`.
It writes `.local/word_bank/<lang>/roots/<word>_<expression>.wav`, one
`roots.json` covering every language, and a `contact_<word>.mp3` per word with
all expressions in order for a quick ear check.

`--dry-run` lists what would be rendered without loading a model. `--presets`
narrows to named expressions. `--keep-rejects` writes discarded takes, which is
how you calibrate a preset that keeps failing.

Re-running merges into the same `roots.json`: entries for the language, word
and preset being regenerated are replaced, everything else is left alone.

## Things that will bite you

**There is no seed.** `ChatterboxMultilingualTTS.generate()` takes
`exaggeration`, `cfg_weight`, `temperature`, `repetition_penalty`, `min_p` and
`top_p`, and no seed. The same parameters twice give different audio. The kept
wav is the artifact; `params` in the manifest is a note, not a recipe. Never
delete root wavs expecting to regenerate them.

**There is no pitch control.** You cannot ask for a word an octave down. One
take comes back at whatever pitch the model chose, and every other pitch is
made downstream by transposing it.

**A word on its own has no expression to give.** Asking for one word and
turning the intensity knobs produced a 5.1 dB loudness spread across all twelve
requested expressions on `yksi`, unordered by the intensity asked for. Prosody
lives in the shape of a phrase, and half a second of one word has almost none
of it. So each preset also carries a **sentence** written for that expression
(`{w}! Juokse heti!`, `Ja sitten hän sanoi {w}, ja kaikki hiljenivät.`), the
sentence is rendered, and the word is cut back out by its whisper word
timestamps. `--no-carrier` renders the bare word instead, which is what the
first batch did.

The run prints the spread, how long the word was held, and a rank correlation
between the preset order and the loudness that came back. Quote those numbers
rather than the preset names. Measured over both routes: the average
correlation went from −0.22 to −0.51, three of four words improved, `zero` got
worse, and `yksi`'s loudness did not move at all while its duration range went
from 0.07 s to 0.51 s. A wider spread is not automatically better either:
`nolla` alone spanned 17 LU with `basic` the quietest of all twelve, which is
noise wearing a big number.

**Write a carrier so nothing can fuse with the word.** `Sano Nolla.` came back
as `sanonnolla`, one word with no boundary to cut on, and `Oliko se Nolla?`
lost the initial `n` into `se` and cut as `Orla`. Both cost every take of that
preset. Put the word first, or after a colon or comma.

**A trailing comma makes the model keep talking.** `"Nolla,"` was heard as
`'Ja nolla.'`, `'On nolla.'` and `'Hyvää nolla.'`, and all four takes were
rejected. A single isolated word wants a full stop. A question mark is riskier
than a full stop for the same reason but is kept, because the intonation is the
whole point of that preset.

**Very short input can crash the engine.** `ONE!` is four characters and
Chatterbox's alignment stream analyzer slices an empty tensor on it:
`IndexError: max(): Expected reduction dim 1 to have non-zero size`. The script
treats a crashed take as a failed take and rolls again, so a run survives it,
but a preset can still exhaust its takes this way. Give English more takes.

**Rambling, not truncation, is the failure mode.** The audiobook runner
suppresses its truncation check below 40 characters, so a one-word render can
never be flagged for dropping speech. It can produce 7.8 seconds of audio for
`nolla`, which the duration band catches. Both guards are screens; the
transcript is the verdict.

**24 kHz is a ceiling, not a setting.** Chatterbox synthesizes at 24 kHz, so
nothing in these clips lives above 12 kHz whatever rate they are resampled to.
Against SongGenerator's clips cut from 44.1 kHz recordings they sound duller,
and transposing up makes it more obvious.

**One engine at a time.** ~6 GB of VRAM each. The transcript check runs
faster-whisper on the CPU by default for exactly this reason; do not move it to
`cuda` to save a minute.

## Handing over to SongGenerator

The bank half is documented in that project's own workflows runbook, under
"Add a bank of synthesized words". Two things have to be true before it will
work:

- Every word needs a `WORD_SYLLABLES` entry in that project's
  `vocabulary_local.py`. Without one, `parse_phrase` cannot read the filename,
  the clip is ignored, and the bank comes out **empty with no error**.
- Expression names must be plain unaccented letters and digits. They become
  part of a filename that a greedy matcher scans, and a label starting with a
  known syllable or a shout letter gets partly eaten.

`tts_bank` refuses to write into a directory that already holds clips, and into
anything named in that project's `BANKS`. A generated clip and a hand-named one
look identical in a folder, and only one of them can be made again.

**Do not let the ladder's pitches be measured.** `tts_bank` writes a
`pitch.json` beside the clips and `build_bank` reads it. A rung is its root
moved by a known interval, so its pitch is arithmetic; measuring it instead put
208 of 1200 clips more than a semitone out, the worst by 19, and a wrong pitch
there is not noise, it is the word landing on the wrong note. If a build
reports pitches measured rather than taken from `pitch.json`, something is
wrong with the handover and the bank should not be sung from yet.

## Output layout

```
.local/word_bank/roots.json                  every keeper, both languages
.local/word_bank/<lang>/roots/<word>_<expr>.wav
.local/word_bank/<lang>/carriers/<word>_<expr>_t<n>.wav   the uncut sentences
.local/word_bank/<lang>/contact_<word>.mp3   all expressions, in order
.local/scratch/word_bank_<lang>.log          full run log
```

Keep the carriers. A cut word cannot show whether the sentence delivered the
expression it was written for, and rewriting a carrier that did not is the
main way this table gets better.
