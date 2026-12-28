"""A resumed conversion must find the chunks the earlier run finished.

Up to 3.24.x the GUI handed the runner a .docx's text in a randomly named
tempfile, and the runner files a run under ``<out>/<stem of the text file>``.
So every run of the same document cached its chunks in a new
``tmpXXXXXXXX`` folder, and every resume logged "cached chunks found: 0/N".
The GUI now uses a stable name (see test_synthesis_orchestrator); these tests
cover the runner side: the same name finds its chunks, and the chunks already
finished under the old random names are picked up instead of being rendered
again, without touching the old folders.
"""

from __future__ import annotations

import pytest

from tests._runner_harness import FIRST, SECOND, _Engine, gca, make_runner


@pytest.fixture
def runner(tmp_path, monkeypatch):
    return make_runner(tmp_path, monkeypatch)


class _DiesAfter(_Engine):
    """Renders ``n`` chunks, then the process "dies" mid-run."""

    def __init__(self, n):
        super().__init__()
        self.left = n

    def generate(self, text, **kwargs):
        if self.left == 0:
            raise KeyboardInterrupt("power cut")
        self.left -= 1
        return super().generate(text, **kwargs)


def _chunk_files(folder):
    return sorted(p.name for p in (folder / ".chunks").glob("chunk_*.wav"))


def test_same_name_twice_reuses_every_chunk(runner, capsys):
    assert runner(_Engine(), name="report_0a1b2c3d4e5f.txt") == 0
    capsys.readouterr()

    again = _Engine()
    assert runner(again, name="report_0a1b2c3d4e5f.txt") == 0

    assert again.calls == []
    assert "cached chunks found: 4/4" in capsys.readouterr().out


def test_two_random_names_used_to_start_over(runner, capsys):
    # What 3.24.x did: a fresh random name per run, and nothing to adopt yet
    # because the first run died before finishing anything.
    with pytest.raises(KeyboardInterrupt):
        runner(_DiesAfter(0), name="tmpaaaa1111.txt")
    capsys.readouterr()

    second = _Engine()
    assert runner(second, name="tmpbbbb2222.txt") == 0
    assert len(second.calls) == 4


def test_resume_picks_up_chunks_finished_under_an_old_random_name(runner, capsys):
    # The interrupted run of an older version: two chunks done, filed under a
    # random name.
    with pytest.raises(KeyboardInterrupt):
        runner(_DiesAfter(2), name="tmpk3j9x2ab.txt")
    old = runner.out / "tmpk3j9x2ab"
    finished_before = _chunk_files(old)
    assert len(finished_before) == 2
    capsys.readouterr()

    # The fixed GUI resumes under the stable name.
    resumed = _Engine()
    assert runner(resumed, name="report_0a1b2c3d4e5f.txt") == 0

    out = capsys.readouterr().out
    assert "reused 2 finished chunk(s) from 1 earlier run folder(s)" in out
    assert "cached chunks found: 2/4" in out
    assert [t for t, _on in resumed.calls] == ["B.", SECOND]
    # The old folder is left exactly as it was.
    assert _chunk_files(old) == finished_before


def test_any_other_folder_with_the_same_chunks_is_used(runner, capsys):
    # The folder of a Word file is named after its text too, so an update that
    # reads it better gives the same book another folder.
    assert runner(_Engine(), name="report_ffffffffffff.txt") == 0
    before = _chunk_files(runner.out / "report_ffffffffffff")
    capsys.readouterr()

    fresh = _Engine()
    assert runner(fresh, name="report_0a1b2c3d4e5f.txt") == 0
    assert fresh.calls == []
    assert "reused 4 finished chunk(s)" in capsys.readouterr().out
    assert _chunk_files(runner.out / "report_ffffffffffff") == before


def test_adopted_chunk_texts_match_the_new_plan(runner, capsys):
    # Keys are content addresses: whatever is adopted is audio for exactly
    # the chunk that needs it, so the assembled book has all four chunks.
    with pytest.raises(KeyboardInterrupt):
        runner(_DiesAfter(3), name="tmpzzzz9999.txt")
    assert runner(_Engine(), name="report_0a1b2c3d4e5f.txt") == 0
    assert runner.assembled[-1] == ["A.", FIRST, "B.", SECOND]


def test_rewriting_an_adopted_chunk_leaves_the_old_folder_alone(runner, capsys):
    # Adopted chunks are hard links. A chunk that turns out unhealthy is
    # rendered again; saving it in place would write through the link into
    # the old folder.
    with pytest.raises(KeyboardInterrupt):
        runner(_DiesAfter(2), name="tmpk3j9x2ab.txt")
    old = runner.out / "tmpk3j9x2ab" / ".chunks"
    for f in old.glob("chunk_*.wav"):
        f.write_text("99.0", encoding="ascii")  # far too long: unhealthy
    capsys.readouterr()

    resumed = _Engine()
    assert runner(resumed, name="report_0a1b2c3d4e5f.txt") == 0

    assert len(resumed.calls) == 4  # both adopted chunks were rendered again
    assert all(f.read_text(encoding="ascii") == "99.0" for f in old.glob("chunk_*.wav"))
    new = runner.out / "report_0a1b2c3d4e5f" / ".chunks"
    assert all(f.read_text(encoding="ascii") != "99.0" for f in new.glob("chunk_*.wav"))


def test_no_resume_does_not_pull_old_chunks_back_in(runner, capsys):
    with pytest.raises(KeyboardInterrupt):
        runner(_DiesAfter(2), name="tmpk3j9x2ab.txt")
    capsys.readouterr()

    fresh = _Engine()
    assert runner(fresh, name="report_0a1b2c3d4e5f.txt", extra=("--no-resume",)) == 0

    assert len(fresh.calls) == 4
    assert "reused" not in capsys.readouterr().out


def test_a_donors_stand_in_silence_is_not_adopted(runner, capsys):
    # An earlier run under a random name gave up on the second chunk and
    # cached silence for it. That silence must not become this run's audio.
    assert runner(_Engine(always_fail={"kappale kertoo"}), name="tmpk3j9x2ab.txt") == 0
    capsys.readouterr()

    resumed = _Engine()
    assert runner(resumed, name="report_0a1b2c3d4e5f.txt") == 0

    assert [t for t, _on in resumed.calls] == [FIRST]
    assert "reused 3 finished chunk(s)" in capsys.readouterr().out


def test_a_donor_whose_record_cannot_be_read_gives_nothing(runner, capsys):
    # Which of its chunks are stand-in silence is unknown, so none is taken.
    with pytest.raises(KeyboardInterrupt):
        runner(_DiesAfter(2), name="tmpk3j9x2ab.txt")
    (runner.out / "tmpk3j9x2ab" / gca.SKIPPED_CHUNKS_FILE).write_text("[{", encoding="utf-8")
    capsys.readouterr()

    fresh = _Engine()
    assert runner(fresh, name="report_0a1b2c3d4e5f.txt") == 0
    assert len(fresh.calls) == 4


def test_an_old_record_does_not_delete_freshly_adopted_chunks(runner, capsys):
    # A crash between recording a skipped chunk and caching its silence
    # leaves a record with no file. Its key may be one a donor has real
    # audio for: adopted, that audio must stay.
    with pytest.raises(KeyboardInterrupt):
        runner(_DiesAfter(2), name="tmpk3j9x2ab.txt")
    donor_keys = [f.stem[len("chunk_"):] for f in
                  (runner.out / "tmpk3j9x2ab" / ".chunks").glob("chunk_*.wav")]
    dest = runner.out / "report_0a1b2c3d4e5f"
    (dest / ".chunks").mkdir(parents=True)
    gca._record_skipped_chunks(dest / gca.SKIPPED_CHUNKS_FILE,
                               [(1, i + 1, "x", k) for i, k in enumerate(donor_keys)])
    capsys.readouterr()

    resumed = _Engine()
    assert runner(resumed, name="report_0a1b2c3d4e5f.txt") == 0
    assert [t for t, _on in resumed.calls] == ["B.", SECOND]
