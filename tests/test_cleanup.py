"""Tests for src.cleanup — old install + orphan shortcut detection."""

from __future__ import annotations

import os
import re
import sys
import struct
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from src import cleanup
from src.cleanup import (
    OldInstall,
    OrphanShortcut,
    _is_audiobook_install,
    _read_shortcut_target,
    find_old_installs,
    find_orphan_shortcuts,
    remove_old_install,
    remove_orphan_shortcut,
)


# ---------------------------------------------------------------------------
# _is_audiobook_install
# ---------------------------------------------------------------------------


class TestIsAudiobookInstall:
    def test_recognises_pyinstaller_layout(self, tmp_path: Path) -> None:
        (tmp_path / "AudiobookMaker.exe").write_bytes(b"fake")
        (tmp_path / "_internal").mkdir()
        assert _is_audiobook_install(tmp_path) is True

    def test_recognises_old_layout_with_ffmpeg(self, tmp_path: Path) -> None:
        (tmp_path / "AudiobookMaker.exe").write_bytes(b"fake")
        (tmp_path / "ffmpeg.exe").write_bytes(b"fake")
        assert _is_audiobook_install(tmp_path) is True

    def test_rejects_directory_without_exe(self, tmp_path: Path) -> None:
        (tmp_path / "_internal").mkdir()
        assert _is_audiobook_install(tmp_path) is False

    def test_rejects_exe_only_no_internal(self, tmp_path: Path) -> None:
        (tmp_path / "AudiobookMaker.exe").write_bytes(b"fake")
        assert _is_audiobook_install(tmp_path) is False

    def test_rejects_nonexistent_path(self, tmp_path: Path) -> None:
        assert _is_audiobook_install(tmp_path / "nope") is False


# ---------------------------------------------------------------------------
# find_old_installs
# ---------------------------------------------------------------------------


class TestFindOldInstalls:
    def _make_install(self, root: Path, name: str = "Install") -> Path:
        d = root / name
        d.mkdir(parents=True)
        (d / "AudiobookMaker.exe").write_bytes(b"x" * 1024)
        (d / "_internal").mkdir()
        (d / "_internal" / "data.bin").write_bytes(b"x" * 4096)
        return d

    def test_excludes_current_install(self, tmp_path: Path) -> None:
        running = self._make_install(tmp_path, "Running")
        stale = self._make_install(tmp_path, "Stale")

        with patch("src.cleanup._candidate_install_dirs", autospec=True,
                   return_value=[running, stale]):
            results = find_old_installs(current_exe=running / "AudiobookMaker.exe")

        paths = {r.path for r in results}
        assert stale.resolve() in paths
        assert running.resolve() not in paths

    def test_reports_size(self, tmp_path: Path) -> None:
        stale = self._make_install(tmp_path, "Stale")
        with patch("src.cleanup._candidate_install_dirs", autospec=True,
                   return_value=[stale]):
            results = find_old_installs(current_exe=tmp_path / "OtherApp" / "x.exe")
        assert results[0].size_mb > 0

    def test_skips_non_install_directories(self, tmp_path: Path) -> None:
        empty = tmp_path / "Empty"
        empty.mkdir()
        with patch("src.cleanup._candidate_install_dirs", autospec=True,
                   return_value=[empty]):
            results = find_old_installs(current_exe=tmp_path / "x.exe")
        assert results == []

    def test_deduplicates_same_path(self, tmp_path: Path) -> None:
        stale = self._make_install(tmp_path, "Stale")
        with patch("src.cleanup._candidate_install_dirs", autospec=True,
                   return_value=[stale, stale]):
            results = find_old_installs(current_exe=tmp_path / "x.exe")
        assert len(results) == 1


class TestTheRecordedInstallIsNotOld:
    """Every copy shares one Inno AppId, and the installer records the copy it
    installed last. Starting a leftover old copy must not delete that one."""

    def _make_install(self, root: Path, name: str) -> Path:
        d = root / name
        (d / "_internal").mkdir(parents=True)
        (d / "AudiobookMaker.exe").write_bytes(b"x")
        return d

    def test_the_recorded_copy_is_left_out(self, tmp_path: Path) -> None:
        running = self._make_install(tmp_path, "LeftoverOldCopy")
        newest = self._make_install(tmp_path, "Newest")
        third = self._make_install(tmp_path, "Third")
        with patch("src.cleanup._candidate_install_dirs", autospec=True,
                   return_value=[running, newest, third]), \
             patch("src.cleanup._recorded_install_dir", autospec=True,
                   return_value=newest.resolve()):
            found = find_old_installs(current_exe=running / "AudiobookMaker.exe")
        assert [f.path for f in found] == [third.resolve()]

    def test_the_key_matches_the_installer(self) -> None:
        setup = (Path(__file__).resolve().parent.parent / "installer" / "setup.iss")
        app_id = re.search(r"^AppId=\{(\{[0-9A-F-]+\})",
                           setup.read_text(encoding="utf-8"), re.M).group(1)
        assert cleanup._UNINSTALL_KEY.endswith(f"\\Uninstall\\{app_id}_is1")

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows registry")
    def test_reads_the_folder_from_the_registry(self, tmp_path, monkeypatch) -> None:
        import winreg

        key = r"Software\AudiobookMakerTests\recorded_install"
        monkeypatch.setattr(cleanup, "_UNINSTALL_KEY", key)
        assert cleanup._recorded_install_dir() is None
        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as handle:
                winreg.SetValueEx(handle, "Inno Setup: App Path", 0,
                                  winreg.REG_SZ, str(tmp_path))
            assert cleanup._recorded_install_dir() == tmp_path.resolve()
        finally:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, r"Software\AudiobookMakerTests")


# ---------------------------------------------------------------------------
# Shortcut parsing
# ---------------------------------------------------------------------------


def _build_minimal_lnk(target_path: str) -> bytes:
    """Build a minimal Windows .lnk pointing to target_path.

    Just enough structure for _read_shortcut_target to parse — a real
    Shell Link header (0x4C bytes) with HasLinkInfo flag, followed by
    a LinkInfo section with LocalBasePath = target.
    """
    # Header: 0x4C 0x00 0x00 0x00 + GUID + flags + ... (mostly zeros)
    header = bytearray(0x4C)
    header[0:4] = b"\x4c\x00\x00\x00"  # HeaderSize
    header[20:24] = struct.pack("<I", 0x02)  # flags = HAS_LINK_INFO

    # LinkInfo: size + header_size + flags + offsets + path (ANSI null-terminated)
    target_bytes = target_path.encode("mbcs", errors="replace") + b"\x00"
    # Layout: [size:4][header_size:4][flags:4][volume_id_offset:4]
    #         [local_base_path_offset:4][common_network_offset:4]
    #         [common_path_suffix_offset:4][...path data...]
    li_header_size = 28
    local_base_path_offset = li_header_size
    common_path_suffix_offset = local_base_path_offset + len(target_bytes)
    # The terminating empty suffix is just one null byte
    suffix = b"\x00"
    li_size = common_path_suffix_offset + len(suffix)

    li = bytearray(li_size)
    li[0:4] = struct.pack("<I", li_size)
    li[4:8] = struct.pack("<I", li_header_size)
    li[8:12] = struct.pack("<I", 0x01)  # VolumeIDAndLocalBasePath
    li[16:20] = struct.pack("<I", local_base_path_offset)
    li[24:28] = struct.pack("<I", common_path_suffix_offset)
    li[local_base_path_offset:local_base_path_offset + len(target_bytes)] = target_bytes
    li[common_path_suffix_offset:common_path_suffix_offset + len(suffix)] = suffix

    return bytes(header) + bytes(li)


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="Parses real .lnk files via the Windows-only mbcs codec",
)
class TestFindOrphanShortcuts:
    def test_finds_shortcut_pointing_to_missing_exe(self, tmp_path: Path) -> None:
        shortcut_dir = tmp_path / "shortcuts"
        shortcut_dir.mkdir()
        lnk = shortcut_dir / "AudiobookMaker.lnk"
        missing_target = str(tmp_path / "DoesNotExist" / "AudiobookMaker.exe")
        lnk.write_bytes(_build_minimal_lnk(missing_target))

        with patch("src.cleanup._candidate_shortcut_dirs", autospec=True,
                   return_value=[shortcut_dir]):
            results = find_orphan_shortcuts()

        assert len(results) == 1
        assert results[0].shortcut_path == lnk
        assert "DoesNotExist" in results[0].target_path

    def test_skips_shortcut_with_existing_target(self, tmp_path: Path) -> None:
        shortcut_dir = tmp_path / "shortcuts"
        shortcut_dir.mkdir()
        # Create the target file so it exists
        target_dir = tmp_path / "Real"
        target_dir.mkdir()
        target = target_dir / "AudiobookMaker.exe"
        target.write_bytes(b"fake")

        lnk = shortcut_dir / "AudiobookMaker.lnk"
        lnk.write_bytes(_build_minimal_lnk(str(target)))

        with patch("src.cleanup._candidate_shortcut_dirs", autospec=True,
                   return_value=[shortcut_dir]):
            results = find_orphan_shortcuts()

        assert results == []

    def test_handles_corrupt_lnk_gracefully(self, tmp_path: Path) -> None:
        shortcut_dir = tmp_path / "shortcuts"
        shortcut_dir.mkdir()
        bad = shortcut_dir / "AudiobookMaker.lnk"
        bad.write_bytes(b"not a real lnk file")

        with patch("src.cleanup._candidate_shortcut_dirs", autospec=True,
                   return_value=[shortcut_dir]):
            results = find_orphan_shortcuts()

        # Should not crash; corrupt files are silently skipped
        assert results == []

    def test_ignores_non_audiobook_shortcuts(self, tmp_path: Path) -> None:
        shortcut_dir = tmp_path / "shortcuts"
        shortcut_dir.mkdir()
        # A shortcut with a different name should be ignored
        (shortcut_dir / "OtherApp.lnk").write_bytes(
            _build_minimal_lnk("C:/missing.exe")
        )
        with patch("src.cleanup._candidate_shortcut_dirs", autospec=True,
                   return_value=[shortcut_dir]):
            results = find_orphan_shortcuts()
        assert results == []


def _build_unicode_lnk(target_path: str) -> bytes:
    """A .lnk whose LinkInfo carries both the ANSI path and its UTF-16 copy.

    The 0x24-byte LinkInfo header is the shape Windows writes when the ANSI
    codepage cannot spell the path, so the ANSI copy here has "?" where the
    shell would have put it.
    """
    header = bytearray(0x4C)
    header[0:4] = b"\x4c\x00\x00\x00"
    header[20:24] = struct.pack("<I", 0x02)  # HAS_LINK_INFO

    ansi = target_path.encode("ascii", errors="replace") + b"\x00"
    wide = target_path.encode("utf-16-le") + b"\x00\x00"
    li_header_size = 0x24
    ansi_off = li_header_size
    ansi_suffix_off = ansi_off + len(ansi)
    wide_off = ansi_suffix_off + 1
    wide_suffix_off = wide_off + len(wide)
    li_size = wide_suffix_off + 2

    li = bytearray(li_size)
    li[0:4] = struct.pack("<I", li_size)
    li[4:8] = struct.pack("<I", li_header_size)
    li[8:12] = struct.pack("<I", 0x01)
    li[16:20] = struct.pack("<I", ansi_off)
    li[24:28] = struct.pack("<I", ansi_suffix_off)
    li[28:32] = struct.pack("<I", wide_off)
    li[32:36] = struct.pack("<I", wide_suffix_off)
    li[ansi_off:ansi_off + len(ansi)] = ansi
    li[wide_off:wide_off + len(wide)] = wide
    return bytes(header) + bytes(li)


# What an old updater made of a folder named "Öljyvärit" (a made-up name). Its box-drawing
# letters have no spelling in the ANSI codepage.
GARBLED_DIR = "\u251c\u00fbljyv\u251c\u00f1rit"


class TestShortcutToGarbledFolder:
    """After an update the Start-menu shortcut points into a folder whose name
    the ANSI codepage cannot spell. Reading the ANSI path gave "?" letters, the
    target "did not exist", and the app deleted a working shortcut on every
    launch (logged as a removed broken shortcut after each update)."""

    def test_unicode_copy_of_the_path_is_used(self, tmp_path: Path) -> None:
        target = tmp_path / GARBLED_DIR / "AudiobookMaker.exe"
        lnk = tmp_path / "AudiobookMaker.lnk"
        lnk.write_bytes(_build_unicode_lnk(str(target)))

        assert _read_shortcut_target(lnk) == str(target)

    def test_working_shortcut_into_the_folder_is_kept(self, tmp_path: Path) -> None:
        target = tmp_path / GARBLED_DIR / "AudiobookMaker.exe"
        target.parent.mkdir()
        target.write_bytes(b"exe")
        shortcut_dir = tmp_path / "shortcuts"
        shortcut_dir.mkdir()
        (shortcut_dir / "AudiobookMaker.lnk").write_bytes(_build_unicode_lnk(str(target)))

        with patch("src.cleanup._candidate_shortcut_dirs", autospec=True,
                   return_value=[shortcut_dir]):
            assert find_orphan_shortcuts() == []

    def test_shortcut_whose_unicode_target_is_gone_is_still_found(self, tmp_path: Path) -> None:
        # Once the installer has moved the app back out of the garbled folder,
        # a shortcut still pointing there really is broken.
        target = tmp_path / GARBLED_DIR / "AudiobookMaker.exe"
        shortcut_dir = tmp_path / "shortcuts"
        shortcut_dir.mkdir()
        lnk = shortcut_dir / "AudiobookMaker.lnk"
        lnk.write_bytes(_build_unicode_lnk(str(target)))

        with patch("src.cleanup._candidate_shortcut_dirs", autospec=True,
                   return_value=[shortcut_dir]):
            found = find_orphan_shortcuts()

        assert [o.shortcut_path for o in found] == [lnk]

    @pytest.mark.skipif(sys.platform != "win32", reason="mbcs codec is Windows-only")
    def test_lossy_ansi_path_alone_is_not_a_verdict(self, tmp_path: Path) -> None:
        # Only the ANSI copy, with "?" for the letters it could not spell: the
        # real target is unknown, so the shortcut must be left alone.
        target = tmp_path / GARBLED_DIR / "AudiobookMaker.exe"
        target.parent.mkdir()
        target.write_bytes(b"exe")
        shortcut_dir = tmp_path / "shortcuts"
        shortcut_dir.mkdir()
        lnk = shortcut_dir / "AudiobookMaker.lnk"
        lnk.write_bytes(_build_minimal_lnk(str(target).replace(GARBLED_DIR, "?\u00fbljyv?\u00f1rit")))

        assert _read_shortcut_target(lnk) is None
        with patch("src.cleanup._candidate_shortcut_dirs", autospec=True,
                   return_value=[shortcut_dir]):
            assert find_orphan_shortcuts() == []

    @pytest.mark.skipif(sys.platform != "win32", reason="needs the Windows shell")
    def test_real_shell_shortcut_into_the_folder_is_kept(self, tmp_path: Path) -> None:
        target = tmp_path / GARBLED_DIR / "AudiobookMaker.exe"
        target.parent.mkdir()
        target.write_bytes(b"exe")
        shortcut_dir = tmp_path / "shortcuts"
        shortcut_dir.mkdir()
        lnk = shortcut_dir / "AudiobookMaker.lnk"
        script = (
            "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:ABM_LNK);"
            "$s.TargetPath = $env:ABM_TARGET; $s.Save()"
        )
        env = {**os.environ, "ABM_LNK": str(lnk), "ABM_TARGET": str(target)}
        subprocess.run(["powershell", "-NoProfile", "-Command", script],
                       env=env, check=True, timeout=60)

        with patch("src.cleanup._candidate_shortcut_dirs", autospec=True,
                   return_value=[shortcut_dir]):
            assert find_orphan_shortcuts() == []


# ---------------------------------------------------------------------------
# Cleanup actions
# ---------------------------------------------------------------------------


class TestRemoveOldInstall:
    def test_rmtree_when_no_uninstaller(self, tmp_path: Path) -> None:
        d = tmp_path / "Stale"
        d.mkdir()
        (d / "AudiobookMaker.exe").write_bytes(b"x")
        (d / "_internal").mkdir()
        (d / "_internal" / "x.bin").write_bytes(b"x")

        install = OldInstall(
            path=d, exe_path=d / "AudiobookMaker.exe",
            size_mb=1.0,
        )
        ok, _msg = remove_old_install(install)
        assert ok is True
        assert not d.exists()

    def test_handles_already_removed(self, tmp_path: Path) -> None:
        d = tmp_path / "Gone"
        install = OldInstall(
            path=d, exe_path=d / "AudiobookMaker.exe",
            size_mb=0.0,
        )
        # Should not raise; rmtree on missing path is fine
        ok, _msg = remove_old_install(install)
        # Removing a non-existent dir is "successful" (idempotent)
        assert ok is True

    def test_the_old_uninstaller_is_never_run(self, tmp_path: Path) -> None:
        """It would delete the registry key and shortcut of the copy in use."""
        d = tmp_path / "Stale"
        (d / "_internal").mkdir(parents=True)
        (d / "AudiobookMaker.exe").write_bytes(b"x")
        (d / "unins000.exe").write_bytes(b"x")
        install = OldInstall(
            path=d, exe_path=d / "AudiobookMaker.exe", size_mb=1.0,
        )
        with patch("subprocess.Popen", side_effect=AssertionError("ran something")):
            ok, _msg = remove_old_install(install)
        assert ok is True
        assert not d.exists()

    def test_a_copy_whose_exe_is_locked_is_left_whole(self, tmp_path: Path) -> None:
        """A running or protected copy must not end up half deleted."""
        d = tmp_path / "Running"
        (d / "_internal").mkdir(parents=True)
        (d / "_internal" / "x.bin").write_bytes(b"x")
        (d / "AudiobookMaker.exe").write_bytes(b"x")
        (d / "book.mp3").write_bytes(b"m")
        install = OldInstall(
            path=d, exe_path=d / "AudiobookMaker.exe", size_mb=1.0,
        )
        with patch.object(Path, "unlink", side_effect=PermissionError("in use")):
            ok, msg = remove_old_install(install, rescue_to=tmp_path / "rescued")
        assert ok is False and "in use" in msg
        assert (d / "_internal" / "x.bin").is_file()
        assert (d / "book.mp3").is_file()


class TestRemoveOrphanShortcut:
    def test_deletes_lnk_file(self, tmp_path: Path) -> None:
        lnk = tmp_path / "AudiobookMaker.lnk"
        lnk.write_bytes(b"fake")
        short = OrphanShortcut(shortcut_path=lnk, target_path="C:/missing.exe")
        ok, _msg = remove_orphan_shortcut(short)
        assert ok is True
        assert not lnk.exists()

    def test_returns_false_on_missing(self, tmp_path: Path) -> None:
        lnk = tmp_path / "Missing.lnk"
        short = OrphanShortcut(shortcut_path=lnk, target_path="C:/missing.exe")
        ok, _msg = remove_orphan_shortcut(short)
        assert ok is False


class TestMp3Rescue:
    """User MP3s in an old install must survive cleanup."""

    def _make_install(self, path: Path) -> OldInstall:
        path.mkdir(parents=True, exist_ok=True)
        (path / "AudiobookMaker.exe").write_bytes(b"fake")
        (path / "_internal").mkdir(exist_ok=True)
        return OldInstall(
            path=path, exe_path=path / "AudiobookMaker.exe",
            size_mb=0.1,
        )

    def test_rescues_root_level_mp3(self, tmp_path: Path) -> None:
        old = tmp_path / "old_install"
        inst = self._make_install(old)
        (old / "book.mp3").write_bytes(b"audio-data")

        rescue = tmp_path / "rescue"
        ok, msg = remove_old_install(inst, rescue_to=rescue)
        assert ok is True
        assert (rescue / "book.mp3").is_file()
        assert not old.exists()
        assert "rescued 1 MP3" in msg

    def test_rescues_legacy_audiobooks_subdir(self, tmp_path: Path) -> None:
        old = tmp_path / "old_install"
        inst = self._make_install(old)
        (old / "audiobooks").mkdir()
        (old / "audiobooks" / "texttospeech_1.mp3").write_bytes(b"a")
        (old / "audiobooks" / "texttospeech_2.mp3").write_bytes(b"b")

        rescue = tmp_path / "rescue"
        ok, msg = remove_old_install(inst, rescue_to=rescue)
        assert ok is True
        assert (rescue / "texttospeech_1.mp3").is_file()
        assert (rescue / "texttospeech_2.mp3").is_file()
        assert "rescued 2 MP3" in msg

    def test_handles_name_clash(self, tmp_path: Path) -> None:
        # Rescue dir already has a file with the same name — don't overwrite.
        old = tmp_path / "v3_install"
        inst = self._make_install(old)
        (old / "book.mp3").write_bytes(b"from-old")

        rescue = tmp_path / "rescue"
        rescue.mkdir()
        (rescue / "book.mp3").write_bytes(b"pre-existing")

        ok, _msg = remove_old_install(inst, rescue_to=rescue)
        assert ok is True
        assert (rescue / "book.mp3").read_bytes() == b"pre-existing"
        # The rescued file should be namespaced by the install dir name.
        assert (rescue / "v3_install__book.mp3").read_bytes() == b"from-old"

    def test_no_mp3s_no_rescue_note(self, tmp_path: Path) -> None:
        old = tmp_path / "empty_install"
        inst = self._make_install(old)
        rescue = tmp_path / "rescue"
        ok, msg = remove_old_install(inst, rescue_to=rescue)
        assert ok is True
        assert "rescued" not in msg
        # Rescue dir should not have been created if nothing was rescued.
        assert not rescue.exists()


class TestRemoveOldInstallKeepsConversionWork:
    """A frozen install's default output folder is the install folder, so an old
    install can hold half-finished books' chunk caches. Removing it must not
    take those with it."""

    def _install_with_work(self, tmp_path: Path) -> OldInstall:
        d = tmp_path / "Stale"
        (d / "_internal").mkdir(parents=True)
        (d / "AudiobookMaker.exe").write_bytes(b"x")
        (d / "_internal" / "x.bin").write_bytes(b"x")
        (d / "book_0a1b2c3d4e5f" / ".chunks").mkdir(parents=True)
        (d / "book_0a1b2c3d4e5f" / ".chunks" / "chunk_k.wav").write_bytes(b"w")
        (d / "notes.txt").write_text("mine", encoding="utf-8")
        return OldInstall(path=d, exe_path=d / "AudiobookMaker.exe",
                          size_mb=1.0)

    def test_only_program_files_go(self, tmp_path: Path) -> None:
        inst = self._install_with_work(tmp_path)

        ok, msg = remove_old_install(inst, rescue_to=tmp_path / "rescued")

        assert ok and "conversion files kept" in msg
        assert not (inst.path / "AudiobookMaker.exe").exists()
        assert not (inst.path / "_internal").exists()
        assert (inst.path / "book_0a1b2c3d4e5f" / ".chunks" / "chunk_k.wav").is_file()
        assert (inst.path / "notes.txt").is_file()

    def test_work_in_a_nested_output_folder_is_found(self, tmp_path: Path) -> None:
        d = tmp_path / "Stale"
        (d / "_internal").mkdir(parents=True)
        (d / "AudiobookMaker.exe").write_bytes(b"x")
        (d / "Books" / "Report" / ".chunks").mkdir(parents=True)
        (d / "Books" / "Report" / "01_Text.mp3").write_bytes(b"m")
        inst = OldInstall(path=d, exe_path=d / "AudiobookMaker.exe",
                          size_mb=1.0)

        ok, _msg = remove_old_install(inst, rescue_to=tmp_path / "rescued")

        assert ok and (d / "Books" / "Report" / "01_Text.mp3").is_file()
        assert not (d / "AudiobookMaker.exe").exists()

    def test_a_folder_that_cannot_be_searched_is_kept(self, tmp_path: Path,
                                                      monkeypatch) -> None:
        d = tmp_path / "Stale"
        (d / "_internal").mkdir(parents=True)
        (d / "AudiobookMaker.exe").write_bytes(b"x")
        (d / "private").mkdir()
        inst = OldInstall(path=d, exe_path=d / "AudiobookMaker.exe",
                          size_mb=1.0)
        import src.cleanup as cleanup_mod

        real_walk = os.walk

        def walk(top, *args, onerror=None, **kwargs):
            if Path(top) != d or kwargs:  # shutil uses os.walk too
                yield from real_walk(top, *args, onerror=onerror, **kwargs)
                return
            yield str(top), ["_internal", "private"], ["AudiobookMaker.exe"]
            onerror(PermissionError("denied"))

        monkeypatch.setattr(cleanup_mod.os, "walk", walk)
        ok, _msg = remove_old_install(inst, rescue_to=tmp_path / "rescued")

        assert ok and (d / "private").is_dir()

    def test_a_folder_without_work_is_still_removed(self, tmp_path: Path) -> None:
        d = tmp_path / "Stale"
        (d / "_internal").mkdir(parents=True)
        (d / "AudiobookMaker.exe").write_bytes(b"x")
        inst = OldInstall(path=d, exe_path=d / "AudiobookMaker.exe",
                          size_mb=1.0)

        ok, _msg = remove_old_install(inst, rescue_to=tmp_path / "rescued")

        assert ok and not d.exists()


class TestDamagedUnicodeShortcutIsNotAVerdict:
    """A broken UTF-16 copy must read as "unknown", never as an empty or cut
    path whose absence would get a working shortcut deleted."""

    def _lnk(self, tmp_path: Path, mutate) -> Path:
        data = bytearray(_build_unicode_lnk(r"C:\Apps\AudiobookMaker\AudiobookMaker.exe"))
        mutate(data, 0x4C)  # LinkInfo starts right after the 0x4C header
        lnk = tmp_path / "AudiobookMaker.lnk"
        lnk.write_bytes(bytes(data))
        return lnk

    def test_offset_past_the_end(self, tmp_path: Path) -> None:
        def mutate(data, li):
            data[li + 28:li + 32] = struct.pack("<I", 0xFFFF)
        assert _read_shortcut_target(self._lnk(tmp_path, mutate)) is None

    def test_no_terminator(self, tmp_path: Path) -> None:
        def mutate(data, li):
            del data[-4:]  # drop both terminators at the end of LinkInfo
        assert _read_shortcut_target(self._lnk(tmp_path, mutate)) is None


@pytest.mark.parametrize("make_work", [
    pytest.param(lambda d: (d / "Books" / "Report" / ".chunks").mkdir(parents=True),
                 id="cache-only"),
    pytest.param(lambda d: (d / "Books" / "Report" / ".CHUNKS").mkdir(parents=True),
                 id="cache-mixed-case"),
    pytest.param(lambda d: ((d / "Books" / "Report").mkdir(parents=True),
                            (d / "Books" / "Report" / ".PROGRESS.JSON").write_text("{}")),
                 id="progress-only-mixed-case"),
    *[pytest.param(lambda d, e=ext: ((d / "Books").mkdir(),
                                     (d / "Books" / f"01_Text{e}").write_bytes(b"a")),
                   id=f"audio{ext}")
      for ext in (".mp3", ".WAV", ".m4b", ".m4a")],
])
def test_each_kind_of_nested_work_keeps_the_folder(tmp_path: Path, make_work) -> None:
    from src.cleanup import _holds_conversion_work

    d = tmp_path / "Stale"
    (d / "_internal").mkdir(parents=True)
    (d / "_internal" / "lib.wav").write_bytes(b"bundled, not the user's")
    assert not _holds_conversion_work(d)
    make_work(d)
    assert _holds_conversion_work(d)
