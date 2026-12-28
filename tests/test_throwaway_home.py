"""The test run must not see the home folder of the person who runs it."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

from src import app_config
from src.engine_installer import PiperInstaller
from src.voice_pack import default_voice_packs_root


def test_the_apps_folders_are_in_a_temp_home():
    home = Path.home()
    assert home.is_relative_to(tempfile.gettempdir())
    for folder in (app_config.CONFIG_FILE, PiperInstaller()._voice_dir,
                   default_voice_packs_root()):
        assert Path(folder).is_relative_to(home), folder


def test_child_processes_get_the_same_home():
    out = subprocess.run(
        [sys.executable, "-c", "import pathlib; print(pathlib.Path.home())"],
        capture_output=True, text=True, check=True)
    assert Path(out.stdout.strip()) == Path.home()
