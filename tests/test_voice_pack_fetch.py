"""Tests for scripts/voice_pack_fetch.py.

Hermetic: no network and no yt-dlp. ``_probe`` and ``_download`` are
monkeypatched; every output dir is a tmp_path.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "voice_pack_fetch",
    Path(__file__).resolve().parents[1] / "scripts" / "voice_pack_fetch.py",
)
vpf = importlib.util.module_from_spec(_spec)
sys.modules["voice_pack_fetch"] = vpf
assert _spec.loader is not None
_spec.loader.exec_module(vpf)

URL = "https://example.com/watch?v=abc123"


@pytest.fixture
def fake(monkeypatch):
    """Patch network functions; returns a state dict with call records."""
    state = {
        "info": {"title": "My Clip: Part 1", "webpage_url": URL,
                 "duration": 12.5},
        "download_calls": [],
        "write": True,
    }

    def _probe(url):
        return dict(state["info"])

    def _download(url, out_dir, name):
        state["download_calls"].append((url, Path(out_dir), name))
        if state["write"]:
            (Path(out_dir) / f"{name}.m4a").write_bytes(b"audio")

    monkeypatch.setattr(vpf, "_probe", _probe)
    monkeypatch.setattr(vpf, "_download", _download)
    return state


# slugify ------------------------------------------------------------------

def test_slugify_replaces_illegal_chars():
    assert vpf.slugify('a/b\\c:d*e?"f<g>h|i') == "a_b_c_d_e_f_g_h_i"


def test_slugify_empty_becomes_source():
    assert vpf.slugify("") == "source"
    assert vpf.slugify("///") == "source"


def test_slugify_caps_at_80():
    assert len(vpf.slugify("x" * 200)) == 80


def test_slugify_lowercases():
    assert vpf.slugify("Hello World") == "hello_world"


# fetch --------------------------------------------------------------------

def test_fresh_fetch_writes_file_and_index(fake, tmp_path):
    res = vpf.fetch(URL, out_dir=tmp_path)
    assert res.name == "my_clip_part_1"
    assert res.path == tmp_path / "my_clip_part_1.m4a"
    assert res.path.is_file()
    assert not res.already_present
    assert res.conflicting_url is None
    assert res.duration_s == 12.5
    text = (tmp_path / "SOURCES.md").read_text(encoding="utf-8")
    assert vpf.SOURCES_TABLE_HEADER in text
    assert f"| `my_clip_part_1` | `my_clip_part_1.m4a` | {URL} |" in text


def test_name_overrides_title_slug(fake, tmp_path):
    res = vpf.fetch(URL, out_dir=tmp_path, name="Speaker Source")
    assert res.name == "speaker_source"
    assert (tmp_path / "speaker_source.m4a").is_file()


def test_second_fetch_is_already_present(fake, tmp_path):
    vpf.fetch(URL, out_dir=tmp_path)
    assert len(fake["download_calls"]) == 1
    res = vpf.fetch(URL, out_dir=tmp_path)
    assert res.already_present
    assert res.conflicting_url is None
    assert len(fake["download_calls"]) == 1
    text = (tmp_path / "SOURCES.md").read_text(encoding="utf-8")
    assert text.count("| `my_clip_part_1` |") == 1


def test_conflicting_address_sets_conflict_and_records_nothing(fake, tmp_path):
    vpf.fetch(URL, out_dir=tmp_path)
    before = (tmp_path / "SOURCES.md").read_text(encoding="utf-8")
    fake["info"]["webpage_url"] = "https://example.com/watch?v=other"
    res = vpf.fetch("https://example.com/watch?v=other", out_dir=tmp_path)
    assert res.already_present
    assert res.conflicting_url == URL
    assert len(fake["download_calls"]) == 1
    assert (tmp_path / "SOURCES.md").read_text(encoding="utf-8") == before


def test_playlist_raises(fake, tmp_path):
    fake["info"]["_type"] = "playlist"
    with pytest.raises(vpf.FetchError, match="playlist"):
        vpf.fetch(URL, out_dir=tmp_path)


def test_probe_exception_wrapped(monkeypatch, tmp_path):
    def boom(url):
        raise RuntimeError("network down")

    monkeypatch.setattr(vpf, "_probe", boom)
    with pytest.raises(vpf.FetchError, match="network down"):
        vpf.fetch(URL, out_dir=tmp_path)


def test_download_without_file_raises(fake, tmp_path):
    fake["write"] = False
    with pytest.raises(vpf.FetchError, match="no .* file"):
        vpf.fetch(URL, out_dir=tmp_path)


def test_download_exception_wrapped(fake, monkeypatch, tmp_path):
    def boom(url, out_dir, name):
        raise RuntimeError("403")

    monkeypatch.setattr(vpf, "_download", boom)
    with pytest.raises(vpf.FetchError, match="download failed"):
        vpf.fetch(URL, out_dir=tmp_path)


# record_source ------------------------------------------------------------

def test_record_source_inserts_after_last_table_row(tmp_path):
    sources = tmp_path / "SOURCES.md"
    sources.write_text(
        "# Title\n\n" + vpf.SOURCES_TABLE_HEADER + "\n|---|---|---|\n"
        "| `a` | `a.m4a` | http://a |\n\nSome trailing prose.\n",
        encoding="utf-8",
    )
    assert vpf.record_source("b", tmp_path / "b.m4a", "http://b", sources)
    lines = sources.read_text(encoding="utf-8").splitlines()
    idx_a = lines.index("| `a` | `a.m4a` | http://a |")
    assert lines[idx_a + 1] == "| `b` | `b.m4a` | http://b |"
    assert lines.index("Some trailing prose.") > idx_a + 1


def test_record_source_no_duplicate(tmp_path):
    sources = tmp_path / "SOURCES.md"
    assert vpf.record_source("a", tmp_path / "a.m4a", "http://a", sources)
    assert not vpf.record_source("a", tmp_path / "a.m4a", "http://a", sources)


# main ---------------------------------------------------------------------

def test_main_success(fake, tmp_path, capsys):
    assert vpf.main([URL, "-o", str(tmp_path)]) == 0
    assert "fetched" in capsys.readouterr().out


def test_main_fetch_error_returns_2(fake, tmp_path, capsys):
    fake["info"]["_type"] = "playlist"
    assert vpf.main([URL, "-o", str(tmp_path)]) == 2
    assert "error:" in capsys.readouterr().err


def test_main_conflict_returns_2(fake, tmp_path):
    assert vpf.main([URL, "-o", str(tmp_path), "--name", "x"]) == 0
    fake["info"]["webpage_url"] = "https://example.com/other"
    assert vpf.main(["https://example.com/other", "-o", str(tmp_path),
                     "--name", "x"]) == 2


def test_main_json_output_is_valid(fake, tmp_path, capsys):
    assert vpf.main([URL, "-o", str(tmp_path), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["name"] == "my_clip_part_1"
    assert data["url"] == URL
    assert data["already_present"] is False
    assert data["conflicting_url"] is None


def test_a_file_put_there_by_hand_is_a_conflict(fake, tmp_path):
    (tmp_path / "mine.m4a").write_bytes(b"another recording")
    res = vpf.fetch(URL, out_dir=tmp_path, name="mine")
    assert res.conflicting_url
    assert not (tmp_path / "SOURCES.md").exists()


def test_a_deleted_files_name_still_belongs_to_its_address(fake, tmp_path, capsys):
    vpf.fetch(URL, tmp_path, name="speaker").path.unlink()
    fake["info"]["webpage_url"] = "https://example.com/other"
    with pytest.raises(vpf.FetchError, match="another address"):
        vpf.fetch("https://example.com/other", tmp_path, name="speaker")
    assert len(fake["download_calls"]) == 1
    fake["info"]["webpage_url"] = URL
    assert vpf.fetch(URL, tmp_path, name="speaker").path.is_file()
