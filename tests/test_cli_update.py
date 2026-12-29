"""Tests for the `update` CLI subcommand (src/cli/update.py).

All network calls are mocked via unittest.mock.patch so no real HTTP
requests are made.  The tests exercise the CLI module in-process
(calling _run_check / _run_apply directly) rather than via subprocess
so that mock.patch can intercept the auto_updater calls.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from src.auto_updater import UpdateInfo
from src.cli import update as update_mod


# ---------------------------------------------------------------------------
# Factories
# ---------------------------------------------------------------------------


def _make_update_info(available: bool, latest: str = "99.0.0") -> UpdateInfo:
    return UpdateInfo(
        available=available,
        current_version="3.13.0",
        latest_version=latest if available else "3.13.0",
        download_url="https://example.com/AudiobookMaker-Setup-99.0.0.exe" if available else "",
        release_notes="SHA-256: " + "a" * 64 if available else "",
        asset_size_bytes=1024 if available else 0,
        sha256="a" * 64 if available else "",
    )


def _args(**kwargs: Any) -> argparse.Namespace:
    """Build a minimal Namespace for CLI functions."""
    defaults = {"json": False, "quiet": False}
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


# ---------------------------------------------------------------------------
# update check — up to date
# ---------------------------------------------------------------------------


class TestUpdateCheckUpToDate:
    def test_exits_0(self, capsys):
        info = _make_update_info(available=False)
        with mock.patch("src.auto_updater.check_for_update", return_value=info):
            rc = update_mod._run_check(_args())
        assert rc == 0

    def test_prints_already_latest(self, capsys):
        info = _make_update_info(available=False)
        with mock.patch("src.auto_updater.check_for_update", return_value=info):
            update_mod._run_check(_args())
        out = capsys.readouterr().out
        assert "Already on latest" in out
        assert "3.13.0" in out


# ---------------------------------------------------------------------------
# update check — update available
# ---------------------------------------------------------------------------


class TestUpdateCheckAvailable:
    def test_exits_0(self, capsys):
        info = _make_update_info(available=True)
        with mock.patch("src.auto_updater.check_for_update", return_value=info):
            rc = update_mod._run_check(_args())
        assert rc == 0

    def test_prints_update_available(self, capsys):
        info = _make_update_info(available=True)
        with mock.patch("src.auto_updater.check_for_update", return_value=info):
            update_mod._run_check(_args())
        out = capsys.readouterr().out
        assert "Update available" in out
        assert "99.0.0" in out
        assert "3.13.0" in out


# ---------------------------------------------------------------------------
# update check --json
# ---------------------------------------------------------------------------


class TestUpdateCheckJson:
    def test_json_up_to_date_parseable(self, capsys):
        info = _make_update_info(available=False)
        with mock.patch("src.auto_updater.check_for_update", return_value=info):
            rc = update_mod._run_check(_args(json=True))
        assert rc == 0
        out = capsys.readouterr().out.strip()
        obj = json.loads(out)
        assert obj["update_available"] is False
        assert obj["current_version"] == "3.13.0"
        assert "latest_version" in obj
        assert "release_url" in obj

    def test_json_update_available_parseable(self, capsys):
        info = _make_update_info(available=True)
        with mock.patch("src.auto_updater.check_for_update", return_value=info):
            rc = update_mod._run_check(_args(json=True))
        assert rc == 0
        out = capsys.readouterr().out.strip()
        obj = json.loads(out)
        assert obj["update_available"] is True
        assert obj["latest_version"] == "99.0.0"
        assert "releases/tag/v99.0.0" in obj["release_url"]

    def test_json_fields_present(self, capsys):
        info = _make_update_info(available=True)
        with mock.patch("src.auto_updater.check_for_update", return_value=info):
            update_mod._run_check(_args(json=True))
        out = capsys.readouterr().out.strip()
        obj = json.loads(out)
        for field in ("current_version", "latest_version", "update_available", "release_url"):
            assert field in obj, f"missing field: {field}"


# ---------------------------------------------------------------------------
# update apply — says how, installs nothing
# ---------------------------------------------------------------------------


class TestUpdateApply:
    """The CLI is a zip and the release installer is the desktop app, so
    running it from here would put that app in the CLI's folder."""

    def _run(self, available=True, frozen=True, **flags):
        info = _make_update_info(available=available)
        with mock.patch.object(sys, "frozen", frozen, create=True), \
             mock.patch("src.auto_updater.check_for_update", return_value=info), \
             mock.patch("src.auto_updater.download_update") as download, \
             mock.patch("src.auto_updater.apply_update") as apply:
            rc = update_mod._run_apply(_args(**flags))
        download.assert_not_called()
        apply.assert_not_called()
        return rc

    def test_the_zip_build_points_at_the_zip(self, capsys):
        assert self._run() == 0
        out = capsys.readouterr().out
        assert "AudiobookMaker-CLI-99.0.0-windows-x64.zip" in out
        assert "/releases/tag/v99.0.0" in out

    def test_the_named_zip_is_the_one_the_release_builds(self):
        workflow = Path(__file__).parent.parent / ".github/workflows/build-release.yml"
        assert '"AudiobookMaker-CLI-$version-windows-x64.zip"' in workflow.read_text(
            encoding="utf-8")

    def test_from_source(self, capsys):
        assert self._run(frozen=False) == 0
        assert "running from source" in capsys.readouterr().out

    def test_up_to_date(self, capsys):
        assert self._run(available=False) == 0
        assert "Already on latest" in capsys.readouterr().out

    def test_json(self, capsys):
        assert self._run(json=True) == 0
        obj = json.loads(capsys.readouterr().out)
        assert obj["update_available"] is True
        assert obj["release_url"] and obj["message"]

    def test_quiet_prints_only_the_link(self, capsys):
        self._run(quiet=True)
        assert capsys.readouterr().out.strip().endswith("/releases/tag/v99.0.0")
        self._run(available=False, quiet=True)
        assert capsys.readouterr().out == ""

    def test_a_failed_check_exits_4(self, capsys):
        with mock.patch("src.auto_updater.urlopen",
                        side_effect=urllib.error.URLError("offline")):
            assert update_mod._run_apply(_args(json=True)) == 4
        assert json.loads(capsys.readouterr().out)["kind"] == "error"


class TestUpdateCheckQuiet:
    def test_prints_only_the_version_or_nothing(self, capsys):
        for available, expected in ((True, "99.0.0\n"), (False, "")):
            info = _make_update_info(available=available)
            with mock.patch("src.auto_updater.check_for_update", return_value=info):
                assert update_mod._run_check(_args(quiet=True)) == 0
            assert capsys.readouterr().out == expected


# ---------------------------------------------------------------------------
# update check — network failure → exit 4
# ---------------------------------------------------------------------------


class TestUpdateCheckNetworkFailure:
    """check_for_update swallows network errors, so the real one runs here.

    Mocking it to raise hid that `update check` said "already on latest"
    while offline."""

    def test_exit_4_on_url_error(self, capsys):
        exc = urllib.error.URLError("Name or service not known")
        with mock.patch(
            "src.auto_updater.urlopen", side_effect=exc
        ):
            rc = update_mod._run_check(_args())
        assert rc == 4

    def test_stderr_message_on_url_error(self, capsys):
        exc = urllib.error.URLError("Name or service not known")
        with mock.patch(
            "src.auto_updater.urlopen", side_effect=exc
        ):
            update_mod._run_check(_args())
        err = capsys.readouterr().err
        assert "update check failed" in err
        assert "Name or service not known" in err

    def test_no_stdout_on_url_error(self, capsys):
        exc = urllib.error.URLError("Name or service not known")
        with mock.patch(
            "src.auto_updater.urlopen", side_effect=exc
        ):
            update_mod._run_check(_args())
        out = capsys.readouterr().out
        assert out == ""

    def test_json_error_shape_on_url_error(self, capsys):
        exc = urllib.error.URLError("Name or service not known")
        with mock.patch(
            "src.auto_updater.urlopen", side_effect=exc
        ):
            rc = update_mod._run_check(_args(json=True))
        assert rc == 4
        out = capsys.readouterr().out.strip()
        obj = json.loads(out)
        assert obj["kind"] == "error"
        assert obj["exit_code"] == 4
        assert "error" in obj

    def test_json_no_stderr_on_url_error(self, capsys):
        exc = urllib.error.URLError("Name or service not known")
        with mock.patch(
            "src.auto_updater.urlopen", side_effect=exc
        ):
            update_mod._run_check(_args(json=True))
        err = capsys.readouterr().err
        assert err == ""

    def test_quiet_exit_4_no_stderr(self, capsys):
        exc = urllib.error.URLError("Name or service not known")
        with mock.patch(
            "src.auto_updater.urlopen", side_effect=exc
        ):
            rc = update_mod._run_check(_args(quiet=True))
        assert rc == 4
        captured = capsys.readouterr()
        assert captured.err == ""
        assert captured.out == ""

    def test_exit_4_on_connection_error(self, capsys):
        exc = ConnectionError("Connection refused")
        with mock.patch(
            "src.auto_updater.urlopen", side_effect=exc
        ):
            rc = update_mod._run_check(_args())
        assert rc == 4

    def test_exit_4_on_os_error(self, capsys):
        exc = OSError("Network unreachable")
        with mock.patch(
            "src.auto_updater.urlopen", side_effect=exc
        ):
            rc = update_mod._run_check(_args())
        assert rc == 4

    def test_success_path_still_exits_0_up_to_date(self, capsys):
        """Control: up-to-date success path must still return 0."""
        info = _make_update_info(available=False)
        with mock.patch("src.auto_updater.check_for_update", return_value=info):
            rc = update_mod._run_check(_args())
        assert rc == 0

    def test_success_path_still_exits_0_update_available(self, capsys):
        """Control: update-available success path must still return 0."""
        info = _make_update_info(available=True)
        with mock.patch("src.auto_updater.check_for_update", return_value=info):
            rc = update_mod._run_check(_args())
        assert rc == 0
