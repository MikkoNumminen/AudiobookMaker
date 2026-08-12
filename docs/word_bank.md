# Word banks: single spoken words as musical samples

This explains how we turn one word into a pile of clean sound files that a
music project can play like an instrument. It is a different job from making an
audiobook, and most of the interesting parts are the places where the two jobs
want opposite things.

The companion skill is [`word-bank`](../.claude/skills/word-bank/SKILL.md). The
consumer is the SongGenerator project, which lives in its own repository.

## What we are actually making

SongGenerator replaces a song's vocals with real word clips, placed on the same
notes and at the same moments as the original singer. It picks clips out of a
"bank": a folder of short sound files plus an index describing each one.

Every bank it had before this was cut out of a real recording. Somebody said
the word, and the clip is whatever they did. We are adding a second way to fill
a bank: ask a speech engine to say the word instead.

## Why the work is split across two repositories

Synthesis needs Chatterbox, a large model stack. SongGenerator deliberately
does not depend on anything like that, and it says so in its own README. So:

| Half | Where it runs | What it owns |
|---|---|---|
| Make the word audio | AudiobookMaker | Chatterbox, the Grandmom and Isoäiti voices, the quality gate |
| Make the pitch ladder and the bank | SongGenerator | The bank format, the pitch shifter, the index |

The handover between them is a folder of sound files plus a `roots.json` file
listing what is in it.

## The two things Chatterbox cannot do

Both of these shape the whole design, so they are worth stating plainly.

**It cannot be asked for a pitch.** There is no "say this one octave lower"
setting. You get one take at whatever pitch the model felt like. That is a
problem, because SongGenerator prefers a clip whose pitch is already close to
the note it needs, and anything more than an octave away gets folded into the
wrong octave and counts for less. So we record one take and then transpose it
ourselves across a ladder of pitches, which is cheap to do offline.

**It has no seed.** Running the same request twice gives different audio.
Nothing about a take can be reproduced from the settings that made it. This has
one hard consequence: **the sound files are the artifact.** Delete them and
they are gone. The settings recorded in `roots.json` are a note for a reader,
not a recipe you can re-run.

## Why we do not reuse the audiobook pipeline

`scripts/generate_chatterbox_audiobook.py` ends by running `_postprocess`,
which rolls off everything above 7 kHz and pulls the level to a fixed target.
Both are right for something you will listen to for six hours. Both are wrong
for a sample:

- The low-pass makes a clip sound muffled, and transposing it upward makes that
  worse rather than better.
- Flattening the level throws away the difference between a shout and a murmur,
  which is information the music project might want.

The audiobook trimmer is also wrong here. It leaves 500 ms of padding at the
end so a quiet Finnish word ending survives a chapter join. A sample with half
a second of silence stuck to it triggers late.

So `scripts/build_word_bank.py` takes the raw engine output and does its own
trimming, using the same threshold and guard values SongGenerator's
`standardize.py` uses, so the two stages agree about where a word starts.

## The ceiling nobody can raise

Chatterbox synthesizes at 24 kHz. Nothing in the audio exists above 12 kHz.
Resampling to 44.1 kHz later changes the container, not the content.

Next to clips cut from real 44.1 kHz recordings, these will sound duller. This
is not a bug to be fixed downstream and it is worth saying out loud before
somebody spends a day trying.

## How a take gets kept

Curation is automatic. Each word and expression is rolled several times, and a
take has to clear two gates:

1. **A duration band.** A single word cannot be checked the way an audiobook
   chunk is: the runner switches off its truncation check below 40 characters
   because seconds-per-character is meaningless on a four-letter word. The
   realistic failure is the opposite one, the model rambling. One take produced
   7.8 seconds of audio for `nolla`.
2. **A transcript check.** faster-whisper transcribes the clip and it has to
   say the expected word, and only that word. A take heard as two words is a
   ramble even when it is short.

The second gate is the verdict and the first is only a screen, which is the
same rule the narration work follows. A take that fails is discarded and
another is rolled.

The matcher allows one character of slack so a clipped `yks` still counts as
`yksi`, but only when the first letter matches. Without that guard `olla`, a
real Finnish word, is one edit away from `nolla` and would be accepted as it.

## What we learned about the expression presets

The script ships twelve presets running from `scream` to `sleepy`. Each is a
way of writing the word plus a set of generation settings.

**They do not reliably produce the expression they name.** Measured across 22
Finnish takes covering all twelve:

| Word | Duration range | Loudness spread | Ordered by intensity? |
|---|---|---|---|
| `nolla` | 0.45 to 1.25 s | 17.0 dB | No |
| `yksi` | 0.47 to 0.54 s | 5.1 dB | No |

For `nolla` the settings clearly did something, but `basic` came out quietest
of all twelve and `dreamy` came out louder than `excited`. For `yksi` the whole
range is 5 dB, unordered, which is take-to-take randomness rather than a
response to the settings.

The honest description is **twelve variants**, not twelve expressions. If a
project needs a genuinely loud clip and a genuinely quiet one, measure the
clips and pick, rather than trusting the preset name.

Two smaller findings, both worth keeping:

**A trailing comma makes the model keep talking.** `"Nolla,"` was heard as
`Ja nolla.`, `On nolla.` and `Hyvää nolla.` A single isolated word wants a full
stop. The `narrate` preset originally used a comma and lost every take to this.

**Very short text can crash the engine.** Chatterbox's alignment analyzer
reduces over a window of frames recorded after alignment finishes. On a short
enough input there are no such frames, the window is empty, and the reduction
raises `Expected reduction dim 1 to have non-zero size`. Every take of `ONE!`
died this way while `ONE!!!` was fine, so re-rolling never gets past it. The
script applies a guard to the installed engine before importing it, in the same
self-healing style as the existing s3gen flow token clamp: an empty window
means no frames after completion, therefore no repetition, and every non-empty
case is left computing exactly what it did before.

## The pitch ladder, and why it lives in the other project

Each kept take is transposed one semitone at a time, twelve steps either side
of its own measured pitch, giving 25 clips per take.

This is not busywork. SongGenerator scores a candidate clip partly on how close
its recorded pitch already is to the note being asked for, and it penalises
anything it has to fold by an octave. Its own runbook puts it bluntly: takes at
new pitches raise the ceiling, and ten more takes at a pitch you already have
change nothing. A recording session cannot cheaply produce the same word at 25
pitches. Doing it offline takes seconds per clip.

It runs there rather than here because that project already owns a
formant-preserving pitch shifter, the fold penalty, the 44.1 kHz working rate,
and the `build_bank` step that writes the index. Rebuilding any of that here
would create a second version of the truth.

One thing did have to change on that side. Its indexer measures each clip's
pitch off the audio, which is the only way to know it for a recording and the
wrong way to know it here: a rung is its root moved by a whole number of
semitones, so the answer is arithmetic. Measuring it instead put 208 of the
1200 clips more than a semitone from where they belonged, the worst by 19,
because the pitch tracker only counts frames it hears as voiced and how many
of those there are depends on the register. The ladder now states each clip's
pitch in a file beside the clips and the indexer reads it.

With that fixed, one song sung from the ladder against the same song sung from
a bank of real recordings: the ceiling on how much of the tune can survive rose
from 0.90 to 0.99, the median shift asked of a clip fell from 8.5 semitones to
2.5, and the share of syllables shunted into the wrong octave fell from 16% to
2%.

## Running it

```powershell
.venv-chatterbox\Scripts\python.exe scripts\build_word_bank.py `
    --language fi --words yksi,nolla --takes 4

.venv-chatterbox\Scripts\python.exe scripts\build_word_bank.py `
    --language en --words one,zero --takes 6
```

Finnish first, then English, never together. The Finnish path loads a finetune
into the engine and the two voices cannot share one loaded model, and each
holds roughly 6 GB of graphics memory.

English gets more takes because short English words hit the engine crash more
often than Finnish ones do.

Output lands under `.local/word_bank/`, with a `contact_<word>.mp3` per word
holding every expression in order. Curation does not wait for anyone to listen
to those, but listening is the only way to find out whether a preset is worth
keeping.

The handover, and everything after it, is documented in SongGenerator's own
workflows runbook, under "Add a bank of synthesized words".
