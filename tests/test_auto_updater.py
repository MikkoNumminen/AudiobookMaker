"""Tests for auto_updater module."""

from __future__ import annotations

import hashlib
import sys
import json
import logging
import re
import threading
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src import auto_updater
from src.auto_updater import (
    UpdateInfo,
    _extract_sha256,
    check_for_update,
    clear_pending_marker,
    download_update,
    extract_whats_new,
    read_pending_marker,
    verify_pending_update,
    _write_pending_marker,
    prune_old_installers,
)


# The tests below replace sys.executable with a fake app path.
PYTHON = sys.executable


class TestPruneOldInstallers:
    """prune_old_installers clears stale downloaded installers from UPDATE_DIR."""

    @staticmethod
    def _make(d, *names):
        for n in names:
            (d / n).write_bytes(b"x")

    def test_removes_all_installers(self, tmp_path) -> None:
        self._make(
            tmp_path,
            "AudiobookMaker-Setup-3.17.3.exe",
            "AudiobookMaker-Setup-3.18.1.exe",
            "AudiobookMaker-Setup-3.19.0.exe",
        )
        with patch("src.auto_updater.UPDATE_DIR", tmp_path):
            removed = prune_old_installers()
        assert removed == 3
        assert not list(tmp_path.glob("AudiobookMaker-Setup-*.exe"))

    def test_keep_spares_one(self, tmp_path) -> None:
        self._make(
            tmp_path,
            "AudiobookMaker-Setup-3.18.1.exe",
            "AudiobookMaker-Setup-3.19.0.exe",
        )
        keep = tmp_path / "AudiobookMaker-Setup-3.19.0.exe"
        with patch("src.auto_updater.UPDATE_DIR", tmp_path):
            removed = prune_old_installers(keep=keep)
        assert removed == 1
        assert keep.exists()
        assert not (tmp_path / "AudiobookMaker-Setup-3.18.1.exe").exists()

    def test_ignores_non_installers(self, tmp_path) -> None:
        self._make(
            tmp_path,
            "AudiobookMaker-Setup-3.19.0.exe",
            "notes.txt",
            "unrelated-tool.exe",
        )
        with patch("src.auto_updater.UPDATE_DIR", tmp_path):
            removed = prune_old_installers()
        assert removed == 1
        assert (tmp_path / "notes.txt").exists()
        assert (tmp_path / "unrelated-tool.exe").exists()

    def test_missing_dir_returns_zero(self, tmp_path) -> None:
        with patch("src.auto_updater.UPDATE_DIR", tmp_path / "does-not-exist"):
            assert prune_old_installers() == 0


class TestExtractSha256:
    def test_standard_format(self) -> None:
        notes = "Release notes\nSHA-256: abcd1234" + "0" * 56
        result = _extract_sha256(notes)
        assert result == "abcd1234" + "0" * 56

    def test_lowercase_label(self) -> None:
        hash_val = "a" * 64
        result = _extract_sha256(f"sha256: {hash_val}")
        assert result == hash_val

    def test_backtick_wrapped(self) -> None:
        hash_val = "b" * 64
        result = _extract_sha256(f"SHA-256: `{hash_val}`")
        assert result == hash_val

    def test_no_hash_returns_none(self) -> None:
        assert _extract_sha256("Just release notes") is None
        assert _extract_sha256("") is None

    def test_short_hex_not_matched(self) -> None:
        assert _extract_sha256("SHA-256: abcd1234") is None


class TestExtractWhatsNew:
    """extract_whats_new pulls only the human-readable section out of the
    structured release body the pipeline writes, dropping the title, the
    Installation/CLI sections, and the machine-only SHA-256 lines."""

    # Mirrors the shape build-release.yml emits.
    FULL_BODY = "\n".join([
        "## AudiobookMaker 3.17.4",
        "",
        "### What's new",
        "- Cleaner Finnish narration pauses",
        "- Quieter log panel",
        "",
        "### Installation",
        "Run the installer and dismiss SmartScreen.",
        "",
        "### CLI (command-line interface)",
        "Download the CLI zip.",
        "",
        "SHA-256: " + "a" * 64,
        "CLI: SHA-256: " + "b" * 64,
    ])

    def test_returns_only_the_whats_new_bullets(self) -> None:
        assert extract_whats_new(self.FULL_BODY) == (
            "- Cleaner Finnish narration pauses\n- Quieter log panel"
        )

    def test_drops_installation_cli_and_sha_lines(self) -> None:
        out = extract_whats_new(self.FULL_BODY)
        assert "Installation" not in out
        assert "SHA-256" not in out
        assert "Download the CLI zip" not in out

    def test_empty_when_no_whats_new_section(self) -> None:
        body = (
            "## AudiobookMaker 3.0.0\n\n### Installation\nRun it.\n\n"
            "SHA-256: " + "c" * 64
        )
        assert extract_whats_new(body) == ""

    @pytest.mark.parametrize("value", ["", "   ", None, 123])
    def test_blank_or_non_string_returns_empty(self, value) -> None:
        assert extract_whats_new(value) == ""

    @pytest.mark.parametrize("heading", [
        "### What's new",
        "## Whats New",
        "### What’s new:",   # curly apostrophe + trailing colon
        "#### WHAT'S NEW",
    ])
    def test_tolerates_heading_and_apostrophe_variants(self, heading: str) -> None:
        body = heading + "\n- one\n- two\n### Installation\nx"
        assert extract_whats_new(body) == "- one\n- two"

    def test_stops_at_sha_when_whats_new_is_last_section(self) -> None:
        body = "### What's new\n- only change\n\nSHA-256: " + "d" * 64
        assert extract_whats_new(body) == "- only change"

    def test_handles_crlf_line_endings(self) -> None:
        # GitHub serves release bodies with CRLF; splitlines() must cope and
        # the result must carry no stray carriage returns.
        body = "### What's new\r\n- a change\r\n- another\r\n### Installation\r\nx"
        assert extract_whats_new(body) == "- a change\n- another"

    def test_empty_section_returns_empty(self) -> None:
        # Heading present but immediately followed by the next section.
        body = "### What's new\n### Installation\nRun it.\nSHA-256: " + "e" * 64
        assert extract_whats_new(body) == ""

    # The pipeline now writes the news straight from docs/RELEASE_NOTES_NEXT.md,
    # so a body has no literal "What's new" heading and the news carries its own
    # "###" sub-headings. Stopping at the first heading emptied the banner
    # entirely for v3.23.0 — the update prompt showed a version and no notes.
    SECTIONED_BODY = "\n".join([
        "## AudiobookMaker 3.23.0",
        "",
        "### Continue an interrupted conversion",
        "The app now shows a Continue button.",
        "",
        "### Fixes",
        "- Silence trimming works",
        "",
        "### Installation",
        "Run the installer and dismiss SmartScreen.",
        "",
        "### CLI (command-line interface)",
        "Download the CLI zip.",
        "",
        "---",
        "SHA-256: " + "a" * 64,
        "CLI: SHA-256: " + "b" * 64,
    ])

    def test_keeps_sub_headings_when_notes_are_sectioned(self) -> None:
        out = extract_whats_new(self.SECTIONED_BODY)
        assert "### Continue an interrupted conversion" in out
        assert "The app now shows a Continue button." in out
        assert "### Fixes" in out
        assert "- Silence trimming works" in out

    def test_sectioned_body_still_drops_the_technical_tail(self) -> None:
        out = extract_whats_new(self.SECTIONED_BODY)
        assert "Installation" not in out
        assert "SmartScreen" not in out
        assert "Download the CLI zip" not in out
        assert "SHA-256" not in out
        assert "a" * 64 not in out

    def test_starts_after_title_when_no_whats_new_heading(self) -> None:
        # The title itself must not leak into the banner text.
        out = extract_whats_new(self.SECTIONED_BODY)
        assert not out.startswith("## AudiobookMaker")
        assert "3.23.0" not in out

    def test_stops_at_horizontal_rule(self) -> None:
        body = "## AudiobookMaker 1.0.0\n\n### Fixes\n- a fix\n\n---\nSHA-256: " + "c" * 64
        assert extract_whats_new(body) == "### Fixes\n- a fix"

    def test_bullet_list_is_not_mistaken_for_a_horizontal_rule(self) -> None:
        body = "## AudiobookMaker 1.0.0\n\n- a change\n- another\n\n### Installation\nx"
        assert extract_whats_new(body) == "- a change\n- another"

    def test_no_title_and_no_heading_returns_empty(self) -> None:
        # Hand-written release: caller hides the expander rather than dumping
        # raw markdown into the banner.
        assert extract_whats_new("Just some freeform text about the build.") == ""


class TestUpdateInfoSha256Field:
    def test_dataclass_has_sha256_field(self) -> None:
        info = UpdateInfo(
            available=False,
            current_version="1.0.0",
            latest_version="1.0.0",
            download_url="",
            release_notes="",
            asset_size_bytes=0,
            sha256="",
        )
        assert info.sha256 == ""

    def test_sha256_stores_value(self) -> None:
        hash_val = "c" * 64
        info = UpdateInfo(
            available=True,
            current_version="1.0.0",
            latest_version="2.0.0",
            download_url="https://example.com/installer.exe",
            release_notes="notes",
            asset_size_bytes=1024,
            sha256=hash_val,
        )
        assert info.sha256 == hash_val


# ---------------------------------------------------------------------------
# Helpers for mocking
# ---------------------------------------------------------------------------


def _mock_github_response(
    tag="v3.0.0",
    asset_name="AudiobookMaker-Setup-3.0.0.exe",
    body="",
    assets=None,
    prerelease=False,
):
    """Build a mock urllib response that returns a JSON GitHub release payload."""
    data = {
        "tag_name": tag,
        "body": body,
        "prerelease": prerelease,
        "assets": assets
        if assets is not None
        else [
            {
                "name": asset_name,
                "browser_download_url": "https://example.com/dl.exe",
                "size": 1000,
            }
        ],
    }
    resp = MagicMock()
    resp.read.return_value = json.dumps(data).encode()
    resp.__enter__ = lambda s: s
    resp.__exit__ = MagicMock(return_value=False)
    return resp


def _mock_download_response(content: bytes, status: int = 200):
    """Build a mock urllib response that yields *content* as the download body."""
    buf = BytesIO(content)
    resp = MagicMock()
    resp.status = status
    resp.read = buf.read
    resp.headers = {"Content-Length": str(len(content))}
    resp.__enter__ = lambda s: s
    resp.__exit__ = MagicMock(return_value=False)
    return resp


# ---------------------------------------------------------------------------
# E2E: check_for_update
# ---------------------------------------------------------------------------


class TestCheckForUpdate:
    """End-to-end tests for check_for_update with mocked GitHub API."""

    @patch("src.auto_updater.urlopen")
    def test_newer_version_available(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.return_value = _mock_github_response(tag="v3.0.0")
        info = check_for_update("2.0.0")

        assert info.available is True
        assert info.latest_version == "3.0.0"
        assert info.current_version == "2.0.0"
        assert info.download_url == "https://example.com/dl.exe"
        assert info.asset_size_bytes == 1000

    @patch("src.auto_updater.urlopen")
    def test_same_version_not_available(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.return_value = _mock_github_response(tag="v2.0.0")
        info = check_for_update("2.0.0")

        assert info.available is False

    @patch("src.auto_updater.urlopen")
    def test_older_version_not_available(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.return_value = _mock_github_response(tag="v1.0.0")
        info = check_for_update("2.0.0")

        assert info.available is False

    @patch("src.auto_updater.urlopen")
    def test_network_error_returns_not_available(self, mock_urlopen: MagicMock) -> None:
        from urllib.error import URLError

        mock_urlopen.side_effect = URLError("network down")
        info = check_for_update("2.0.0")

        assert info.available is False
        assert info.current_version == "2.0.0"

    @patch("src.auto_updater.urlopen")
    def test_prerelease_flag_not_offered(self, mock_urlopen: MagicMock) -> None:
        # A higher-numbered release marked prerelease must not be served to the
        # stable channel.
        mock_urlopen.return_value = _mock_github_response(
            tag="v9.0.0", prerelease=True
        )
        info = check_for_update("2.0.0")

        assert info.available is False

    @patch("src.auto_updater.urlopen")
    def test_prerelease_suffix_tag_not_offered(self, mock_urlopen: MagicMock) -> None:
        # Even if the prerelease flag is somehow unset, a SemVer pre-release
        # suffix in the tag is a backstop (_parse_version would drop "-rc1").
        mock_urlopen.return_value = _mock_github_response(
            tag="v9.0.0-rc1", prerelease=False
        )
        info = check_for_update("2.0.0")

        assert info.available is False

    @patch("src.auto_updater.urlopen")
    def test_http_error_returns_not_available(self, mock_urlopen: MagicMock) -> None:
        # A 403 rate-limit / 404 / 5xx must degrade to "no update" (never raise)
        # and be logged with its status code.
        from urllib.error import HTTPError

        mock_urlopen.side_effect = HTTPError(
            "https://api.github.com", 403, "rate limit exceeded", {}, None
        )
        info = check_for_update("2.0.0")

        assert info.available is False
        assert info.current_version == "2.0.0"

    @patch("src.auto_updater.urlopen")
    def test_asset_without_browser_download_url_returns_not_available(
        self, mock_urlopen: MagicMock
    ) -> None:
        api_response = _mock_github_response(
            tag="v3.0.0",
            body="SHA-256: " + "a" * 64,
            assets=[
                {
                    "name": "AudiobookMaker-Setup-3.0.0.exe",
                    "size": 1000,
                },
            ],
        )
        mock_urlopen.return_value = api_response

        info = check_for_update("2.0.0")

        assert info.available is False
        assert info.current_version == "2.0.0"

    @patch("src.auto_updater.urlopen")
    def test_no_exe_asset_returns_not_available(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.return_value = _mock_github_response(
            tag="v3.0.0",
            assets=[
                {
                    "name": "source.tar.gz",
                    "browser_download_url": "https://example.com/src.tar.gz",
                    "size": 500,
                }
            ],
        )
        info = check_for_update("2.0.0")

        assert info.available is False

    @patch("src.auto_updater.urlopen")
    def test_sha256_extracted_from_release_notes(self, mock_urlopen: MagicMock) -> None:
        sha = "a" * 64
        mock_urlopen.return_value = _mock_github_response(
            tag="v3.0.0", body=f"Release notes\nSHA-256: {sha}"
        )
        info = check_for_update("2.0.0")

        assert info.available is True
        assert info.sha256 == sha


class TestCheckForUpdateMalformedResponse:
    """A malformed GitHub response must degrade to 'no update' (or an update
    with empty fields), never raise — check_for_update documents never-raises,
    and a broken update check must not crash the app or its background thread.
    """

    @staticmethod
    def _raw(payload) -> MagicMock:
        resp = MagicMock()
        resp.read.return_value = json.dumps(payload).encode()
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        return resp

    @patch("src.auto_updater.urlopen")
    def test_null_body_does_not_crash(self, mock_urlopen: MagicMock) -> None:
        # body: null -> .get("body") is None; the old .get("body", "") would
        # pass None into _extract_sha256 and raise TypeError.
        mock_urlopen.return_value = _mock_github_response(tag="v3.0.0", body=None)
        info = check_for_update("2.0.0")
        assert info.available is True  # newer tag, valid asset
        assert info.sha256 == ""        # no SHA derivable, but no crash
        assert info.release_notes == ""

    @patch("src.auto_updater.urlopen")
    def test_null_tag_name_returns_no_update(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.return_value = _mock_github_response(tag=None)
        info = check_for_update("2.0.0")
        assert info.available is False
        assert info.current_version == "2.0.0"

    @patch("src.auto_updater.urlopen")
    def test_non_dict_response_returns_no_update(self, mock_urlopen: MagicMock) -> None:
        # A valid-JSON but non-object response (e.g. a list) must not
        # AttributeError on `.get`.
        mock_urlopen.return_value = self._raw(["not", "a", "release", "object"])
        info = check_for_update("2.0.0")
        assert info.available is False

    @patch("src.auto_updater.urlopen")
    def test_github_error_object_returns_no_update(self, mock_urlopen: MagicMock) -> None:
        # GitHub's {"message": "Not Found"} 404 body — a dict with no tag.
        mock_urlopen.return_value = self._raw({"message": "Not Found"})
        info = check_for_update("2.0.0")
        assert info.available is False

    def test_extract_sha256_tolerates_non_string(self) -> None:
        assert _extract_sha256(None) is None  # type: ignore[arg-type]


class TestFailedCheckIsTellable:
    """available=False alone cannot say "offline", so error does."""

    @pytest.mark.parametrize("failure", [
        "HTTPError", "URLError", "not json", "a list", "no tag"])
    @patch("src.auto_updater.urlopen")
    def test_error_is_set(self, mock_urlopen: MagicMock, failure) -> None:
        from urllib.error import HTTPError, URLError
        if failure == "HTTPError":
            mock_urlopen.side_effect = HTTPError("u", 403, "rate limited", {}, None)
        elif failure == "URLError":
            mock_urlopen.side_effect = URLError("offline")
        elif failure == "no tag":
            mock_urlopen.return_value = _mock_github_response(tag=None)
        else:
            mock_urlopen.return_value = _mock_github_response()
            mock_urlopen.return_value.read.return_value = (
                b"<html>" if failure == "not json" else b"[]")
        info = check_for_update("2.0.0")
        assert info.available is False
        assert info.error

    @patch("src.auto_updater.urlopen")
    def test_up_to_date_is_not_an_error(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.return_value = _mock_github_response(tag="v2.0.0")
        assert check_for_update("2.0.0").error == ""


class TestSidecarSha256Fallback:
    """When the release body lacks a SHA-256 line, fall back to the
    `.exe.sha256` sidecar asset uploaded by the release pipeline."""

    @patch("src.auto_updater.urlopen")
    def test_sidecar_used_when_body_lacks_sha(
        self, mock_urlopen: MagicMock
    ) -> None:
        sha = "b" * 64
        api_response = _mock_github_response(
            tag="v3.0.0",
            body="Release notes with no SHA line",
            assets=[
                {
                    "name": "AudiobookMaker-Setup-3.0.0.exe",
                    "browser_download_url": "https://example.com/dl.exe",
                    "size": 1000,
                },
                {
                    "name": "AudiobookMaker-Setup-3.0.0.exe.sha256",
                    "browser_download_url": (
                        "https://example.com/dl.exe.sha256"
                    ),
                    "size": 80,
                },
            ],
        )
        sidecar_response = _mock_download_response(
            f"{sha}  AudiobookMaker-Setup-3.0.0.exe\n".encode()
        )
        mock_urlopen.side_effect = [api_response, sidecar_response]

        info = check_for_update("2.0.0")

        assert info.available is True
        assert info.sha256 == sha

    @patch("src.auto_updater.urlopen")
    def test_body_sha_preferred_over_sidecar(
        self, mock_urlopen: MagicMock
    ) -> None:
        body_sha = "c" * 64
        api_response = _mock_github_response(
            tag="v3.0.0",
            body=f"SHA-256: {body_sha}",
            assets=[
                {
                    "name": "AudiobookMaker-Setup-3.0.0.exe",
                    "browser_download_url": "https://example.com/dl.exe",
                    "size": 1000,
                },
                {
                    "name": "AudiobookMaker-Setup-3.0.0.exe.sha256",
                    "browser_download_url": (
                        "https://example.com/dl.exe.sha256"
                    ),
                    "size": 80,
                },
            ],
        )
        # If the body parses successfully, we should never even fetch the
        # sidecar. Only one urlopen call should happen.
        mock_urlopen.return_value = api_response

        info = check_for_update("2.0.0")

        assert info.sha256 == body_sha
        assert mock_urlopen.call_count == 1

    @patch("src.auto_updater.urlopen")
    def test_no_sidecar_present_returns_empty_sha(
        self, mock_urlopen: MagicMock
    ) -> None:
        mock_urlopen.return_value = _mock_github_response(
            tag="v3.0.0",
            body="No SHA in body",
            assets=[
                {
                    "name": "AudiobookMaker-Setup-3.0.0.exe",
                    "browser_download_url": "https://example.com/dl.exe",
                    "size": 1000,
                },
            ],
        )

        info = check_for_update("2.0.0")

        # available=True (the .exe exists), but sha256 empty so the
        # downloader will refuse with the friendly browser-fallback message.
        assert info.available is True
        assert info.sha256 == ""

    @patch("src.auto_updater.urlopen")
    def test_sidecar_with_unparseable_payload_returns_empty(
        self, mock_urlopen: MagicMock
    ) -> None:
        api_response = _mock_github_response(
            tag="v3.0.0",
            body="No SHA in body",
            assets=[
                {
                    "name": "AudiobookMaker-Setup-3.0.0.exe",
                    "browser_download_url": "https://example.com/dl.exe",
                    "size": 1000,
                },
                {
                    "name": "AudiobookMaker-Setup-3.0.0.exe.sha256",
                    "browser_download_url": (
                        "https://example.com/dl.exe.sha256"
                    ),
                    "size": 80,
                },
            ],
        )
        garbage = _mock_download_response(b"<html>404 Not Found</html>")
        mock_urlopen.side_effect = [api_response, garbage]

        info = check_for_update("2.0.0")

        assert info.available is True
        assert info.sha256 == ""

    @patch("src.auto_updater.urlopen")
    def test_sidecar_non_ascii_payload_does_not_corrupt_to_replacement_chars(
        self, mock_urlopen: MagicMock, caplog
    ) -> None:
        api_response = _mock_github_response(
            tag="v3.0.0",
            body="No SHA in body",
            assets=[
                {
                    "name": "AudiobookMaker-Setup-3.0.0.exe",
                    "browser_download_url": "https://example.com/dl.exe",
                    "size": 1000,
                },
                {
                    "name": "AudiobookMaker-Setup-3.0.0.exe.sha256",
                    "browser_download_url": (
                        "https://example.com/dl.exe.sha256"
                    ),
                    "size": 80,
                },
            ],
        )
        binary_garbage = _mock_download_response(
            b"\xff\xfe\x80\x81 garbage bytes from misconfigured CDN \xc3\x28"
        )
        mock_urlopen.side_effect = [api_response, binary_garbage]

        with caplog.at_level(logging.WARNING, logger="src.auto_updater"):
            info = check_for_update("2.0.0")

        assert info.available is True
        assert info.sha256 == ""
        # The fix's distinguishing behaviour: non-ASCII payloads must
        # raise UnicodeDecodeError (caught and re-emitted as a WARNING
        # log line) instead of silently substituting U+FFFD. Under the
        # old `errors="replace"` code, no WARNING log was emitted and
        # `info.sha256 == ""` would still hold — that assertion alone
        # cannot distinguish the fix from the bug. This caplog check
        # is the actual fix-verifier.
        assert any(
            "not ASCII" in record.getMessage()
            and record.levelno == logging.WARNING
            for record in caplog.records
        ), (
            "Expected a WARNING log naming the non-ASCII payload; "
            "old errors=replace code silently substituted U+FFFD "
            "and never logged."
        )

    @patch("src.auto_updater.urlopen")
    def test_sidecar_network_error_returns_empty(
        self, mock_urlopen: MagicMock
    ) -> None:
        from urllib.error import URLError

        api_response = _mock_github_response(
            tag="v3.0.0",
            body="No SHA in body",
            assets=[
                {
                    "name": "AudiobookMaker-Setup-3.0.0.exe",
                    "browser_download_url": "https://example.com/dl.exe",
                    "size": 1000,
                },
                {
                    "name": "AudiobookMaker-Setup-3.0.0.exe.sha256",
                    "browser_download_url": (
                        "https://example.com/dl.exe.sha256"
                    ),
                    "size": 80,
                },
            ],
        )
        mock_urlopen.side_effect = [api_response, URLError("sidecar 404")]

        info = check_for_update("2.0.0")

        assert info.available is True
        assert info.sha256 == ""

    @patch("src.auto_updater.urlopen")
    def test_sidecar_fetch_uses_bounded_timeout(
        self, mock_urlopen: MagicMock
    ) -> None:
        """A hanging sidecar download must not stall the update flow.

        We only assert that the second urlopen call (the sidecar fetch)
        passes a ``timeout`` keyword — the exact value is a tuning knob.
        """
        sha = "e" * 64
        api_response = _mock_github_response(
            tag="v3.0.0",
            body="No SHA in body",
            assets=[
                {
                    "name": "AudiobookMaker-Setup-3.0.0.exe",
                    "browser_download_url": "https://example.com/dl.exe",
                    "size": 1000,
                },
                {
                    "name": "AudiobookMaker-Setup-3.0.0.exe.sha256",
                    "browser_download_url": (
                        "https://example.com/dl.exe.sha256"
                    ),
                    "size": 80,
                },
            ],
        )
        sidecar_response = _mock_download_response(
            f"{sha}  AudiobookMaker-Setup-3.0.0.exe\n".encode()
        )
        mock_urlopen.side_effect = [api_response, sidecar_response]

        check_for_update("2.0.0")

        # Both calls must have a timeout set; otherwise a slow endpoint
        # could hang the whole update pipeline.
        assert mock_urlopen.call_count == 2
        for call in mock_urlopen.call_args_list:
            timeout = call.kwargs.get("timeout")
            assert timeout is not None and timeout > 0


# ---------------------------------------------------------------------------
# E2E: download_update
# ---------------------------------------------------------------------------


class TestDownloadUpdate:
    """End-to-end tests for download_update with mocked urlopen."""

    def _make_update_info(self, sha256: str = "") -> UpdateInfo:
        return UpdateInfo(
            available=True,
            current_version="2.0.0",
            latest_version="3.0.0",
            download_url="https://example.com/dl.exe",
            release_notes="",
            asset_size_bytes=len(b"fake-installer-bytes"),
            sha256=sha256,
        )

    @patch("src.auto_updater.urlopen")
    def test_download_writes_file(self, mock_urlopen: MagicMock, tmp_path) -> None:
        content = b"fake-installer-bytes"
        mock_urlopen.return_value = _mock_download_response(content)

        update = self._make_update_info(sha256=hashlib.sha256(content).hexdigest())

        with patch("src.auto_updater.UPDATE_DIR", tmp_path):
            dest = download_update(update)
            assert dest.exists()
            assert dest.read_bytes() == content
            assert dest.name == "AudiobookMaker-Setup-3.0.0.exe"
            # cleanup
            dest.unlink(missing_ok=True)

    @patch("src.auto_updater.urlopen")
    def test_missing_sha256_raises_before_download(
        self, mock_urlopen: MagicMock, tmp_path
    ) -> None:
        """Without a published SHA-256 we must refuse to download at all."""
        mock_urlopen.return_value = _mock_download_response(b"anything")
        update = self._make_update_info(sha256="")

        with patch("src.auto_updater.UPDATE_DIR", tmp_path):
            import pytest

            with pytest.raises(RuntimeError, match="No SHA-256"):
                download_update(update)

            # Network must not have been hit and no file should exist.
            mock_urlopen.assert_not_called()
            expected_path = tmp_path / "AudiobookMaker-Setup-3.0.0.exe"
            assert not expected_path.exists()

    @patch("src.auto_updater.urlopen")
    def test_sha256_mismatch_raises_and_deletes(
        self, mock_urlopen: MagicMock, tmp_path
    ) -> None:
        content = b"fake-installer-bytes"
        wrong_sha = "b" * 64
        mock_urlopen.return_value = _mock_download_response(content)

        update = self._make_update_info(sha256=wrong_sha)

        with patch("src.auto_updater.UPDATE_DIR", tmp_path):
            import pytest

            with pytest.raises(RuntimeError, match="Integrity check failed"):
                download_update(update)

            expected_path = tmp_path / "AudiobookMaker-Setup-3.0.0.exe"
            assert not expected_path.exists()

    @patch("src.auto_updater.urlopen")
    def test_sha256_match_succeeds(self, mock_urlopen: MagicMock, tmp_path) -> None:
        content = b"fake-installer-bytes"
        correct_sha = hashlib.sha256(content).hexdigest()
        mock_urlopen.return_value = _mock_download_response(content)

        update = self._make_update_info(sha256=correct_sha)

        with patch("src.auto_updater.UPDATE_DIR", tmp_path):
            dest = download_update(update)
            assert dest.exists()
            assert dest.read_bytes() == content
            # The verified file is promoted from .part — no .part left behind.
            assert not (tmp_path / (dest.name + ".part")).exists()
            dest.unlink(missing_ok=True)

    @patch("src.auto_updater.urlopen")
    def test_a_dropped_connection_is_not_reported_as_tampering(
        self, mock_urlopen: MagicMock, tmp_path
    ) -> None:
        from src.auto_updater import IntegrityError

        mock_urlopen.return_value = _mock_download_response(b"fake-inst")
        update = self._make_update_info(sha256="b" * 64)
        with patch("src.auto_updater.UPDATE_DIR", tmp_path):
            with pytest.raises(RuntimeError, match="stopped early") as exc:
                download_update(update)
        assert not isinstance(exc.value, IntegrityError)
        assert list(tmp_path.iterdir()) == []

    @patch("src.auto_updater.urlopen")
    def test_failure_leaves_no_exe_or_part(
        self, mock_urlopen: MagicMock, tmp_path
    ) -> None:
        """A failed download (here, a SHA mismatch) must leave neither a fake
        .exe nor an orphaned .part — only a verified file becomes the .exe."""
        import pytest
        content = b"fake-installer-bytes"
        mock_urlopen.return_value = _mock_download_response(content)
        update = self._make_update_info(sha256="b" * 64)  # wrong

        with patch("src.auto_updater.UPDATE_DIR", tmp_path):
            with pytest.raises(RuntimeError, match="Integrity check failed"):
                download_update(update)
            assert list(tmp_path.glob("AudiobookMaker-Setup-*.exe")) == []
            assert list(tmp_path.glob("AudiobookMaker-Setup-*.part")) == []

    @patch("src.auto_updater.urlopen")
    def test_http_non_200_raises_clear_error(
        self, mock_urlopen: MagicMock, tmp_path
    ) -> None:
        import pytest
        mock_urlopen.return_value = _mock_download_response(b"err", status=500)
        update = self._make_update_info(sha256="a" * 64)

        with patch("src.auto_updater.UPDATE_DIR", tmp_path):
            with pytest.raises(RuntimeError, match="HTTP 500"):
                download_update(update)
            assert list(tmp_path.glob("AudiobookMaker-Setup-*.part")) == []

    @patch("src.auto_updater.urlopen")
    def test_http_error_from_asset_url_reports_code(
        self, mock_urlopen: MagicMock, tmp_path
    ) -> None:
        # urlopen raises HTTPError for a 4xx/5xx asset URL; the user should see
        # the status code, not a meaningless disk-full / generic message.
        import pytest
        from urllib.error import HTTPError
        mock_urlopen.side_effect = HTTPError(
            "https://example.com/dl.exe", 404, "Not Found", {}, None
        )
        update = self._make_update_info(sha256="a" * 64)

        with patch("src.auto_updater.UPDATE_DIR", tmp_path):
            with pytest.raises(RuntimeError, match="HTTP 404"):
                download_update(update)
            assert list(tmp_path.glob("AudiobookMaker-Setup-*.part")) == []

    @patch("src.auto_updater.urlopen")
    def test_disk_full_reports_space(
        self, mock_urlopen: MagicMock, tmp_path
    ) -> None:
        import errno
        import pytest
        mock_urlopen.return_value = _mock_download_response(b"data")
        update = self._make_update_info(sha256="a" * 64)

        class _FullFile:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def write(self, _data):
                raise OSError(errno.ENOSPC, "No space left on device")

        with patch("src.auto_updater.UPDATE_DIR", tmp_path), patch(
            "src.auto_updater.open", lambda *a, **k: _FullFile(), create=True
        ):
            with pytest.raises(RuntimeError, match="disk space"):
                download_update(update)
            assert list(tmp_path.glob("AudiobookMaker-Setup-*.part")) == []

    @patch("src.auto_updater.urlopen")
    def test_unreadable_after_write_reports_quarantine(
        self, mock_urlopen: MagicMock, tmp_path
    ) -> None:
        # The file writes fine but can't be read back to hash it — the typical
        # signature of antivirus quarantining a fresh .exe.
        import pytest
        content = b"data"
        mock_urlopen.return_value = _mock_download_response(content)
        update = self._make_update_info(sha256=hashlib.sha256(content).hexdigest())

        with patch("src.auto_updater.UPDATE_DIR", tmp_path), patch(
            "pathlib.Path.read_bytes", side_effect=OSError("quarantined")
        ):
            with pytest.raises(RuntimeError, match="antivirus"):
                download_update(update)
            assert list(tmp_path.glob("AudiobookMaker-Setup-*.part")) == []

    @patch("src.auto_updater.urlopen")
    def test_cancel_event_stops_download(
        self, mock_urlopen: MagicMock, tmp_path
    ) -> None:
        cancel = threading.Event()
        cancel.set()  # pre-cancelled

        mock_urlopen.return_value = _mock_download_response(b"x" * 10000)
        update = self._make_update_info(sha256="d" * 64)

        with patch("src.auto_updater.UPDATE_DIR", tmp_path):
            import pytest

            with pytest.raises(RuntimeError, match="cancelled"):
                download_update(update, cancel_event=cancel)

            expected_path = tmp_path / "AudiobookMaker-Setup-3.0.0.exe"
            assert not expected_path.exists()

    @patch("src.auto_updater.urlopen")
    def test_network_error_raises_and_cleans_up(
        self, mock_urlopen: MagicMock, tmp_path
    ) -> None:
        from urllib.error import URLError

        mock_urlopen.side_effect = URLError("connection reset")
        update = self._make_update_info(sha256="e" * 64)

        with patch("src.auto_updater.UPDATE_DIR", tmp_path):
            import pytest

            with pytest.raises(RuntimeError, match="Download failed"):
                download_update(update)

            expected_path = tmp_path / "AudiobookMaker-Setup-3.0.0.exe"
            assert not expected_path.exists()

    @patch("src.auto_updater.urlopen")
    def test_keyboard_interrupt_cleans_up_partial_file(
        self, mock_urlopen: MagicMock, tmp_path
    ) -> None:
        """A KeyboardInterrupt mid-download must not leave a partial .exe.

        If we left it behind, a subsequent retry path (or worse, a naive
        launcher that sees the file) could execute a truncated installer.
        """
        import pytest

        class _KeyboardKillingResp:
            headers = {"Content-Length": "1000"}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def __init__(self):
                self._calls = 0

            def read(self, _size):
                self._calls += 1
                if self._calls == 1:
                    return b"x" * 256
                raise KeyboardInterrupt()

        mock_urlopen.return_value = _KeyboardKillingResp()
        update = self._make_update_info(sha256="f" * 64)

        with patch("src.auto_updater.UPDATE_DIR", tmp_path):
            with pytest.raises(KeyboardInterrupt):
                download_update(update)

            expected_path = tmp_path / "AudiobookMaker-Setup-3.0.0.exe"
            assert not expected_path.exists(), (
                "Partial .exe leaked after KeyboardInterrupt"
            )

    @patch("src.auto_updater.urlopen")
    def test_system_exit_cleans_up_partial_file(
        self, mock_urlopen: MagicMock, tmp_path
    ) -> None:
        """SystemExit (e.g. thread abort) must still delete the partial file."""
        import pytest

        class _SystemExitResp:
            headers = {"Content-Length": "1000"}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def __init__(self):
                self._calls = 0

            def read(self, _size):
                self._calls += 1
                if self._calls == 1:
                    return b"y" * 256
                raise SystemExit(1)

        mock_urlopen.return_value = _SystemExitResp()
        update = self._make_update_info(sha256="a" * 64)

        with patch("src.auto_updater.UPDATE_DIR", tmp_path):
            with pytest.raises(SystemExit):
                download_update(update)

            expected_path = tmp_path / "AudiobookMaker-Setup-3.0.0.exe"
            assert not expected_path.exists()


# ---------------------------------------------------------------------------
# Pending update marker — self-heal for failed silent installs
# ---------------------------------------------------------------------------


class TestPendingMarker:
    """Tests for the marker file that lets the app detect a failed silent update."""

    def _patch_marker(self, tmp_path):
        """Context helper that redirects PENDING_MARKER to tmp_path.

        Also redirects UPDATE_RESULT (the installer-exit-code file, which
        _write_pending_marker / clear_pending_marker now touch) to tmp_path so
        tests never read or unlink the developer's real one, and stubs out the
        legacy-path migration so tests can't pick up a real stale marker.
        """
        from contextlib import ExitStack
        from pathlib import Path
        marker = tmp_path / "marker.json"
        legacy = tmp_path / "legacy_marker.json"  # does not exist
        result = tmp_path / "result.json"
        stack = ExitStack()
        stack.enter_context(patch("src.auto_updater.PENDING_MARKER", marker))
        stack.enter_context(patch("src.auto_updater.UPDATE_RESULT", result))
        stack.enter_context(
            patch("src.auto_updater._LEGACY_PENDING_MARKER", legacy)
        )
        return stack, marker

    def test_write_and_read_roundtrip(self, tmp_path) -> None:
        from pathlib import Path
        ctx, marker = self._patch_marker(tmp_path)
        with ctx:
            _write_pending_marker("3.0.0", Path("/fake/installer.exe"))
            result = read_pending_marker()
            assert result is not None
            assert result["expected_version"] == "3.0.0"
            assert "installer.exe" in result["installer_path"]

    def test_read_returns_none_when_missing(self, tmp_path) -> None:
        ctx, _ = self._patch_marker(tmp_path)
        with ctx:
            assert read_pending_marker() is None

    def test_clear_removes_marker(self, tmp_path) -> None:
        from pathlib import Path
        ctx, marker = self._patch_marker(tmp_path)
        with ctx:
            _write_pending_marker("3.0.0", Path("/fake/installer.exe"))
            assert marker.exists()
            clear_pending_marker()
            assert not marker.exists()

    def test_verify_success_when_version_matches(self, tmp_path) -> None:
        """When running version >= expected, marker is cleared."""
        from pathlib import Path
        ctx, marker = self._patch_marker(tmp_path)
        with ctx:
            _write_pending_marker("3.0.0", Path("/fake/installer.exe"))
            result = verify_pending_update("3.0.0")
            assert result is None
            assert not marker.exists()

    def test_verify_returns_marker_when_version_still_old(self, tmp_path) -> None:
        """When running version < expected, the silent install failed → return marker."""
        from pathlib import Path
        ctx, marker = self._patch_marker(tmp_path)
        with ctx:
            _write_pending_marker("3.0.0", Path("/fake/installer.exe"))
            result = verify_pending_update("2.9.0")
            assert result is not None
            assert result["expected_version"] == "3.0.0"
            assert marker.exists()  # kept for the GUI to handle

    def test_verify_keeps_marker_when_installer_exit_nonzero(self, tmp_path) -> None:
        """A non-zero silent-installer exit is a FAILURE even if the version
        advanced — Inno can swap the .exe and still abort on a locked file."""
        import json
        from pathlib import Path
        ctx, marker = self._patch_marker(tmp_path)
        result = tmp_path / "result.json"
        with ctx:
            _write_pending_marker("3.0.0", Path("/fake/installer.exe"))
            result.write_text(json.dumps({"exit_code": 5}))
            out = verify_pending_update("3.0.0")  # version matches!
            assert out is not None
            assert out["expected_version"] == "3.0.0"
            assert marker.exists()  # kept so the GUI offers the visible fallback

    def test_verify_success_when_version_matches_and_exit_zero(self, tmp_path) -> None:
        import json
        from pathlib import Path
        ctx, marker = self._patch_marker(tmp_path)
        result = tmp_path / "result.json"
        with ctx:
            _write_pending_marker("3.0.0", Path("/fake/installer.exe"))
            result.write_text(json.dumps({"exit_code": 0}))
            assert verify_pending_update("3.0.0") is None
            assert not marker.exists()
            assert not result.exists()  # cleared alongside the marker

    def test_write_marker_clears_stale_result(self, tmp_path) -> None:
        """Starting a new update drops a previous attempt's exit code so it
        can't be misread as this attempt's outcome."""
        import json
        from pathlib import Path
        ctx, marker = self._patch_marker(tmp_path)
        result = tmp_path / "result.json"
        with ctx:
            result.write_text(json.dumps({"exit_code": 5}))
            _write_pending_marker("3.0.0", Path("/fake/installer.exe"))
            assert not result.exists()

    def test_clear_pending_marker_also_clears_result(self, tmp_path) -> None:
        import json
        from pathlib import Path
        ctx, marker = self._patch_marker(tmp_path)
        result = tmp_path / "result.json"
        with ctx:
            _write_pending_marker("3.0.0", Path("/fake/installer.exe"))
            result.write_text(json.dumps({"exit_code": 0}))
            clear_pending_marker()
            assert not marker.exists()
            assert not result.exists()

    def test_read_update_result_missing_and_corrupt(self, tmp_path) -> None:
        from src.auto_updater import read_update_result
        ctx, _ = self._patch_marker(tmp_path)
        result = tmp_path / "result.json"
        with ctx:
            assert read_update_result() is None  # missing → None
            for junk in (b"not json", b"\xff\xfe\x00", b"[]", b"5"):
                result.write_bytes(junk)
                assert read_update_result() is None  # corrupt → None (degrade)

    def test_a_corrupt_marker_never_stops_the_launch(self, tmp_path) -> None:
        """Read on every start, so a file cut short by a power loss that
        raised here kept the app from opening at all."""
        from src.auto_updater import is_post_update_launch
        ctx, marker = self._patch_marker(tmp_path)
        with ctx:
            for junk in (b"", b"\xff\xfe\x00", b"[]", b'"x"'):
                marker.write_bytes(junk)
                assert is_post_update_launch("3.0.0") is False
                assert verify_pending_update("3.0.0") is None

    def test_verify_ignores_stale_marker_older_than_24h(self, tmp_path) -> None:
        import json
        import time
        from pathlib import Path
        ctx, marker = self._patch_marker(tmp_path)
        with ctx:
            marker.write_text(json.dumps({
                "expected_version": "3.0.0",
                "installer_path": "/fake/installer.exe",
                "started_at": time.time() - 25 * 3600,  # > 24h ago
            }))
            result = verify_pending_update("2.9.0")
            assert result is None
            assert not marker.exists()

    def test_verify_returns_none_when_no_marker(self, tmp_path) -> None:
        ctx, _ = self._patch_marker(tmp_path)
        with ctx:
            assert verify_pending_update("2.0.0") is None

    def test_verify_handles_corrupt_marker(self, tmp_path) -> None:
        ctx, marker = self._patch_marker(tmp_path)
        with ctx:
            marker.write_text("not json")
            # Should return None (treats corrupt as "no marker")
            assert verify_pending_update("2.0.0") is None

    def test_legacy_marker_migrated_on_read(self, tmp_path) -> None:
        """A marker in the old system-temp location is honored once, then removed."""
        import json
        new_marker = tmp_path / "marker.json"
        legacy_marker = tmp_path / "legacy_marker.json"
        legacy_marker.write_text(json.dumps({
            "expected_version": "3.0.0",
            "installer_path": "/fake/installer.exe",
            "started_at": 0,
        }))
        with patch("src.auto_updater.PENDING_MARKER", new_marker), \
             patch("src.auto_updater._LEGACY_PENDING_MARKER", legacy_marker):
            result = read_pending_marker()
            assert result is not None
            assert result["expected_version"] == "3.0.0"
            # Legacy file removed after the one-time read.
            assert not legacy_marker.exists()
            # Subsequent read finds nothing.
            assert read_pending_marker() is None

    def test_write_creates_parent_dir(self, tmp_path) -> None:
        """write_pending_marker creates ~/.audiobookmaker/ if it doesn't exist."""
        from pathlib import Path
        new_dir = tmp_path / "subdir" / "nested"
        new_marker = new_dir / "marker.json"
        legacy = tmp_path / "legacy.json"
        with patch("src.auto_updater.PENDING_MARKER", new_marker), \
             patch("src.auto_updater._LEGACY_PENDING_MARKER", legacy):
            assert not new_dir.exists()
            _write_pending_marker("3.0.0", Path("/fake/installer.exe"))
            assert new_marker.exists()


# ---------------------------------------------------------------------------
# apply_update: orphan-file cleanup when Popen fails
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="apply_update's Popen path uses the Windows-only CREATE_NO_WINDOW",
)
class TestApplyUpdatePopenCleanup:
    """If subprocess.Popen raises inside apply_update, the splash .ps1 and
    relaunch .bat we just wrote to %TEMP% must be cleaned up. Otherwise
    every failed update run leaks two scripts into the user's temp dir."""

    def test_popen_failure_removes_both_script_files(
        self, tmp_path, monkeypatch
    ) -> None:
        import pytest
        from unittest.mock import patch
        from pathlib import Path
        from src import auto_updater

        # Route %TEMP% to tmp_path so the scripts are easy to find.
        monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))

        fake_installer = tmp_path / "installer.exe"
        fake_installer.write_bytes(b"fake")

        icon_dir = tmp_path / "app" / "_internal" / "assets"
        icon_dir.mkdir(parents=True)
        (icon_dir / "icon.png").write_bytes(b"\x89PNG")

        # Popen raises -> cleanup branch must remove both script files.
        def boom(*args, **kwargs):
            raise OSError("cmd.exe missing")

        # Neutralise the single-instance release + sys.executable lookup.
        monkeypatch.setattr(
            "src.auto_updater.sys.executable", str(tmp_path / "app" / "app.exe")
        )
        (tmp_path / "app" / "app.exe").write_bytes(b"fake")

        fake_single_instance = type(
            "M", (), {"release": staticmethod(lambda: None)}
        )()
        monkeypatch.setitem(
            __import__("sys").modules, "src.single_instance", fake_single_instance
        )

        with patch("src.auto_updater.subprocess.Popen", side_effect=boom), \
             patch("src.auto_updater._write_pending_marker", lambda *a, **k: None):
            with pytest.raises(OSError, match="cmd.exe missing"):
                auto_updater.apply_update(fake_installer)

        # Neither leftover should survive.
        assert not (tmp_path / "audiobookmaker_splash.ps1").exists(), (
            "splash .ps1 leaked after Popen failure"
        )
        assert not (tmp_path / "audiobookmaker_relaunch.bat").exists(), (
            "relaunch .bat leaked after Popen failure"
        )


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="apply_update's relaunch path is Windows-only (CREATE_NO_WINDOW, os._exit)",
)
class TestApplyUpdateClosesOrphans:
    """The relaunch .bat must close any remaining app instance BEFORE running
    the silent installer. A second window — or an old app a prior failed
    update relaunched — otherwise locks the install files and Inno aborts with
    exit code 5 (observed in the field), which snowballs into a multi-instance
    jam. The kill targets the real exe image name and runs before the install."""

    def test_relaunch_bat_kills_app_before_installer(self, tmp_path, monkeypatch):
        from unittest.mock import patch
        from src import auto_updater

        monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
        fake_installer = tmp_path / "installer.exe"
        fake_installer.write_bytes(b"fake")
        icon_dir = tmp_path / "app" / "_internal" / "assets"
        icon_dir.mkdir(parents=True)
        (icon_dir / "icon.png").write_bytes(b"\x89PNG")
        # Use a DISTINCT exe name so the assertion proves the taskkill image
        # name is DERIVED from the running exe (Path(sys.executable).name), not
        # a hardcoded "AudiobookMaker.exe" literal that would pass either way.
        app_exe = tmp_path / "app" / "CustomName.exe"
        app_exe.write_bytes(b"fake")
        monkeypatch.setattr("src.auto_updater.sys.executable", str(app_exe))

        fake_single_instance = type("M", (), {"release": staticmethod(lambda: None)})()
        monkeypatch.setitem(sys.modules, "src.single_instance", fake_single_instance)

        class _ExitCalled(Exception):
            pass

        def fake_exit(_code):
            raise _ExitCalled()

        popen_kwargs = {}

        def fake_popen(*_a, **k):
            popen_kwargs.update(k)

        # Popen is a no-op (so the .bat is written and NOT cleaned up); os._exit
        # is intercepted so the test process survives and the .bat persists.
        with patch("src.auto_updater.subprocess.Popen", fake_popen), \
             patch("src.auto_updater._write_pending_marker", lambda *a, **k: None), \
             patch("src.auto_updater.os._exit", fake_exit):
            with pytest.raises(_ExitCalled):
                auto_updater.apply_update(fake_installer)

        bat = (tmp_path / "audiobookmaker_relaunch.bat").read_text(encoding="utf-8")
        assert 'taskkill /F /IM "%ABM_APPEXE_NAME%"' in bat, bat
        assert popen_kwargs["env"]["ABM_APPEXE_NAME"] == "CustomName.exe"
        # And it must precede the installer invocation (else it can't unlock).
        assert bat.index("taskkill") < bat.index("/VERYSILENT"), (
            "taskkill must run before the silent install"
        )

    def test_splash_never_locks_the_picture_the_installer_replaces(self) -> None:
        source = Path(auto_updater.__file__).read_text(encoding="utf-8")
        script = source[source.index("splash_ps1.write_text("):source.index("$form.ShowDialog()")]
        code = "\n".join(l for l in script.splitlines() if not l.strip().startswith("#"))
        assert "FromStream" in code and "FromFile" not in code

    def test_relaunch_bat_records_installer_exit_code(self, tmp_path, monkeypatch):
        from unittest.mock import patch
        from src import auto_updater

        monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr(
            "src.auto_updater.UPDATE_RESULT", tmp_path / "result.json"
        )
        fake_installer = tmp_path / "installer.exe"
        fake_installer.write_bytes(b"fake")
        icon_dir = tmp_path / "app" / "_internal" / "assets"
        icon_dir.mkdir(parents=True)
        (icon_dir / "icon.png").write_bytes(b"\x89PNG")
        app_exe = tmp_path / "app" / "App.exe"
        app_exe.write_bytes(b"fake")
        monkeypatch.setattr("src.auto_updater.sys.executable", str(app_exe))
        fake_single_instance = type("M", (), {"release": staticmethod(lambda: None)})()
        monkeypatch.setitem(sys.modules, "src.single_instance", fake_single_instance)

        class _ExitCalled(Exception):
            pass

        def fake_exit(_code):
            raise _ExitCalled()

        with patch("src.auto_updater.subprocess.Popen", lambda *a, **k: None), \
             patch("src.auto_updater._write_pending_marker", lambda *a, **k: None), \
             patch("src.auto_updater.os._exit", fake_exit):
            with pytest.raises(_ExitCalled):
                auto_updater.apply_update(fake_installer)

        bat = (tmp_path / "audiobookmaker_relaunch.bat").read_text(encoding="utf-8")
        # The installer exit code is captured and written where the relaunched
        # app reads it, so a failed silent install can't masquerade as success.
        assert 'set "EXITCODE=%ERRORLEVEL%"' in bat, bat
        assert '>"%RESULT%" echo {"exit_code": %EXITCODE%}' in bat, bat
        assert bat.index("EXITCODE") < bat.index('start "" "%APPEXE%"')
        # If that write fails, the file still says "running", and an app
        # started without --installed would close at once.
        assert 'start "" "%APPEXE%" --installed' in bat, bat


@pytest.mark.skipif(
    sys.platform != "win32", reason="runs the relaunch .bat through cmd.exe"
)
class TestRelaunchBatInstallDirNames:
    """Field report: an app installed under "Äänikirjat" relaunched from a
    new "├ä├ñnikirjat" folder after an auto-update. The .bat carried the path
    as UTF-8 and cmd.exe decoded it in the OEM codepage, so the silent install
    went to the garbled folder. This runs the generated .bat's own variable
    setup in a real cmd.exe and checks the path still resolves.

    An install folder with a batch or PowerShell special character used to be
    refused outright, so such an app could never update."""

    @pytest.mark.parametrize("folder", [
        "Äänikirjat", "Books & Audio", "100% ^books^", "%TEMP%", "$home `x` (1)!",
    ])
    def test_install_dir_reaches_cmd_intact(self, tmp_path, monkeypatch, folder):
        import subprocess
        from unittest.mock import patch
        from src import auto_updater

        monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr("src.auto_updater.UPDATE_RESULT", tmp_path / "result.json")
        fake_installer = tmp_path / "installer.exe"
        fake_installer.write_bytes(b"fake")
        app_dir = tmp_path / folder / "AudiobookMaker"
        (app_dir / "_internal" / "assets").mkdir(parents=True)
        (app_dir / "_internal" / "assets" / "icon.png").write_bytes(b"\x89PNG")
        app_exe = app_dir / "AudiobookMaker.exe"
        app_exe.write_bytes(b"fake")
        monkeypatch.setattr("src.auto_updater.sys.executable", str(app_exe))
        fake_single_instance = type("M", (), {"release": staticmethod(lambda: None)})()
        monkeypatch.setitem(sys.modules, "src.single_instance", fake_single_instance)

        class _ExitCalled(Exception):
            pass

        def fake_exit(_code):
            raise _ExitCalled()

        popen_kwargs = {}

        def fake_popen(*_a, **k):
            popen_kwargs.update(k)

        with patch("src.auto_updater.subprocess.Popen", fake_popen), \
             patch("src.auto_updater._write_pending_marker", lambda *a, **k: None), \
             patch("src.auto_updater.os._exit", fake_exit):
            with pytest.raises(_ExitCalled):
                auto_updater.apply_update(fake_installer)

        bat = (tmp_path / "audiobookmaker_relaunch.bat").read_bytes().decode("ascii")
        # Keep the script's variable setup (everything before the first blank
        # line), then check the variables the installer and relaunch use.
        setup = bat.split("\r\n\r\n")[0]
        # The real installer call, with an "installer" that notes its /DIR.
        install_line = next(ln for ln in bat.split("\r\n") if "/VERYSILENT" in ln)
        args_seen = tmp_path / "args.txt"
        probe = tmp_path / "probe.bat"
        found = tmp_path / "found.txt"
        probe.write_bytes(
            (
                setup + "\r\n"
                f'if exist "%APPDIR%\\AudiobookMaker.exe" if exist "%APPEXE%" '
                f'echo ok>"{found}"\r\n'
                + install_line.replace(
                    '"%INSTALLER%"',
                    f'"{PYTHON}" -I -c "import sys;'
                    f"open(r'{args_seen}','w',encoding='utf-8')"
                    f'.write(sys.argv[-1])"',
                )
                + "\r\n"
            ).encode("ascii")
        )
        # CREATE_NO_WINDOW like the real launch: a fresh console starts in the
        # system OEM codepage. Inheriting a UTF-8 (65001) developer console
        # would make even the old in-file path resolve.
        subprocess.run(
            ["cmd.exe", "/c", str(probe)], env=popen_kwargs["env"], timeout=30,
            check=True, creationflags=subprocess.CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        assert found.exists(), f"cmd.exe could not resolve {folder!r}"
        assert args_seen.read_text(encoding="utf-8") == f"/DIR={app_dir}"
        assert popen_kwargs["env"]["ABM_ICON"] == str(
            app_dir / "_internal" / "assets" / "icon.png"
        )
        assert folder not in (tmp_path / "audiobookmaker_splash.ps1").read_text("ascii")


class TestInstallConsistency:
    """A bundled build stamp lets the app detect a partial update (new .exe +
    stale bundled data files) that the version check alone can't see."""

    def _patch_frozen(self, tmp_path):
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(
            patch("src.auto_updater.sys.frozen", True, create=True)
        )
        stack.enter_context(
            patch("src.auto_updater.sys._MEIPASS", str(tmp_path), create=True)
        )
        return stack

    def test_installed_build_version_none_in_dev(self) -> None:
        from src.auto_updater import installed_build_version
        # Not frozen → None (the test process isn't a frozen build).
        assert installed_build_version() is None

    def test_installed_build_version_reads_stamp(self, tmp_path) -> None:
        from src.auto_updater import installed_build_version, BUILD_STAMP_NAME
        (tmp_path / BUILD_STAMP_NAME).write_text("3.20.1\n", encoding="utf-8")
        with self._patch_frozen(tmp_path):
            assert installed_build_version() == "3.20.1"

    def test_installed_build_version_missing_stamp(self, tmp_path) -> None:
        from src.auto_updater import installed_build_version
        with self._patch_frozen(tmp_path):
            assert installed_build_version() is None

    def test_detect_consistent_when_stamp_matches(self, tmp_path) -> None:
        from src import auto_updater
        from src.auto_updater import detect_inconsistent_install, BUILD_STAMP_NAME
        (tmp_path / BUILD_STAMP_NAME).write_text(
            auto_updater.APP_VERSION, encoding="utf-8"
        )
        with self._patch_frozen(tmp_path):
            assert detect_inconsistent_install() is None

    def test_detect_inconsistent_when_stamp_differs(self, tmp_path) -> None:
        from src.auto_updater import detect_inconsistent_install, BUILD_STAMP_NAME
        # Stamp from an OLDER build than the running APP_VERSION → mismatch.
        (tmp_path / BUILD_STAMP_NAME).write_text("0.0.1", encoding="utf-8")
        with self._patch_frozen(tmp_path):
            assert detect_inconsistent_install() == "0.0.1"

    def test_detect_none_in_dev_mode(self) -> None:
        from src.auto_updater import detect_inconsistent_install
        assert detect_inconsistent_install() is None

    def test_detect_none_when_stamp_absent(self, tmp_path) -> None:
        # Frozen build with no stamp (a pre-stamp release) must NOT false-alarm.
        from src.auto_updater import detect_inconsistent_install
        with self._patch_frozen(tmp_path):
            assert detect_inconsistent_install() is None

    def test_spec_regex_still_matches_app_version(self) -> None:
        """The PyInstaller spec extracts APP_VERSION with this regex to write
        the build stamp; guard that it still matches the real declaration."""
        import re
        from pathlib import Path
        from src.auto_updater import APP_VERSION
        text = Path("src/auto_updater.py").read_text(encoding="utf-8")
        m = re.search(r'APP_VERSION\s*=\s*"([^"]+)"', text)
        assert m is not None and m.group(1) == APP_VERSION


class TestAnUpdateThatIsNotFinished:
    """The .exe is the first file the installer replaces, so the new version
    number alone says nothing about the rest."""

    @pytest.fixture(autouse=True)
    def _state(self, tmp_path, monkeypatch):
        monkeypatch.setattr(auto_updater, "UPDATE_RESULT", tmp_path / "result.json")
        monkeypatch.setattr(auto_updater, "PENDING_MARKER", tmp_path / "pending.json")
        monkeypatch.setattr(
            auto_updater, "_LEGACY_PENDING_MARKER", tmp_path / "legacy.json")
        # As the relaunch script writes it.
        auto_updater.UPDATE_RESULT.write_text('{"running": true}', encoding="utf-8")
        auto_updater.PENDING_MARKER.write_text(json.dumps(
            {"expected_version": "3.0.0", "installer_path": "s.exe",
             "started_at": __import__("time").time()}), encoding="utf-8")

    def test_one_that_was_cut_off_counts_as_failed(self) -> None:
        assert verify_pending_update("3.0.0") is not None

    def test_the_app_stays_out_of_a_running_installers_way(self, monkeypatch) -> None:
        monkeypatch.setattr(auto_updater, "installer_is_running", lambda: True)
        assert auto_updater.update_is_being_installed() is True
        # An installer the user started by hand: nothing would reopen the app.
        auto_updater.clear_update_result()
        monkeypatch.setattr(auto_updater, "installer_is_running", lambda: True)
        assert auto_updater.update_is_being_installed() is False


    def test_the_seconds_before_the_installer_has_started(self, monkeypatch) -> None:
        monkeypatch.setattr(auto_updater, "installer_is_running", lambda: False)
        written = auto_updater.UPDATE_RESULT.stat().st_mtime
        for later, busy in ((1, True), (119, True), (121, False), (-60, False)):
            monkeypatch.setattr(auto_updater.time, "time", lambda: written + later)
            assert auto_updater.update_is_being_installed() is busy, later
        monkeypatch.setattr(auto_updater.time, "time", lambda: written + 1)
        auto_updater.UPDATE_RESULT.write_text('{"exit_code": 0}', encoding="utf-8")
        assert auto_updater.update_is_being_installed() is False

    def _as_installed(self, monkeypatch, tmp_path, stamp: str | None) -> None:
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
        if stamp is not None:
            (tmp_path / "build_stamp.txt").write_text(stamp, encoding="utf-8")

    @pytest.mark.parametrize("stamp", ["3.24.4", None])
    def test_an_update_that_an_older_version_started(
        self, monkeypatch, tmp_path, stamp,
    ) -> None:
        """Its script writes no record until the installer has finished."""
        auto_updater.UPDATE_RESULT.unlink()
        monkeypatch.setattr(auto_updater, "installer_is_running", lambda: True)
        monkeypatch.setattr(auto_updater, "APP_VERSION", "3.99.0")
        self._as_installed(monkeypatch, tmp_path, stamp)
        assert auto_updater.update_is_being_installed() is True
        self._as_installed(monkeypatch, tmp_path, "3.99.0")  # copied last
        assert auto_updater.update_is_being_installed() is False

    @pytest.mark.parametrize("record", ['{"running": true}', '{"exit_code": 5}'])
    def test_a_version_installed_by_hand_afterwards_is_fine(
        self, monkeypatch, tmp_path, record,
    ) -> None:
        auto_updater.UPDATE_RESULT.write_text(record, encoding="utf-8")
        self._as_installed(monkeypatch, tmp_path, "2.9.0")  # half finished
        assert verify_pending_update("3.0.0") is not None
        self._as_installed(monkeypatch, tmp_path, "3.0.0")
        assert verify_pending_update("3.0.0") is None
        assert not auto_updater.PENDING_MARKER.exists()


class TestInstallerFileOrder:
    def test_stamp_comes_last_and_the_splash_picture_is_never_replaced(self) -> None:
        iss = (Path(__file__).parent.parent / "installer" / "setup.iss").read_text(encoding="utf-8")
        files = iss[iss.index("\n[Files]"):iss.index("\n[Icons]")]
        code = re.sub(r"\\\n\s*", "", "\n".join(
            l for l in files.splitlines() if not l.startswith(";")))
        entries = re.findall(r'^Source: "([^"]+)"(.*)$', code, re.M)
        assert "icon.png" in entries[0][1] and "build_stamp.txt" in entries[0][1]
        by_name = {src.rsplit("\\", 1)[1]: rest for src, rest in entries}
        assert "onlyifdoesntexist" in by_name["icon.png"]
        assert entries[-1][0].endswith("build_stamp.txt")

    def test_what_an_unattended_update_needs(self) -> None:
        folder = Path(__file__).parent.parent / "installer"
        iss = (folder / "setup.iss").read_text(encoding="utf-8")
        assert re.search(r"^CloseApplications=force$", iss, re.M)
        assert re.search(r"^RedirectionGuard=no$", iss, re.M)
        assert "__pycache__" in iss[iss.index("\n[UninstallDelete]"):]
        # Both starts happen while the installer's own mutex still exists.
        assert 'Parameters: "--installed"' in iss
        assert "'--installed'" in (folder / "keep_install_dir.iss").read_text(
            encoding="utf-8")

    def test_the_app_and_the_installer_agree_on_the_mutex(self) -> None:
        from src import process_lock
        iss = (Path(__file__).parent.parent / "installer" / "setup.iss").read_text(encoding="utf-8")
        name = re.search(r"^SetupMutex=(\S+)$", iss, re.M).group(1)
        with patch.object(process_lock, "_mutex_exists", return_value=True) as seen:
            assert process_lock.installer_is_running()
        seen.assert_called_once_with(name)
