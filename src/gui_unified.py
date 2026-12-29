"""Unified AudiobookMaker GUI — single window that replaced gui.py and the retired launcher.py.

Combines the simple launcher's one-click workflow with the advanced settings
panel from the original gui.py. All engines are dispatched through the same
queue-based event loop: Chatterbox runs as a subprocess via launcher_bridge,
while Edge-TTS / Piper / VoxCPM2 run in-process on a background thread.

Entry point::

    python -m src.gui_unified
    # or: from src.gui_unified import run; run()

Supports Finnish and English UI languages.
Uses CustomTkinter for a modern look with dark/light mode support.
"""

from __future__ import annotations

import hashlib
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import uuid
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Optional, Sequence

import customtkinter as ctk

from src import _audio_player, app_config, error_log
from src.auto_updater import (
    check_for_update, download_update, apply_update,
    APP_VERSION, GITHUB_REPO, UpdateInfo,
    is_post_update_launch, _no_update, extract_whats_new,
)
from src import gui_style
from src.gui_builders import (
    build_action_row,
    build_engine_bar,
    build_header_bar,
    build_settings_frame,
)
from src.file_moves import copy_into_place, long_path
from src.gui_synth_mixin import MAX_CHUNK_CHARS, MIN_CHUNK_CHARS, SynthMixin
from src.gui_update_mixin import UpdateMixin
from src.ffmpeg_path import get_ffmpeg_dir, setup_ffmpeg_path
from src.launcher_bridge import ChatterboxRunner, ProgressEvent
from src.ocr_path import tesseract_lang_for
from src.process_lock import any_process_busy
from src.pdf_parser import (
    BookMetadata,
    Chapter,
    ParsedBook,
)
from src.epub_parser import parse_epub
from src.synthesis_orchestrator import (
    InprocessRequest,
    can_write_to,
    default_output_dir,
    needs_ocr,
    next_available_numbered_path,
    note_delivered,
    read_opening,
    reserve_output_path,
    parse_book,
    run_inprocess_synthesis,
    suggest_output_path,
)
try:
    from src import duration_estimate as _duration_estimate
except Exception:  # pragma: no cover — module might be stubbed in parallel dev
    _duration_estimate = None  # type: ignore
from src.tts_base import EngineStatus, TTSEngine, Voice, get_engine, list_engines
from src.version_manifest import is_engine_load_failure
from src.tts_engine import TTSConfig, chapters_to_speech, quick_failure
from src.voice_pack import (
    PACK_ARCHIVE_SUFFIX,
    VoicePack,
    VoicePackError,
    base_model_requirements,
    default_voice_packs_root,
    export_pack,
    install_pack_source,
    list_packs,
)

# Single import point for every TTS engine. See src/engine_registry.py
# for the list (developer-only engines like VoxCPM2 are guarded there).
from src import engine_registry  # noqa: F401


logger = logging.getLogger(__name__)

# Event kinds the pump deliberately does not act on. `log` and `signal` are
# already surfaced by the raw-line logging at the top of the loop;
# `setup_total` and `chapter_start` carry counts the chunk events restate.
# Anything NOT listed here and not handled is logged as unexpected.
def _output_size_bytes(path: str) -> int:
    """Size of a finished MP3, or of all MP3s in a per-chapter folder."""
    target = Path(path)
    try:
        files = target.glob("*.mp3") if target.is_dir() else [target]
        return sum(f.stat().st_size for f in files)
    except OSError:
        return 0


_IGNORED_EVENT_KINDS = frozenset({
    "log", "signal", "setup_total", "chapter_start",
})


# ---------------------------------------------------------------------------
# Repo root (needed for Chatterbox runner script resolution)
# ---------------------------------------------------------------------------

# In dev mode, this is the repo root. In a PyInstaller bundle, this is
# the _MEIPASS temp directory (or the app directory for onedir builds).
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    _APP_ROOT = Path(sys._MEIPASS)
else:
    _APP_ROOT = Path(__file__).resolve().parent.parent
_REPO_ROOT = _APP_ROOT

# ---------------------------------------------------------------------------
# CustomTkinter appearance
# ---------------------------------------------------------------------------

# Apply the custom "Cold Forge" palette (cool slate + electric blue).
# Dark is the default; light mode still renders cleanly via the (light, dark)
# pairs baked into every token.
gui_style.apply_theme("dark")

# Lines that represent a successful chunk/chapter progress step. These are
# routed to the green "success" log tag so every gain is visible at a glance.
# Examples that should match:
#   [chapter 1/1] chunk 2/3 (2/3 total) - 0m13s elapsed, ...
#   [chapter 1/1] idx=0 title='Text' chunks=3
_PROGRESS_SUCCESS_RE = re.compile(
    r"\[chapter\s+\d+/\d+\]\s+(?:chunk\s+\d+/\d+|idx=\d+)"
)

def _detect_system_language() -> str:
    """Return 'fi' if the system locale is Finnish, 'en' otherwise."""
    import locale
    try:
        lang = locale.getdefaultlocale()[0] or ""
        if lang.lower().startswith("fi"):
            return "fi"
    except Exception:
        pass
    return "en"


# ---------------------------------------------------------------------------
# UI constants
# ---------------------------------------------------------------------------

WINDOW_TITLE = f"AudiobookMaker v{APP_VERSION}"
WINDOW_MIN_W = 780
WINDOW_MIN_H = 860

LANGUAGES = {
    "Suomi": "fi",
    "English": "en",
}

SPEED_OPTIONS = {
    "fi": {
        "Hidas (-25%)": "-25%",
        "Normaali": "+0%",
        "Nopea (+25%)": "+25%",
        "Erittäin nopea (+50%)": "+50%",
    },
    "en": {
        "Slow (-25%)": "-25%",
        "Normal": "+0%",
        "Fast (+25%)": "+25%",
        "Very fast (+50%)": "+50%",
    },
}

OUTPUT_MODES = {
    "fi": {
        "Yksi MP3": "single",
        "Yksi MP3 per luku": "chapters",
    },
    "en": {
        "Single MP3": "single",
        "One MP3 per chapter": "chapters",
    },
}

def _preview_file(prefix: str) -> str:
    """A new temporary MP3 for something to listen to once.

    Removes the earlier ones, except one that is still open in the player.
    """
    folder = Path(tempfile.gettempdir()) / "audiobookmaker-preview"
    folder.mkdir(exist_ok=True)
    for old in folder.glob("*.mp3"):
        try:
            # Another window may be making one right now.
            if time.time() - old.stat().st_mtime > 3600:
                old.unlink()
        except OSError:
            pass
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".mp3", dir=folder)
    os.close(fd)
    return path


# Short sample sentences for voice preview.
_SAMPLE_TEXT = {
    "fi": "Tämä on ääninäyte valitulla äänellä.",
    "en": "This is a voice sample with the selected voice.",
}


# Display-name tags per language for the single Chatterbox "Grandmom" voice.
# Chatterbox language routing + voice list moved to src.tts_chatterbox_bridge
# so every engine exposes its metadata through the same TTSEngine contract.

# Engine status colours — kept as named module-level aliases for call-site
# readability. Source of truth is ``gui_style.STATUS_DOT`` so the palette
# lives in one place. Each value is a (light, dark) tuple that CTkLabel
# accepts directly for its ``text_color`` parameter.
_CLR_READY = gui_style.STATUS_DOT["ready"]
_CLR_NEEDS_SETUP = gui_style.STATUS_DOT["needs_setup"]
_CLR_UNAVAILABLE = gui_style.STATUS_DOT["unavailable"]

# ---------------------------------------------------------------------------
# Translatable UI strings
# ---------------------------------------------------------------------------

_STRINGS = {
    "fi": {
        "window_title": "AudiobookMaker",
        "header_tagline": "Kirjasi, luettuna.",
        "section_voice": "Ääni",
        "tab_pdf": "Kirja",
        "tab_text": "Teksti",
        "text_placeholder": "Kirjoita tai liitä teksti tähän...",
        "settings_frame": "Asetukset",
        "engine_label": "Moottori:",
        "install_engines": "Asenna moottoreita\u2026",
        "status_ready": "Valmis",
        "language_label": "Kieli:",
        "speed_label": "Nopeus:",
        "voice_label": "Ääni:",
        "test_voice": "Testaa ääni",
        "ref_audio_label": "Ref. ääni:",
        "browse": "Selaa\u2026",
        "clear": "Tyhjennä",
        "voice_desc_label": "Äänityyli:",
        "output_mode_label": "Tuloste:",
        "per_chapter_unsupported": "Tämä moottori tekee yhden MP3-tiedoston. Luvuittain jako toimii vain Edge-TTS:llä.",
        "output_single": "Yksi MP3",
        "output_chapters": "Yksi MP3 per luku",
        "save_label": "Tallenna:",
        "status_label": "Tila:",
        "status_ready_msg": "Valitse PDF tai kirjoita teksti aloittaaksesi.",
        "convert": "Muunna",
        "make_sample": "Tee n\u00e4yte",
        "making_sample": "Tehd\u00e4\u00e4n n\u00e4ytett\u00e4\u2026",
        "sample_run_saved": "N\u00e4yte tallennettu: {path}",
        "cancel": "Peruuta",
        "open_folder": "Avaa kansio",
        "show_log": "Näytä loki",
        "hide_log": "Piilota loki",
        "save_error_log": "Tallenna virheloki…",
        "save_error_log_done": "Virheloki tallennettu: {path} — lähetä tämä tiedosto kehittäjälle.",
        "save_error_log_empty": "Lokia ei vielä ole — aja jotain ensin.",
        "log_file_filter": "Lokitiedosto",
        "ui_language": "Käyttöliittymä:",
        "converting": "Muunnetaan...",
        "runner_died": "Muunnos keskeytyi odottamatta (koodi {rc}). Jo tehdyt osat on tallennettu.",
        "continue_btn": "Jatka keskeytynyttä",
        "resuming_count": "Jatketaan: {done}/{total} osaa jo valmiina",
        "resume_available": "Keskeytynyt muunnos: {name}, {done}/{total} osaa valmiina. Jatka-painike käyttää jo tehdyt osat uudelleen.",
        "resume_available_nocount": "Keskeytynyt muunnos: {name}. Jatka-painike käyttää jo tehdyt osat uudelleen.",
        "resume_auto_retrying": "Muunnos keskeytyi. Yritetään automaattisesti uudelleen (yritys {n}). Jo tehdyt osat säilyvät.",
        "resume_auto_failed": "Muunnos keskeytyi myös automaattisen uudelleenyrityksen jälkeen. Jo tehdyt osat on tallennettu.",
        "resume_started": "Yritetään jatkaa keskeytynyttä muunnosta.",
        "resume_nothing_reused": "Aiemmasta ajosta ei löytynyt käytettäviä valmiita osia, joten muunnos alkaa alusta.",
        "resume_voice_changed": "Ääni on eri kuin keskeytyneessä muunnoksessa. Jatkaminen vaihtaisi kertojan kesken kirjan. Valitse alkuperäinen ääni tai aloita alusta.",
        "resume_reference_missing": "Keskeytyneen muunnoksen referenssiääntä ei löydy: {path}. Palauta tiedosto, niin muunnos voi jatkua samalla äänellä, tai aloita alusta.",
        "resume_reference_changed": "Referenssiäänen tiedosto on muuttunut keskeytyneen muunnoksen jälkeen: {path}. Jatkaminen vaihtaisi äänen kesken kirjan. Palauta alkuperäinen tiedosto tai aloita alusta.",
        "resume_pack_changed": "Äänipaketti {name} on vaihdettu keskeneräisen muunnoksen jälkeen, joten loppu kuulostaisi erilaiselta. Muunna kirja alusta.",
        "resume_source_missing": "Alkuperäistä tiedostoa ei löydy enää: {path}",
        "resume_language_changed": "Kieli on eri kuin keskeytyneessä muunnoksessa ({saved}). Jatkaminen sekoittaisi kaksi ääntä. Vaihda kieleksi {saved} tai aloita alusta.",
        "resume_must_restart": "Keskeytyneessä muunnoksessa osan pituus oli {saved} merkkiä. Sitä ei voi enää käyttää, koska niin pitkistä osista jäi puhetta pois. Muunnos on aloitettava alusta.",
        "resume_in_other_window": "Tätä muunnosta tehdään parhaillaan toisessa AudiobookMaker-ikkunassa.",
        "resume_folder_missing": "Keskeytyneen muunnoksen kansiota ei löydy: {folder}. Valitse tallennuspaikaksi kansio, jossa valmiit osat ovat nyt, ja paina Jatka uudelleen.",
        "resume_retry_refused": "Automaattista uudelleenyritystä ei tehty. {reason}",
        "resume_pack_missing": "Keskeytyneen muunnoksen äänipakettia ei löydy: {path}",
        "final_copy_failed": "Äänikirja on valmis, mutta sitä ei voitu tallentaa paikkaan {target} ({error}). Valmis tiedosto on tässä: {path}",
        "loading_engine": "Ladataan moottoria\u2026 (ensimm\u00e4inen kerta lataa mallit, voi kest\u00e4\u00e4 minuutteja)",
        "gpu_fallback_title": "N\u00e4yt\u00f6nohjain ei toimi t\u00e4m\u00e4n asennuksen kanssa",
        "gpu_fallback_msg": (
            "N\u00e4yt\u00f6nohjain {gpu} (laskentakyky {cap}) ei toimi asennetun "
            "torch-version {torch} kanssa.\n\n"
            "T\u00e4m\u00e4 muunnos jatkuu suorittimella (CPU). Se toimii, mutta on "
            "paljon hitaampi.\n\n"
            "Korjaus: kun muunnos on valmis tai pys\u00e4ytetty, avaa "
            "Asenna moottoreita\u2026 ja valitse Chatterbox-moottorille Korjaa. "
            "Asennus valitsee n\u00e4yt\u00f6nohjaimelle sopivan torch-version. "
            "Jo tehdyt osat s\u00e4ilyv\u00e4t."
        ),
        "cancelling": "Peruuta\u2026",
        "done": "Valmis!",
        "skipped_chunks_summary": "{n} kohtaa ei saatu luettua, ja ne ovat kirjassa lyhyenä hiljaisuutena. Saman tiedoston muuntaminen uudelleen yrittää vain niitä:",
        "skipped_chunk_item": "  luku {chapter}, osa {chunk}/{total}: {text}",
        "error": "Virhe",
        "no_pdf": "Valitse ensin kirjatiedosto (PDF, EPUB, DOCX tai TXT).",
        "no_text": "Kirjoita tai liitä ensin teksti.",
        "select_pdf": "Valitse kirjatiedosto",
        "save_as": "Tallenna nimellä",
        "speed_slow": "Hidas",
        "speed_normal": "Normaali",
        "speed_fast": "Nopea",
        "speed_very_fast": "Erittäin nopea",
        "engine_manager_title": "Moottoreiden hallinta",
        "no_file_selected": "Ei tiedostoa valittu",
        "no_output_selected": "Ei valittu",
        "select_input_prompt": "Valitse syöte ja paina Muunna.",
        "update_available": "Versio {version} saatavilla.",
        "update_now": "Päivitä nyt",
        "update_view_on_github": "Avaa GitHubissa",
        "whats_new": "Mikä on uutta",
        "update_downloading": "Ladataan päivitystä...",
        "update_downloading_pct": "Ladataan päivitystä… {pct}%",
        "update_verifying": "Tarkistetaan päivitystä…",
        "update_installing": "Asennetaan päivitys...",
        "update_failed": "Päivitys epäonnistui.",
        "update_error_detail": "Päivitys epäonnistui: {error}",
        "update_busy_title": "Päivitys",
        "update_busy": "Päivitys sulkee sovelluksen. Odota, että käynnissä oleva muunnos tai moottorin asennus valmistuu, ja päivitä sitten.",
        "update_running_wait": "Sovellusta päivitetään, ja se käynnistyy pian uudelleen. Jatka päivityksen jälkeen.",
        "listen": "Esikuuntele",
        "play": "Esikuuntele",
        "stop": "Pys\u00e4yt\u00e4",
        "listening": "Toistetaan...",
        "listen_no_text": "Kirjoita ensin teksti Teksti-välilehdelle.",
        "pdf_no_text": "PDF ei sisällä tekstiä (tiedosto voi olla skannattu). Kokeile ensin OCR-muunnosta.",
        "voice_sample_title": "Ääninäyte",
        "chatterbox_no_sample": "Chatterbox ei tue ääninäytettä tästä käyttöliittymästä.",
        "select_engine_voice": "Valitse ensin moottori ja ääni.",
        "synthesizing_sample": "Syntetisoidaan ääninäytettä\u2026",
        "sample_failed": "Näyteen luonti epäonnistui: {error}",
        "sample_saved": "Ääninäyte tallennettu: {path}",
        "playback_failed": "\u2718 Toisto epäonnistui: {error}",
        "select_tts_engine": "Valitse TTS-moottori.",
        "engine_not_found": "Moottoria ei löytynyt.",
        "select_voice": "Valitse ääni.",
        "listen_convert_first": "Muunna teksti ensin \u2014 Esikuuntele toistaa sen jälkeen valmiin MP3-tiedoston.",
        "listen_error": "Listen error: {error}",
        "generic_error": "\u2718 Virhe: {error}",
        "disk_space_log": "\u2718 Levytilaa ei riitä: vapaa {free} MB, tarvitaan ~{need} MB",
        "disk_space_msg": "Levytila ei riitä.\n\nVapaa: {free} MB\nTarvitaan: ~{need} MB\n\nTilaa tarvitaan tallennuskansion levyllä ja Windowsin väliaikaiskansion levyllä. Vapauta tilaa tai valitse toinen tallennuspaikka.\n\nMuunnos voi pysähtyä kesken. Aloitetaanko silti?",
        "pdf_selected": "PDF valittu.",
        "chatterbox_venv_missing": "Chatterbox-moottoria ei ole asennettu. Asenna se ikkunan oikeasta yläkulmasta löytyvällä \"Asenna moottoreita…\" -painikkeella.",
        "ocr_reading": "Luetaan skannattuja sivuja. Tämä voi kestää useita minuutteja.",
        "ocr_failed": "Skannatusta PDF:stä ei saatu luettua tekstiä.",
        "epub_parse_failed": "EPUB-tiedoston lukeminen epäonnistui. Tiedosto voi olla vioittunut tai kopiosuojattu.",
        "download_starts_itself": "Lataus käynnistyy automaattisesti.",
        "output_dir_unusable": "Tallennuskansiota {folder} ei voi käyttää ({error}). Äänikirja tallennetaan sovelluksen omaan kansioon.",
        "output_dir_read_only": "Kansioon {folder} ei voi tallentaa. Valitse toinen kansio.",
        "select_ref_audio": "Valitse referenssiäänitiedosto",
        "audio_files_filter": "Äänitiedostot",
        "ref_audio_missing": "Referenssiäänen tiedostoa ei löydy: {path}. Valitse se uudelleen tai tyhjennä kenttä.",
        "ref_audio_used": "Puhujan ääni otetaan referenssiäänestä {name}, ei Ääni-valikosta.",
        "reading_book": "Luetaan kirjaa...",
        "disk_space_ok": "Levy: vapaa {free} MB, arvioitu tarve {need} MB",
        "playing_file": "Toistetaan: {path}",
        "preview_info": "Kuuntele: {engine}, {voice}, {n} merkkiä",
        "preview_synthesizing": "Syntetisoidaan...",
        "preview_ready": "\u2714 Synteesi valmis: {secs} s, {kb} KB",
        "cleanup_install_removed": "Poistettu vanha asennus: {path} ({note})",
        "cleanup_shortcut_removed": "Poistettu rikkinäinen pikakuvake: {name}",
        "output_dir_away": "Tallennuskansioon {folder} ei saada yhteyttä. Uudet tiedostot menevät sovelluksen omaan kansioon.",
        "cleanup_failed": "Siivous epäonnistui: {error}",
        "resume_replace_text": "Jatkaminen korvaa tekstikentän nykyisen tekstin keskeytyneen muunnoksen tekstillä. Jatketaanko?",
        "close_while_converting": "Muunnos on kesken. Jos suljet sovelluksen, muunnos keskeytyy. Suljetaanko?",
        "close_while_installing": "Moottorin asennus on kesken. Jos suljet sovelluksen, asennus keskeytyy. Suljetaanko?",
        "output_missing": "Muunnos valmistui, mutta äänikirjaa ei löytynyt. Tiedostot ovat kansiossa {folder}.",
        "docx_parse_failed": "Word-tiedoston (.docx) lukeminen epäonnistui. Tiedosto voi olla vioittunut tai salasanasuojattu.",
        "engine_repair_title": "Moottori vaatii korjauksen",
        "engine_repair_prompt": "Chatterbox-moottoria ei voitu ladata — sen ympäristön versiot ovat todennäköisesti yhteensopimattomat. Avataanko \"Asenna moottoreita…\" ja korjataan se nyt?",
        "engine_installing_wait": "Moottoria asennetaan parhaillaan. Odota, että asennus valmistuu, ennen kuin aloitat muunnoksen.",
        "subprocess_failed": "Subprocess ei käynnistynyt: {error}",
        "engine_not_found_id": "Moottoria '{engine_id}' ei löytynyt.",
        "reading_input": "Luetaan syötettä\u2026",
        "no_text_to_synth": "Ei tekstiä syntetisoitavaksi.",
        "engine_no_voice_for_lang": "Moottorilla ei ole ääntä valitulle kielelle.",
        "user_cancelled_synth": "Käyttäjä peruutti synteesin.",
        "chapters_only_edge": "Lukukohtainen tulostus on tällä hetkellä tuettu vain Edge-TTS-moottorilla.",
        "cancelled": "Peruutettu.",
        "total_chunks": "Yhteensä {n} palaa synteesissä.",
        "cache_resume": "Jatketaan välimuistista: {done}/{total} palaa valmiina.",
        "chapter_chunk_status": "Luku {ci}/{ct}, pala {chi}/{cht}",
        "elapsed_eta": "Kulunut {elapsed} min \u2014 jäljellä noin {eta} min",
        "synth_in_progress": "Synteesi käynnissä\u2026",
        "error_exit_code": "\u2718 {error} (exit code {rc})",
        "status_ready_strip": "\U0001F4D6 {name} \u00B7 {chars}k merkki\u00E4 \u00B7 ~{audio_human} audiota \u00B7 synteesi ~{wall_human} ({engine_display})",
        "status_synthesizing_strip": "\U0001F4D6 {name} \u00B7 {pct}% \u00B7 {eta_human} j\u00E4ljell\u00E4 \u00B7 valmis klo {hhmm}{rtf_suffix}",
        "status_done_strip": "\u2714 {name} \u00B7 valmis {wall_human} \u00B7 {size_mb:.0f} MB MP3",
        "voice_count_label": "{n} {lang_name}-\u00e4\u00e4nt\u00e4",
        "lang_name_fi": "suomenkielist\u00e4",
        "lang_name_en": "englanninkielist\u00e4",
        "chunk_chars_label": "Chatterbox-palan pituus (merkki\u00e4):",
        "import_pack_btn": "Tuo \u00e4\u00e4nipaketti\u2026",
        "import_pack_title": "Valitse \u00e4\u00e4nipakettitiedosto",
        "import_pack_success": "\u00c4\u00e4nipaketti tuotu: {name}",
        "import_pack_error": "\u00c4\u00e4nipaketin tuonti ep\u00e4onnistui: {error}",
        "import_pack_replace": "T\u00e4m\u00e4 \u00e4\u00e4nipaketti on jo asennettu. Korvataanko se?",
        "import_pack_busy": "Tämä äänipaketti on jo asennettu. Sen voi korvata, kun muunnos on valmis.",
        "import_pack_base_models": "Huom: t\u00e4m\u00e4 \u00e4\u00e4ni tarvitsee koneella: {models} (ladataan ensimm\u00e4isell\u00e4 k\u00e4yt\u00f6ll\u00e4)",
        "export_pack_btn": "Vie \u00e4\u00e4nipaketti\u2026",
        "export_pack_title": "Tallenna \u00e4\u00e4nipaketti",
        "export_pack_success": "\u00c4\u00e4nipaketti viety: {path}",
        "export_pack_error": "\u00c4\u00e4nipaketin vienti ep\u00e4onnistui: {error}",
        "export_pack_no_selection": "Valitse ensin tuotu \u00e4\u00e4nipaketti \u00c4\u00e4ni-valikosta.",
        "pack_archive_filter": "\u00c4\u00e4nipaketti (.zip)",
        "all_files_filter": "Kaikki tiedostot",
        "voice_pack_tag": "\u00e4\u00e4nipaketti",
        "voice_pack_unresolved": "Valitun \u00e4\u00e4nipaketin lataus ep\u00e4onnistui. Tuo \u00e4\u00e4nipaketti uudelleen ja valitse se \u00c4\u00e4ni-valikosta.",
        "report_bug_btn": "Ilmoita bugista\u2026",
    },
    "en": {
        "window_title": "AudiobookMaker",
        "header_tagline": "Your books, spoken.",
        "section_voice": "Voice",
        "tab_pdf": "Book",
        "tab_text": "Text",
        "text_placeholder": "Type or paste text here...",
        "settings_frame": "Settings",
        "engine_label": "Engine:",
        "install_engines": "Install engines\u2026",
        "status_ready": "Ready",
        "language_label": "Language:",
        "speed_label": "Speed:",
        "voice_label": "Voice:",
        "test_voice": "Test voice",
        "ref_audio_label": "Ref. audio:",
        "browse": "Browse\u2026",
        "clear": "Clear",
        "voice_desc_label": "Voice style:",
        "output_mode_label": "Output:",
        "per_chapter_unsupported": "This engine makes one MP3. One MP3 per chapter works only with Edge-TTS.",
        "output_single": "Single MP3",
        "output_chapters": "One MP3 per chapter",
        "save_label": "Save to:",
        "status_label": "Status:",
        "status_ready_msg": "Select a PDF or enter text to begin.",
        "convert": "Convert",
        "make_sample": "Make sample",
        "making_sample": "Generating sample\u2026",
        "sample_run_saved": "Sample saved: {path}",
        "cancel": "Cancel",
        "open_folder": "Open folder",
        "show_log": "Show log",
        "hide_log": "Hide log",
        "save_error_log": "Save error log…",
        "save_error_log_done": "Error log saved: {path} — send this file to the developer.",
        "save_error_log_empty": "No log yet — run something first.",
        "log_file_filter": "Log file",
        "ui_language": "Interface:",
        "converting": "Converting...",
        "runner_died": "The conversion stopped unexpectedly (code {rc}). The parts already made have been saved.",
        "continue_btn": "Continue previous",
        "resuming_count": "Continuing: {done}/{total} parts already done",
        "resume_available": "Unfinished conversion: {name}, {done}/{total} parts done. Continue reuses the parts already made.",
        "resume_available_nocount": "Unfinished conversion: {name}. Continue reuses the parts already made.",
        "resume_auto_retrying": "The conversion stopped. Retrying automatically (attempt {n}). The parts already made are kept.",
        "resume_auto_failed": "The conversion stopped again after one automatic retry. The parts already made have been saved.",
        "resume_started": "Trying to continue the unfinished conversion.",
        "resume_nothing_reused": "No finished parts of the earlier run could be reused, so the conversion starts from the beginning.",
        "resume_voice_changed": "The voice differs from the unfinished conversion. Continuing would change narrator partway through the book. Pick the original voice or start over.",
        "resume_reference_missing": "The reference audio of the unfinished conversion is missing: {path}. Put the file back to continue in the same voice, or start over.",
        "resume_reference_changed": "The reference audio file has changed since the unfinished conversion: {path}. Continuing would change the voice partway through the book. Put the original file back or start over.",
        "resume_pack_changed": "The voice pack {name} was replaced after the unfinished conversion, so the rest would sound different. Convert the book from the start.",
        "resume_source_missing": "The original file is no longer there: {path}",
        "resume_language_changed": "The language differs from the unfinished conversion ({saved}). Continuing would mix two voices. Switch back to {saved} or start over.",
        "resume_must_restart": "The unfinished conversion used a part length of {saved} characters. That length can no longer be used, because speech went missing from parts that long. The conversion has to be started over.",
        "resume_in_other_window": "Another AudiobookMaker window is working on this conversion right now.",
        "resume_folder_missing": "The folder of the unfinished conversion is not there: {folder}. Choose the folder that has the finished parts now as the save folder and press Continue again.",
        "resume_retry_refused": "There was no automatic retry. {reason}",
        "resume_pack_missing": "The voice pack of the unfinished conversion is not there: {path}",
        "final_copy_failed": "The audiobook is finished, but it could not be saved as {target} ({error}). The finished file is here: {path}",
        "loading_engine": "Loading engine\u2026 (first run downloads models, can take a few minutes)",
        "gpu_fallback_title": "Graphics card does not work with this install",
        "gpu_fallback_msg": (
            "The graphics card {gpu} (compute capability {cap}) cannot run "
            "the installed torch {torch}.\n\n"
            "This conversion continues on the CPU. It works, but much more "
            "slowly.\n\n"
            "Fix: when the conversion has finished or been stopped, open "
            "Install engines\u2026 and Repair the Chatterbox engine. The "
            "installer picks the torch build that matches this card. The "
            "parts already made are kept."
        ),
        "cancelling": "Cancelling\u2026",
        "done": "Done!",
        "skipped_chunks_summary": "{n} passage(s) could not be read and are a short silence in the book. Converting the same file again retries only those:",
        "skipped_chunk_item": "  chapter {chapter}, part {chunk}/{total}: {text}",
        "error": "Error",
        "no_pdf": "Please select a book file first (PDF, EPUB, DOCX, or TXT).",
        "no_text": "Please enter or paste text first.",
        "select_pdf": "Select book file",
        "save_as": "Save as",
        "speed_slow": "Slow",
        "speed_normal": "Normal",
        "speed_fast": "Fast",
        "speed_very_fast": "Very fast",
        "engine_manager_title": "Engine Manager",
        "no_file_selected": "No file selected",
        "no_output_selected": "Not selected",
        "select_input_prompt": "Select input and press Convert.",
        "update_available": "Version {version} available.",
        "update_now": "Update now",
        "update_view_on_github": "View on GitHub",
        "whats_new": "What's new",
        "update_downloading": "Downloading update...",
        "update_downloading_pct": "Downloading update… {pct}%",
        "update_verifying": "Verifying update…",
        "update_installing": "Installing update...",
        "update_failed": "Update failed.",
        "update_error_detail": "Update failed: {error}",
        "update_busy_title": "Update",
        "update_busy": "Updating closes the app. Wait for the running conversion or engine install to finish, and then update.",
        "update_running_wait": "The app is updating and will restart soon. Carry on after the update.",
        "listen": "Preview",
        "play": "Preview",
        "stop": "Stop",
        "listening": "Playing...",
        "listen_no_text": "Enter text in the Text tab first.",
        "pdf_no_text": "PDF contains no extractable text (it may be scanned). Try OCR first.",
        "voice_sample_title": "Voice sample",
        "chatterbox_no_sample": "Chatterbox does not support voice sampling from this interface.",
        "select_engine_voice": "Please select an engine and voice first.",
        "synthesizing_sample": "Synthesizing voice sample\u2026",
        "sample_failed": "Sample generation failed: {error}",
        "sample_saved": "Voice sample saved: {path}",
        "playback_failed": "\u2718 Playback failed: {error}",
        "select_tts_engine": "Please select a TTS engine.",
        "engine_not_found": "Engine not found.",
        "select_voice": "Please select a voice.",
        "listen_convert_first": "Convert the text first \u2014 Preview plays the resulting MP3 file afterwards.",
        "listen_error": "Listen error: {error}",
        "generic_error": "\u2718 Error: {error}",
        "disk_space_log": "\u2718 Not enough disk space: free {free} MB, need ~{need} MB",
        "disk_space_msg": "Not enough disk space.\n\nFree: {free} MB\nNeeded: ~{need} MB\n\nSpace is needed on the drive of the save folder and on the drive of the Windows temporary folder. Free some space or pick a different save location.\n\nThe conversion may stop partway. Start it anyway?",
        "pdf_selected": "PDF selected.",
        "chatterbox_venv_missing": "Chatterbox engine is not installed. Install it via the \"Install engines…\" button in the top-right corner of the main window.",
        "ocr_reading": "Reading scanned pages. This can take several minutes.",
        "ocr_failed": "Could not read any text from the scanned PDF.",
        "epub_parse_failed": "Could not read the EPUB file. It may be damaged or copy-protected.",
        "download_starts_itself": "The download starts by itself.",
        "output_dir_unusable": "The Save to folder {folder} cannot be used ({error}). The audiobook goes to the app's own folder.",
        "output_dir_read_only": "Files cannot be saved in {folder}. Choose another folder.",
        "select_ref_audio": "Choose a reference audio file",
        "audio_files_filter": "Audio files",
        "ref_audio_missing": "The reference audio file is missing: {path}. Choose it again or clear the field.",
        "ref_audio_used": "The voice comes from the reference audio {name}, not from the Voice menu.",
        "reading_book": "Reading the book...",
        "disk_space_ok": "Disk: {free} MB free, about {need} MB needed",
        "playing_file": "Playing: {path}",
        "preview_info": "Preview: {engine}, {voice}, {n} characters",
        "preview_synthesizing": "Synthesizing...",
        "preview_ready": "\u2714 Preview ready: {secs} s, {kb} KB",
        "cleanup_install_removed": "Removed an old installation: {path} ({note})",
        "cleanup_shortcut_removed": "Removed a broken shortcut: {name}",
        "output_dir_away": "The folder {folder} cannot be reached. New files go to the app's own folder.",
        "cleanup_failed": "Clean-up failed: {error}",
        "resume_replace_text": "Continuing replaces the text in the text box with the text of the unfinished conversion. Continue?",
        "close_while_converting": "A conversion is running. Closing the app stops it. Close anyway?",
        "close_while_installing": "An engine is being installed. Closing the app stops the install. Close anyway?",
        "output_missing": "The conversion finished, but the audiobook was not found. Its files are in {folder}.",
        "docx_parse_failed": "Could not read the Word (.docx) file. It may be corrupted or password-protected.",
        "engine_repair_title": "Engine needs repair",
        "engine_repair_prompt": "The Chatterbox engine could not load — its environment likely has incompatible package versions. Open \"Install engines…\" and repair it now?",
        "engine_installing_wait": "An engine is installing right now. Wait for the install to finish before starting a conversion.",
        "subprocess_failed": "Subprocess failed to start: {error}",
        "engine_not_found_id": "Engine '{engine_id}' not found.",
        "reading_input": "Reading input\u2026",
        "no_text_to_synth": "No text to synthesize.",
        "engine_no_voice_for_lang": "Engine has no voice for the selected language.",
        "user_cancelled_synth": "User cancelled synthesis.",
        "chapters_only_edge": "Per-chapter output is currently only supported with the Edge-TTS engine.",
        "cancelled": "Cancelled.",
        "total_chunks": "Total {n} chunks to synthesize.",
        "cache_resume": "Resuming from cache: {done}/{total} chunks ready.",
        "chapter_chunk_status": "Chapter {ci}/{ct}, chunk {chi}/{cht}",
        "elapsed_eta": "Elapsed {elapsed} min \u2014 about {eta} min remaining",
        "synth_in_progress": "Synthesis in progress\u2026",
        "error_exit_code": "\u2718 {error} (exit code {rc})",
        "status_ready_strip": "\U0001F4D6 {name} \u00B7 {chars}k chars \u00B7 ~{audio_human} audio \u00B7 synthesis ~{wall_human} ({engine_display})",
        "status_synthesizing_strip": "\U0001F4D6 {name} \u00B7 {pct}% \u00B7 {eta_human} remaining \u00B7 done at {hhmm}{rtf_suffix}",
        "status_done_strip": "\u2714 {name} \u00B7 done in {wall_human} \u00B7 {size_mb:.0f} MB MP3",
        "voice_count_label": "{n} {lang_name} voices",
        "lang_name_fi": "Finnish",
        "lang_name_en": "English",
        "chunk_chars_label": "Chatterbox chunk size (chars):",
        "import_pack_btn": "Import voice pack\u2026",
        "import_pack_title": "Select voice pack file",
        "import_pack_success": "Voice pack imported: {name}",
        "import_pack_error": "Voice pack import failed: {error}",
        "import_pack_replace": "This voice pack is already installed. Replace it?",
        "import_pack_busy": "This voice pack is already installed. It can be replaced when the conversion has finished.",
        "import_pack_base_models": "Note: this voice needs {models} on this computer (downloads on first use)",
        "export_pack_btn": "Export voice pack\u2026",
        "export_pack_title": "Save voice pack",
        "export_pack_success": "Voice pack exported: {path}",
        "export_pack_error": "Voice pack export failed: {error}",
        "export_pack_no_selection": "Select an imported voice pack from the Voice menu first.",
        "pack_archive_filter": "Voice pack (.zip)",
        "all_files_filter": "All files",
        "voice_pack_tag": "voice pack",
        "voice_pack_unresolved": "Couldn't load the selected voice pack. Re-import it and pick it again from the Voice menu.",
        "report_bug_btn": "Report a bug\u2026",
    },
}


from src.gui_engine_dialog import EngineManagerView  # noqa: E402


# ---------------------------------------------------------------------------
# Main application window
# ---------------------------------------------------------------------------


def _fit_window(
    area_w: int, area_h: int, scale: float,
) -> tuple[int, int, int, int]:
    """Width and height of the window before scaling, and its place in a
    screen area of *area_w* x *area_h* pixels."""
    title_bar = 40
    width = min(WINDOW_MIN_W, int(area_w / scale))
    height = min(WINDOW_MIN_H, int(area_h / scale) - title_bar)
    x = max(0, int(area_w - width * scale) // 2)
    y = max(0, int(area_h - (height + title_bar) * scale) // 2)
    return width, height, x, y


def _one_line(message: str) -> str:
    """*message* for the status line, which has room for one short line. The
    log and the dialog have the whole."""
    first = message.strip().split("\n")[0]
    return first if len(first) <= 90 else f"{first[:89].rstrip()}…"


def _has_parts_of(folder: str, book: Optional[str], text: str = "") -> bool:
    """Does *folder* hold a work folder with finished parts of *book*, or of the
    typed *text* when that is None?"""
    def key(name: str) -> str:
        return "".join(c for c in name.lower() if c.isalnum())[:24]

    if not book:
        digest = hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:16]
        return bool(folder) and os.path.isdir(
            os.path.join(folder, f"abm_text_{digest}", ".chunks"))
    wanted = key(Path(book).stem)
    try:
        return any(key(p.name).startswith(wanted) and (p / ".chunks").is_dir()
                   for p in Path(folder).iterdir()) if folder else False
    except OSError:
        return False


class UnifiedApp(SynthMixin, UpdateMixin, ctk.CTk):
    """Single-window AudiobookMaker GUI."""

    POLL_INTERVAL_MS = 100

    def after(self, ms, func=None, *args):  # type: ignore[override]
        """Override CTk.after so destroy() can cancel exactly our own callbacks.

        Wraps the user's callback to discard the after-ID from the tracking
        set when it fires naturally, preventing unbounded growth across a
        long-running app session.
        """
        if func is None:
            # ``after(ms)`` with no callback is a Tk poll; nothing to wrap.
            return super().after(ms)

        scheduled = self.__dict__.setdefault("_scheduled_afters", set())
        after_id_box: list[str | None] = [None]

        def _wrapped():
            if after_id_box[0] is not None:
                scheduled.discard(after_id_box[0])
            return func(*args)

        after_id = super().after(ms, _wrapped)
        if after_id:
            after_id_box[0] = str(after_id)
            scheduled.add(after_id_box[0])
        return after_id

    def after_idle(self, func, *args):  # type: ignore[override]
        """Override CTk.after_idle so destroy() can cancel exactly our own callbacks.

        Wraps the callback to discard the after-ID from the tracking set
        when it fires naturally.
        """
        scheduled = self.__dict__.setdefault("_scheduled_afters", set())
        after_id_box: list[str | None] = [None]

        def _wrapped():
            if after_id_box[0] is not None:
                scheduled.discard(after_id_box[0])
            return func(*args)

        after_id = super().after_idle(_wrapped)
        if after_id:
            after_id_box[0] = str(after_id)
            scheduled.add(after_id_box[0])
        return after_id

    def after_cancel(self, id_):  # type: ignore[override]
        """Override CTk.after_cancel to keep ``_scheduled_afters`` consistent
        when callbacks are cancelled outside of ``destroy()``."""
        super().after_cancel(id_)
        scheduled = self.__dict__.get("_scheduled_afters")
        if scheduled is not None and id_ is not None:
            scheduled.discard(str(id_))

    def __init__(self) -> None:
        super().__init__()
        # Tracking set is populated by overridden after() / after_idle().
        # An explicit setdefault() in those overrides covers the bootstrap
        # case where CTk's own __init__ calls self.after() before this body
        # runs, so this assignment is the conventional convergence point
        # rather than a hard requirement.
        # Note: this wipes any IDs CTk scheduled during super().__init__() that
        # are still pending.  Those are CTk-internal callbacks (e.g.
        # _windows_set_titlebar_icon) that we must NOT cancel in destroy() —
        # doing so would TclError on CTk's deletecommand path.  The wipe is
        # therefore correct: after this point _scheduled_afters tracks only
        # our own callbacks.
        self._scheduled_afters: set[str] = set()
        # Set in destroy(); read by report_callback_exception to suppress the
        # error dialog for the transient TclErrors a closing window produces.
        self._closing = False

        # Diagnostic logging. Idempotent with src/main.py's install(), so the
        # GUI still captures failures when launched via gui_unified.run()
        # directly (dev / tests / --self-test) rather than through main().
        error_log.install()
        logger.info("AudiobookMaker %s — GUI window starting", APP_VERSION)

        self.title(WINDOW_TITLE)
        self._center_window()

        # Set goat icon on the window title bar.
        self._set_window_icon()

        # ---- internal state ----
        self._pdf_path: Optional[str] = None
        self._output_path: Optional[str] = None
        self._synth_running = False
        self._cancel_requested = False
        self._cancel_flag = threading.Event()
        self._output_lock = None  # holds the name of the file being made
        self._testing_voice = False
        self._listening = False
        self._listen_proc: Optional[subprocess.Popen] = None
        self._listen_temp_path: Optional[str] = None
        self._chatterbox_runner: Optional[ChatterboxRunner] = None
        self._chatterbox_last_mp3: str = ""
        # Sample-mode flags. Set by _on_sample_click, cleared by
        # _on_convert_click and the "done" branch of _pump_events so the
        # success path can show "Sample saved" instead of the generic "Done".
        self._is_sample_run: bool = False
        self._sample_output_path: Optional[str] = None
        # The most recently produced MP3 from this session — sample or full
        # run, whichever finished last. Esikuuntele/Preview prefers this
        # over self._output_path so the user can always re-listen to the
        # newest result without having to remember which button produced it.
        self._last_playable_path: Optional[str] = None
        self._event_queue: "queue.Queue[ProgressEvent]" = queue.Queue()
        # ProgressEvents of chunks the current Chatterbox run gave up on.
        self._skipped_chunks: list = []
        self._log_visible = True
        # True from Continue until the runner says how much it could reuse.
        self._resuming = False
        self._pending_auto_retries = 0
        self._job_state: Any = None
        self._pending_update: Optional[UpdateInfo] = None
        self._banner_shows: Optional[tuple[str, str]] = None  # version, notes
        # The release being downloaded or installed, and its own event queue
        # (see UpdateMixin for why it does not share _event_queue).
        self._updating: Optional[UpdateInfo] = None
        self._update_events: "queue.Queue[ProgressEvent]" = queue.Queue()
        # True if the user explicitly chose the output path via Vaihda…
        # Auto-paths get bumped to the next free number before each run
        # so repeated Muunna presses never overwrite the previous MP3.
        self._output_user_chosen: bool = False
        # The folder chosen with Save to, or None for the app's own.
        self._user_out_dir: Optional[Path] = None
        # What the current run makes and from what. _output_path and
        # _pdf_path are the NEXT run's: the user may pick another book while
        # this one is being made.
        self._run_target: Optional[str] = None
        self._run_name: str = ""
        # The "[error]" line of the current run, kept until its process ends.
        self._run_error: str = ""
        # The job record of a run whose engine is not up yet.
        self._starting_job: Any = None
        # Where the job being continued keeps its finished chunks.
        self._resume_out_dir: Optional[str] = None
        # How much of its speech that job has already (0..1).
        self._resume_share: float = 0.0
        # Why the finished audiobook is not under its name, "" when it is.
        self._copy_problem: str = ""

        # Load persisted preferences.
        self._user_cfg = app_config.load()
        self._ui_lang: str = self._user_cfg.ui_language or _detect_system_language()

        # Maps populated during engine list init.
        self._engine_display_to_id: dict[str, str] = {}
        self._voice_display_to_id: dict[str, str] = {}
        # Character count of the picked book, and which book it belongs to.
        self._pending_ready_chars: Optional[int] = None
        self._pending_ready_path: Optional[str] = None
        self._pending_ready_longest: Optional[int] = None  # longest chapter
        # When and at which part the run's clock started, and its last news.
        self._eta_start: Optional[tuple[datetime, int]] = None
        self._eta_last: Optional[tuple[datetime, int]] = None
        # The MP3 name asked for, and the numbered one a run got instead.
        self._numbered_name: Optional[tuple[str, str]] = None
        # The voice pack of a continued job that also has a recording.
        self._resume_pack: Optional[str] = None
        # What the settings were when they were last read or saved.
        self._saved_choices: dict[str, Any] = {}

        # Build all widgets.
        self._build_ui()

        # Restore settings from config.
        self._apply_loaded_config()

        self.protocol("WM_DELETE_WINDOW", self._on_close_request)

        # Wire engine-bar combobox callbacks now that all programmatic
        # .set() calls are done — from here on, only user clicks trigger
        # the Kieli/Moottori cascade.
        self._wire_engine_bar_callbacks()

        # Apply UI language (updates all widget texts).
        self._apply_ui_language()
        self._saved_choices = self._choices()

        # Check for updates in background (only in frozen/installed mode).
        self._update_queue: "queue.Queue[UpdateInfo]" = queue.Queue()
        if getattr(sys, "frozen", False):
            # If we just relaunched after a successful auto-update, pop
            # ourselves to the foreground so the user sees the new version
            # immediately. Must run BEFORE _check_pending_update_marker
            # because that call clears the marker on success.
            if is_post_update_launch(APP_VERSION):
                self.after(400, self._pop_to_foreground)

            # Self-heal: if the last in-app update didn't take effect,
            # offer a visible-installer fallback.
            self.after(800, self._check_last_install)

            threading.Thread(
                target=self._check_update_worker, daemon=True, name="update-check",
            ).start()
            self.after(500, self._poll_update_check)

            # Check for old installs / orphan shortcuts shortly after launch.
            # Only in frozen mode — dev mode shouldn't trigger cleanup.
            self.after(1500, self._check_for_old_installs)

    # ------------------------------------------------------------------
    # Window helpers
    # ------------------------------------------------------------------

    def _center_window(self) -> None:
        """Open in the middle of the screen, no larger than what fits on it."""
        self.update_idletasks()
        left, top, right, bottom = self._work_area()
        # customtkinter multiplies the size by the Windows display scaling,
        # but not the position.
        scale = self._get_window_scaling()
        width, height, x, y = _fit_window(
            right - left, bottom - top, scale)
        self._window_height = height
        self.minsize(width, height)
        self.geometry(f"{width}x{height}+{left + x}+{top + y}")

    def _work_area(self) -> tuple[int, int, int, int]:
        """The main screen without the taskbar: left, top, right, bottom."""
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            rect = wintypes.RECT()
            spi_getworkarea = 0x0030
            if ctypes.windll.user32.SystemParametersInfoW(
                    spi_getworkarea, 0, ctypes.byref(rect), 0):
                return rect.left, rect.top, rect.right, rect.bottom
        return 0, 0, self.winfo_screenwidth(), self.winfo_screenheight()

    def _set_window_icon(self) -> None:
        """Set the goat icon on the window title bar and taskbar."""
        # Set AppUserModelID so Windows shows our icon in the taskbar
        # instead of the default Python icon.
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "AudiobookMaker.AudiobookMaker"
            )
        except Exception as exc:
            logger.debug("SetCurrentProcessExplicitAppUserModelID failed", exc_info=exc)

        try:
            icon_path = _APP_ROOT / "assets" / "icon.ico"
            if icon_path.exists():
                self.iconbitmap(str(icon_path))
                return
            # Fallback: try PNG via PhotoImage (works on some platforms).
            png_path = _APP_ROOT / "assets" / "icon.png"
            if png_path.exists():
                icon_img = tk.PhotoImage(file=str(png_path))
                self.iconphoto(True, icon_img)
        except Exception:
            pass  # Non-critical — default icon is fine as fallback.

    # ------------------------------------------------------------------
    # UI language helpers
    # ------------------------------------------------------------------

    def _s(self, key: str) -> str:
        """Return the UI string for *key* in the current UI language."""
        return _STRINGS.get(self._ui_lang, _STRINGS["fi"]).get(key, key)

    def _rename_input_tabs(self) -> None:
        """Give the two input tabs their names in the current language."""
        mode = self._input_mode
        names = {}
        for old, tab_mode in list(self._tab_name_map.items()):
            new = self._s(f"tab_{tab_mode}")
            if new != old:  # rename() refuses a name that is in use
                self._input_nb.rename(old, new)
            names[new] = tab_mode
        self._tab_name_map = names
        self._show_tab(mode)  # rename() forgets which tab is open

    def _show_tab(self, mode: str) -> None:
        """Open the Book ("pdf") or Text ("text") tab."""
        for name, tab_mode in self._tab_name_map.items():
            if tab_mode == mode:
                self._input_nb.set(name)
                self._input_mode_raw = mode

    def _on_ui_language_changed(self, selection: str = "") -> None:
        """Handle the UI language combobox change."""
        sel = self._ui_lang_cb.get()
        self._ui_lang = "en" if sel == "English" else "fi"
        self._apply_ui_language()
        # Persist immediately.
        self._save_current_config()

    def _apply_ui_language(self) -> None:
        """Update ALL widget texts to match ``self._ui_lang``."""
        s = lambda key: self._s(key)  # noqa: E731 — local shorthand

        # Window title — suffix with the running version so the user can
        # tell at a glance which build they're on (and post-update verify).
        self.title(f"{s('window_title')} v{APP_VERSION}")

        self._rename_input_tabs()

        # PDF browse button.
        self._pdf_browse_btn.configure(text=s("browse"))

        # Text placeholder (only update if placeholder is currently shown).
        self._text_placeholder = s("text_placeholder")
        if self._text_has_placeholder:
            self._text_widget.delete("1.0", tk.END)
            self._text_widget.insert("1.0", self._text_placeholder)

        # PDF var — if no file selected, update the placeholder text.
        if not self._pdf_path:
            self._pdf_entry.configure(state="normal")
            self._pdf_entry.delete(0, tk.END)
            self._pdf_entry.insert(0, s("no_file_selected"))
            self._pdf_entry.configure(state="disabled")

        # Settings header button (collapsible label).
        if hasattr(self, "_settings_header_btn"):
            arrow = "\u25BE" if self._settings_open else "\u25B8"
            self._settings_header_btn.configure(
                text=f"{arrow} {s('settings_frame')}"
            )

        # Engine label + engine manager button (header bar).
        self._engine_label.configure(text=s("engine_label"))
        self._install_engines_btn.configure(text=s("install_engines"))

        # Hero tagline — rebuild with the fresh localized subtitle so
        # the header flips languages when the user toggles Suomi/English.
        if hasattr(self, "_hero_tagline"):
            self._hero_tagline.configure(text=self._hero_tagline_text())

        # Voice-section mini-title on the engine bar card.
        if hasattr(self, "_engine_section_lbl"):
            self._engine_section_lbl.configure(text=s("section_voice"))

        # Chatterbox chunk size label — relabel on language toggle.
        if hasattr(self, "_chunk_chars_label"):
            self._chunk_chars_label.configure(text=s("chunk_chars_label"))

        # TTS language + speed labels.
        self._tts_lang_label.configure(text=s("language_label"))
        self._speed_label.configure(text=s("speed_label"))

        # Speed combobox: translate values while preserving the selected rate.
        old_speed_opts = SPEED_OPTIONS["fi" if self._ui_lang == "en" else "en"]
        new_speed_opts = SPEED_OPTIONS[self._ui_lang]
        current_rate = old_speed_opts.get(self._speed_cb.get())
        if current_rate is None:
            # Might already be in current language — look up directly.
            current_rate = new_speed_opts.get(self._speed_cb.get(), "+0%")
        self._speed_cb.configure(values=list(new_speed_opts.keys()))
        # Find the label for the current rate in the new language.
        new_label = next(
            (lbl for lbl, val in new_speed_opts.items() if val == current_rate),
            list(new_speed_opts.keys())[1],  # fallback to Normal
        )
        self._set_speed_label(new_label)

        # Voice label + test button. The list itself carries translated text
        # ("voice pack"); the selected voice stays selected.
        self._refresh_voice_list()
        self._voice_label.configure(text=s("voice_label"))
        self._test_btn.configure(text=s("test_voice"))

        # Reference audio widgets.
        self._ref_label.configure(text=s("ref_audio_label"))
        self._ref_browse_btn.configure(text=s("browse").rstrip("\u2026"))
        self._ref_clear_btn.configure(text=s("clear"))

        # Voice pack import/export buttons (visible in Settings regardless of engine).
        self._import_pack_btn.configure(text=s("import_pack_btn"))
        self._export_pack_btn.configure(text=s("export_pack_btn"))

        # Report-a-bug button (always visible in Settings).
        if hasattr(self, "_report_bug_btn"):
            self._report_bug_btn.configure(text=s("report_bug_btn"))

        # Voice description label.
        self._desc_label.configure(text=s("voice_desc_label"))

        # Output mode: translate values while preserving the selected mode.
        old_out_opts = OUTPUT_MODES["fi" if self._ui_lang == "en" else "en"]
        new_out_opts = OUTPUT_MODES[self._ui_lang]
        current_mode = old_out_opts.get(self._output_mode_cb.get())
        if current_mode is None:
            current_mode = new_out_opts.get(self._output_mode_cb.get(), "single")
        self._output_mode_cb.configure(values=list(new_out_opts.keys()))
        new_mode_label = next(
            (lbl for lbl, val in new_out_opts.items() if val == current_mode),
            list(new_out_opts.keys())[0],
        )
        self._output_mode_cb.set(new_mode_label)
        self._output_mode_label.configure(text=s("output_mode_label"))

        # Save label + browse button.
        self._save_label.configure(text=s("save_label"))
        self._out_browse_btn.configure(text=s("browse"))

        # Output var — if no output selected, update placeholder.
        if not self._output_path:
            self._out_entry.configure(state="normal")
            self._out_entry.delete(0, tk.END)
            self._out_entry.insert(0, s("no_output_selected"))
            self._out_entry.configure(state="disabled")

        # Status line (only if not mid-conversion).
        if not self._synth_running:
            self._status_label_val.configure(text=s("select_input_prompt"))

        # Listen / convert / cancel / open folder buttons.
        if not self._listening:
            self._refresh_listen_btn_label()
        self._convert_btn.configure(text=s("convert"))
        self._sample_btn.configure(text=s("make_sample"))
        if not self._cancel_requested:
            self._cancel_btn.configure(text=s("cancel"))
        self._open_folder_btn.configure(text=s("open_folder"))

        # Log toggle button.
        if self._log_visible:
            self._log_toggle_btn.configure(text=s("hide_log"))
        else:
            self._log_toggle_btn.configure(text=s("show_log"))

        # Save-error-log button (same toggle row).
        if hasattr(self, "_save_log_btn"):
            self._save_log_btn.configure(text=s("save_error_log"))

        # Update banner. The buttons may be shown later, by the next check. A
        # running download writes its progress on the first one.
        if self._updating is None:
            self._update_btn.configure(text=s("update_now"))
        self._update_browser_btn.configure(text=s("update_view_on_github"))
        if self._pending_update and self._pending_update.available:
            self._update_label.configure(
                text=s("update_available").format(
                    version=self._pending_update.latest_version
                )
            )
            if getattr(self, "_update_whatsnew_toggle", None) is not None:
                self._update_whatsnew_toggle.configure(text=self._whatsnew_toggle_text())

        # UI lang combobox — keep it in sync.
        self._ui_lang_cb.set("Suomi" if self._ui_lang == "fi" else "English")

        # Engine manager view is built once and lives in a stacked grid,
        # so its strings don't auto-refresh. Push the new language through.
        if hasattr(self, "_settings_view"):
            self._settings_view.set_language(self._ui_lang)

        # Re-render the sticky status strip in the new language (if visible).
        state = getattr(self, "_status_strip_state", "idle")
        if state != "idle" and hasattr(self, "_status_strip_frame"):
            self._set_status_strip(state, **getattr(self, "_status_strip_fields", {}))

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        # Root container holding two stacked views we can swap with tkraise().
        # Keeps the whole app in a single window — no Toplevel popups for
        # settings / engine manager.
        self._view_container = ctk.CTkFrame(self)
        self._view_container.grid(row=0, column=0, sticky="nsew", padx=12, pady=12)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self._view_container.columnconfigure(0, weight=1)
        self._view_container.rowconfigure(0, weight=1)

        # Main view — the normal "create audiobook" screen.
        main = ctk.CTkFrame(self._view_container, fg_color="transparent")
        main.grid(row=0, column=0, sticky="nsew")
        self._main_view = main
        main.columnconfigure(0, weight=1)
        # Let log panel row stretch.
        main.rowconfigure(9, weight=1)

        # Track current input mode for tab renaming during language changes.
        self._input_mode_raw = "pdf"
        self._tab_name_map: dict[str, str] = {}

        # Main view layout (top → bottom):
        #   0  Update banner (hidden by default)
        #   1  Header bar (UI language + Moottorit… back-nav)
        #   2  Input tabs (PDF / Text)
        #   3  Engine + voice bar (ALWAYS visible — primary model picker)
        #   4  Action row (big Muunna + small secondaries + progress)
        #   5  Status strip (sticky one-liner; hidden until a file is picked)
        #   6  Asetukset header (collapse / expand)
        #   7  Asetukset body (language, speed, ref audio, voice style, output path)
        #   8  Log toggle
        #   9  Log panel (visible by default)
        self._build_update_banner(main, row=0)
        build_header_bar(self, main, row=1)
        self._build_input_tabs(main, row=2)
        build_engine_bar(self, main, row=3)
        build_action_row(self, main, row=4)
        self._build_status_strip(main, row=5)
        build_settings_frame(self, main, row=6)  # header at row=6, body at row=7
        self._build_log_panel(main, row=8, stretch_row=9)

        # Settings view — in-place alternative to the old Toplevel popup.
        # Stacked in the same grid cell; switched via tkraise().
        self._settings_view = EngineManagerView(
            self._view_container, ui_lang=self._ui_lang,
            on_back=self._show_main_view, host=self,
        )
        self._settings_view.grid(row=0, column=0, sticky="nsew")
        main.tkraise()

    # ---- View switching (single-window flow, no popups) --------------

    def _show_settings_view(self) -> None:
        """Swap to the engine manager view."""
        self._settings_view.refresh()
        self._settings_view.tkraise()

    def _show_main_view(self) -> None:
        """Return to the main audiobook creation view."""
        # Engine status may have changed (install/uninstall); refresh the dot.
        self._populate_engine_list()
        self._refresh_voice_list()
        self._main_view.tkraise()

    def _hero_tagline_text(self) -> str:
        """Build the hero tagline string: localized subtitle + app version.

        Kept as a helper so the language-toggle handler can refresh the
        label without duplicating the format.
        """
        return f"{self._s('header_tagline')} \u00b7 v{APP_VERSION}"

    # ---- Primary action row (big Muunna + secondaries + progress) ----

    # ---- Sticky status strip (between progress and log) ---------------

    def _build_status_strip(self, parent: ctk.CTkFrame, row: int) -> None:
        """Build the sticky one-line status strip.

        Hidden by default (via ``grid_remove``). The three visible states
        (ready / synthesizing / done) set both text and background color
        via :meth:`_set_status_strip`.
        """
        self._status_strip_frame = ctk.CTkFrame(
            parent, fg_color=gui_style.INFO, corner_radius=gui_style.RADIUS_MD,
        )
        self._status_strip_frame.grid(
            row=row, column=0, sticky="ew", pady=(0, gui_style.PAD_SM)
        )
        self._status_strip_frame.columnconfigure(0, weight=1)
        self._status_strip_label = ctk.CTkLabel(
            self._status_strip_frame, text="", text_color="white", anchor="w",
            font=gui_style.font_body(),
        )
        self._status_strip_label.grid(
            row=0, column=0, sticky="ew",
            padx=gui_style.PAD_MD, pady=gui_style.PAD_XS + 2,
        )
        self._status_strip_frame.grid_remove()

        # Cached fields from the latest _set_status_strip call — used to
        # re-render the strip in the new language when the user toggles UI
        # language mid-session.
        self._status_strip_state: str = "idle"
        self._status_strip_fields: dict[str, Any] = {}

    # Status-strip background colors. Source of truth is
    # ``gui_style.STATUS_STRIP`` so the palette stays in one place; the
    # class attribute is retained so external hooks / tests that inspect
    # ``UnifiedApp._STATUS_STRIP_COLORS`` keep working.
    _STATUS_STRIP_COLORS = gui_style.STATUS_STRIP
    _STATUS_STRIP_KEYS = {
        "ready": "status_ready_strip",
        "synthesizing": "status_synthesizing_strip",
        "done": "status_done_strip",
    }

    def _set_status_strip(self, state: str, **fields: Any) -> None:
        """Update the strip to one of {idle, ready, synthesizing, done}.

        ``idle`` hides the strip. Other states show it, set the background
        color, and interpolate ``fields`` into the language-appropriate
        template.
        """
        # Always remember the last state so UI-language toggle can re-render.
        self._status_strip_state = state
        self._status_strip_fields = dict(fields)

        if state == "idle":
            if hasattr(self, "_status_strip_frame"):
                self._status_strip_frame.grid_remove()
            return

        if not hasattr(self, "_status_strip_frame"):
            return

        color = self._STATUS_STRIP_COLORS.get(state, gui_style.INFO)
        key = self._STATUS_STRIP_KEYS.get(state)
        if key is None:
            return

        template = self._s(key)
        # ``rtf_suffix`` is optional in the synthesizing template; callers
        # that don't have a live RTF yet can omit it.
        if "rtf_suffix" not in fields:
            fields = {**fields, "rtf_suffix": ""}
        try:
            text = template.format(**fields)
        except (KeyError, ValueError):
            # Missing field — fall back to a safe minimal line rather than
            # crashing the UI thread.
            text = f"{fields.get('name', '')}"

        self._status_strip_frame.configure(fg_color=color)
        self._status_strip_label.configure(text=text)
        self._status_strip_frame.grid()

    def _update_synthesizing_strip(self, ev: "ProgressEvent") -> None:
        """Refresh the strip while a chunk event is being processed."""
        if not hasattr(self, "_status_strip_frame"):
            return
        if ev.total_chunks <= 0:
            return
        name = self._run_name or self._s("tab_text")
        ratio = ev.total_done / ev.total_chunks
        pct = int(round(ratio * 100))

        # ETA: prefer the event's own eta_s if present (0.0 is the field's
        # default, not an estimate); else derive from elapsed-so-far and
        # remaining chunks.
        measured = self._time_left(ev.total_done, ev.total_chunks)
        eta_s = getattr(ev, "eta_s", None) or measured

        if _duration_estimate is not None and eta_s is not None:
            eta_human = _duration_estimate.format_duration(eta_s)
        else:
            eta_human = "?"

        hhmm = "?" if eta_s is None else (
            datetime.now() + timedelta(seconds=eta_s)).strftime("%H:%M")

        # Optional RTF suffix — we only have a rough estimate from running
        # averages if the event carries audio_s / synth_s. Best-effort.
        rtf_suffix = ""
        audio_s = getattr(ev, "audio_s", None)
        synth_s = getattr(ev, "synth_s", None)
        if audio_s and synth_s and synth_s > 0:
            rtf = audio_s / synth_s
            rtf_suffix = f" \u00B7 RTF {rtf:.2f}x"

        self._set_status_strip(
            "synthesizing",
            name=name,
            pct=pct,
            eta_human=eta_human,
            hhmm=hhmm,
            rtf_suffix=rtf_suffix,
        )

    def _time_left(self, done: int, total: int) -> Optional[float]:
        """Seconds until the run is ready, None while there is no telling.

        Parts that an earlier try left behind go by at once. They say nothing
        about the speed, so the clock starts after the last of them.
        """
        now = datetime.now()
        # The first event may already count chapters made by an earlier run.
        last_time, last_done = self._eta_last or (now, done)
        if self._eta_start is None:
            self._eta_start = (last_time, last_done)
        if done > last_done and (now - last_time).total_seconds() < 0.25:
            self._eta_start = (now, done)
        self._eta_last = (now, done)
        start_time, start_done = self._eta_start
        if done >= total:
            return 0.0
        if done <= start_done:
            return None
        elapsed = (now - start_time).total_seconds()
        return elapsed * (total - done) / (done - start_done)

    def _update_done_strip(self, output_path: Optional[str]) -> None:
        """Flip the strip into green ``done`` state after a successful run."""
        if not hasattr(self, "_status_strip_frame"):
            return
        name = self._run_name or (
            Path(output_path).name if output_path else ""
        )
        started = getattr(self, "_synth_started_at", None)
        if started is not None:
            elapsed = (datetime.now() - started).total_seconds()
            if _duration_estimate is not None:
                wall_human = _duration_estimate.format_duration(elapsed)
            else:
                wall_human = f"{int(elapsed)} s"
        else:
            wall_human = "?"

        size_mb = 0.0
        if output_path:
            size_mb = _output_size_bytes(output_path) / 1024 / 1024

        self._set_status_strip(
            "done", name=name, wall_human=wall_human, size_mb=size_mb,
        )

    # ---- 0. Update banner ---------------------------------------------

    def _build_update_banner(self, parent: ctk.CTkFrame, row: int) -> None:
        self._update_banner = ctk.CTkFrame(
            parent,
            fg_color=gui_style.SUCCESS,
            corner_radius=gui_style.RADIUS_MD,
        )
        self._update_banner.grid(
            row=row, column=0, sticky="ew", pady=(0, gui_style.PAD_SM)
        )
        self._update_banner.columnconfigure(0, weight=1)

        self._update_label = ctk.CTkLabel(
            self._update_banner, text="", text_color="white",
            font=gui_style.font_body(),
        )
        self._update_label.grid(
            row=0, column=0, sticky="w",
            padx=(gui_style.PAD_MD, gui_style.PAD_SM),
            pady=gui_style.PAD_SM,
        )

        self._update_btn = ctk.CTkButton(
            self._update_banner, text=self._s("update_now"),
            command=self._on_update_click,
            font=gui_style.font_button(),
            corner_radius=gui_style.RADIUS_SM,
            image=gui_style.icon("download", size=16),
            compound="left",
        )
        self._update_btn.grid(
            row=0, column=1,
            padx=(0, gui_style.PAD_XS), pady=gui_style.PAD_XS,
        )

        # Link to this update's release page on GitHub, always visible when
        # the banner is shown: what changed, and the installer. Works even if the in-app updater is broken
        # (as happened on v3.3.1); gives the user a visible escape hatch
        # without needing to know about the Releases page.
        # Darker green hovers keep the button readable on the SUCCESS bg
        # when the user mouses over. Tied to gui_style.SUCCESS via a
        # small deepening; kept as literals because CTk doesn't expose a
        # darken() helper.
        self._update_browser_btn = ctk.CTkButton(
            self._update_banner,
            text=self._s("update_view_on_github"),
            command=self._on_update_browser_click,
            font=gui_style.font_button(),
            corner_radius=gui_style.RADIUS_SM,
            fg_color="transparent", border_width=1, border_color="white",
            text_color="white", hover_color=("#156326", "#0f7a2a"),
        )
        self._update_browser_btn.grid(
            row=0, column=2,
            padx=(0, gui_style.PAD_SM), pady=gui_style.PAD_XS,
        )

        # Expandable "What's new" — the release notes the updater already
        # fetched (UpdateInfo.release_notes) but never showed. Collapsed by
        # default so the banner stays one line; the toggle (row 1) and the
        # notes (row 2) are only gridded when a release actually carries
        # notes — see _show_update_banner. Both span the three columns above.
        self._whatsnew_expanded = False
        self._update_whatsnew_toggle = ctk.CTkButton(
            self._update_banner,
            text="",
            command=self._toggle_whatsnew,
            font=gui_style.font_button(),
            fg_color="transparent",
            hover_color=("#156326", "#0f7a2a"),
            text_color="white",
            anchor="w",
            corner_radius=gui_style.RADIUS_SM,
        )
        self._update_whatsnew_toggle.grid(
            row=1, column=0, columnspan=3, sticky="w",
            padx=(gui_style.PAD_MD, gui_style.PAD_SM), pady=(0, gui_style.PAD_XS),
        )
        self._update_whatsnew_toggle.grid_remove()

        self._update_whatsnew_text = ctk.CTkLabel(
            self._update_banner,
            text="",
            text_color="white",
            font=gui_style.font_body(),
            justify="left",
            anchor="w",
            wraplength=520,
        )
        self._update_whatsnew_text.grid(
            row=2, column=0, columnspan=3, sticky="w",
            padx=(gui_style.PAD_MD, gui_style.PAD_MD), pady=(0, gui_style.PAD_SM),
        )
        self._update_whatsnew_text.grid_remove()

        # Download progress lives INSIDE the banner, not on the synthesis
        # progress bar elsewhere in the window — so the user sees motion
        # right where they clicked "Update now". Starts indeterminate (an
        # animated barber-pole) the instant the click lands, so the banner
        # never looks frozen even before the first byte arrives, and
        # switches to a real percentage bar once the download size is known.
        # Driven by _begin/_render/_end_update_progress in UpdateMixin.
        self._update_progress = ctk.CTkProgressBar(
            self._update_banner,
            mode="indeterminate",
            progress_color="white",
            fg_color=("#156326", "#0f7a2a"),
            height=10,
            corner_radius=gui_style.RADIUS_SM,
        )
        self._update_progress.grid(
            row=3, column=0, columnspan=3, sticky="ew",
            padx=(gui_style.PAD_MD, gui_style.PAD_MD),
            pady=(0, gui_style.PAD_SM),
        )
        self._update_progress.grid_remove()

        # Hidden by default.
        self._update_banner.grid_remove()

    def _on_update_browser_click(self) -> None:
        """Open the offered update's GitHub release page in the browser.

        Escape hatch for any case where the in-app update flow can't
        complete (buggy shadowing method in an older version, file lock,
        AV quarantine, etc.). Always works because it's just a webbrowser.open.
        """
        import webbrowser
        url = (
            f"https://github.com/{GITHUB_REPO}/releases/latest"
            if not self._pending_update or not self._pending_update.latest_version
            else f"https://github.com/{GITHUB_REPO}/releases/tag/"
                 f"v{self._pending_update.latest_version}"
        )
        try:
            webbrowser.open(url, new=2)
        except Exception as exc:
            from tkinter import messagebox
            messagebox.showerror(self._s("error"), f"{url}\n\n{exc}")

    def _whatsnew_toggle_text(self) -> str:
        """Label for the What's-new expander, with a ▾/▴ affordance."""
        arrow = "▴" if self._whatsnew_expanded else "▾"
        return f"{self._s('whats_new')} {arrow}"

    def _toggle_whatsnew(self) -> None:
        """Expand/collapse the release notes shown under the update banner."""
        self._whatsnew_expanded = not self._whatsnew_expanded
        if self._whatsnew_expanded:
            self._update_whatsnew_text.grid()
        else:
            self._update_whatsnew_text.grid_remove()
        self._update_whatsnew_toggle.configure(text=self._whatsnew_toggle_text())

    # ---- 1. Input tabs ------------------------------------------------

    def _build_input_tabs(self, parent: ctk.CTkFrame, row: int) -> None:
        # On a low screen the text box gives up its height first, so that the
        # rows below it stay on the screen.
        missing = WINDOW_MIN_H - self._window_height
        self._input_nb = ctk.CTkTabview(
            parent, height=max(110, 200 - missing), command=self._on_tab_changed
        )
        self._input_nb.grid(row=row, column=0, sticky="ew", pady=(0, 8))

        # Book tab (accepts PDF / EPUB / TXT — the internal tab name is
        # kept short for the CTkTabview header).
        pdf_tab_name = self._s("tab_pdf")
        pdf_frame = self._input_nb.add(pdf_tab_name)
        pdf_frame.columnconfigure(0, weight=1)

        self._pdf_entry = ctk.CTkEntry(pdf_frame, state="disabled")
        self._pdf_entry.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        # Set initial placeholder text.
        self._pdf_entry.configure(state="normal")
        self._pdf_entry.insert(0, "Ei tiedostoa valittu")
        self._pdf_entry.configure(state="disabled")

        self._pdf_browse_btn = ctk.CTkButton(
            pdf_frame, text="Selaa\u2026", command=self._browse_pdf, width=100,
            image=gui_style.icon("folder", size=16),
            compound="left",
        )
        self._pdf_browse_btn.grid(row=0, column=1)

        # Text tab
        text_tab_name = self._s("tab_text")
        text_frame = self._input_nb.add(text_tab_name)
        text_frame.columnconfigure(0, weight=1)
        text_frame.rowconfigure(0, weight=1)

        self._text_widget = ctk.CTkTextbox(
            text_frame, height=max(70, 160 - missing), wrap="word",
            font=ctk.CTkFont(size=13)
        )
        self._text_widget.grid(row=0, column=0, sticky="nsew")

        # Placeholder handling.
        self._text_placeholder = "Kirjoita tai liitä teksti tähän..."
        self._text_has_placeholder = True
        self._text_widget.insert("1.0", self._text_placeholder)
        self._text_widget.configure(text_color="gray")
        self._text_widget.bind("<FocusIn>", self._on_text_focus_in)
        self._text_widget.bind("<FocusOut>", self._on_text_focus_out)
        self._text_widget.bind("<KeyRelease>", self._on_text_keyrelease)

        # Build the tab name map.
        self._tab_name_map = {
            pdf_tab_name: "pdf",
            text_tab_name: "text",
        }

    def _on_text_focus_in(self, _event: object = None) -> None:
        if self._text_has_placeholder:
            self._text_widget.delete("1.0", tk.END)
            self._text_widget.configure(text_color=("black", "white"))
            self._text_has_placeholder = False
            self._update_action_buttons_state()

    def _on_text_focus_out(self, _event: object = None) -> None:
        content = self._text_widget.get("1.0", tk.END).strip()
        if not content:
            self._text_widget.insert("1.0", self._text_placeholder)
            self._text_widget.configure(text_color="gray")
            self._text_has_placeholder = True
        self._update_action_buttons_state()

    def _on_text_keyrelease(self, _event: object = None) -> None:
        """Keep the action-row gating honest while the user types."""
        self._update_action_buttons_state()

    # ---- 2. Settings frame --------------------------------------------

    def _toggle_settings(self) -> None:
        """Show/hide the Asetukset body."""
        self._settings_open = not self._settings_open
        if self._settings_open:
            self._settings_outer.grid()
            self._settings_header_btn.configure(
                text=f"\u25BE {self._s('settings_frame')}")
        else:
            self._settings_outer.grid_remove()
            self._settings_header_btn.configure(
                text=f"\u25B8 {self._s('settings_frame')}")

    # ---- 5. Log panel (collapsible) -----------------------------------

    def _build_log_panel(
        self, parent: ctk.CTkFrame, row: int, stretch_row: int
    ) -> None:
        # Secondary-style toggle button above the log surface card —
        # matches the Sample/Listen/Open folder visual vocabulary so the
        # toolbar reads as a consistent row of utility controls.
        toggle_frame = ctk.CTkFrame(parent, fg_color="transparent")
        toggle_frame.grid(
            row=row, column=0, sticky="ew", pady=(gui_style.PAD_XS, 0)
        )

        self._log_toggle_btn = ctk.CTkButton(
            toggle_frame, text="Piilota loki", command=self._toggle_log,
            width=160,
            font=gui_style.font_button(),
            fg_color=gui_style.BTN_SECONDARY_BG,
            hover_color=gui_style.BTN_SECONDARY_HOVER,
            text_color=gui_style.TEXT_PRIMARY,
            border_width=1,
            border_color=gui_style.BORDER_SUBTLE,
            corner_radius=gui_style.RADIUS_SM,
            image=gui_style.icon("list", size=16),
            compound="left",
        )
        self._log_toggle_btn.grid(row=0, column=0, sticky="w")

        # Save-error-log button: exports the diagnostic log so a user can hand
        # it to the developer after a failure. Sits right next to the log
        # toggle — where users look when something goes wrong.
        self._save_log_btn = ctk.CTkButton(
            toggle_frame, text=self._s("save_error_log"),
            command=self._save_error_log,
            width=160,
            font=gui_style.font_button(),
            fg_color=gui_style.BTN_SECONDARY_BG,
            hover_color=gui_style.BTN_SECONDARY_HOVER,
            text_color=gui_style.TEXT_PRIMARY,
            border_width=1,
            border_color=gui_style.BORDER_SUBTLE,
            corner_radius=gui_style.RADIUS_SM,
            image=gui_style.icon("download", size=16),
            compound="left",
        )
        self._save_log_btn.grid(
            row=0, column=1, sticky="w", padx=(gui_style.PAD_SM, 0)
        )

        # Surface card around the log textbox — same 1px-border + elevated
        # fill treatment as the settings panel and engine bar so every
        # major section reads at the same elevation level.
        self._log_frame = ctk.CTkFrame(
            parent,
            fg_color=gui_style.BG_SURFACE_1,
            border_width=1,
            border_color=gui_style.BORDER_SUBTLE,
            corner_radius=gui_style.RADIUS_MD,
        )
        # Placed in stretch_row so it can grow.
        self._log_frame.grid(
            row=stretch_row, column=0, sticky="nsew",
            pady=(gui_style.PAD_XS, 0),
        )
        self._log_frame.columnconfigure(0, weight=1)
        self._log_frame.rowconfigure(0, weight=1)

        # font_log() resolves the mono chain Cascadia Mono → Cascadia
        # Code → Consolas → TkFixedFont — fail-safe on dev boxes that
        # don't have Cascadia installed.
        self._log_text = ctk.CTkTextbox(
            self._log_frame, height=200, wrap="word",
            font=gui_style.font_log(),
            fg_color=gui_style.BG_SURFACE_1,
            border_width=0,
        )
        self._log_text.grid(
            row=0, column=0, sticky="nsew",
            padx=gui_style.PAD_SM, pady=gui_style.PAD_SM,
        )
        self._log_text.configure(state="disabled")

        # Visible by default (log panel shown on launch).

    # ------------------------------------------------------------------
    # Engine list population
    # ------------------------------------------------------------------

    def _populate_engine_list(self) -> None:
        """Fill the engine combobox from the registry + Chatterbox check.

        Runs check_status() on every engine so the dropdown label
        reflects current availability (e.g. "Piper (ladattava)" when
        voices are missing). Also filters by the currently selected
        Kieli — engines whose supported_languages() does not include
        the chosen language are hidden from the dropdown, enforcing
        the Kieli → Moottori → Ääni funnel.
        """
        selected = self._engine_display_to_id.get(self._engine_cb.get())
        self._engine_display_to_id.clear()

        # Resolve current language; fall back to 'fi' during the first
        # build pass where _lang_cb may not exist yet.
        try:
            current_lang = self._current_language()
        except AttributeError:
            current_lang = "fi"

        # Status dots give the user a glanceable read of each engine:
        #   🟢 ready    🟡 needs download (voice or model)    🔴 not available
        for engine in list_engines():
            # Skip engines that don't speak the selected language at all.
            try:
                if current_lang not in engine.supported_languages():
                    continue
            except Exception:
                # Be defensive: a buggy third-party engine must not
                # break the whole dropdown.
                pass
            dot = "\U0001F7E2"  # green circle — default: ready
            try:
                status = engine.check_status()
                if not status.available:
                    dot = "\U0001F534"  # red circle
                elif status.needs_download:
                    dot = "\U0001F7E1"  # yellow circle
            except Exception as exc:
                logger.debug("engine.check_status() failed for %s", engine.id, exc_info=exc)
            label = f"{dot}  {engine.display_name}"
            self._engine_display_to_id[label] = engine.id

        labels = list(self._engine_display_to_id.keys())
        self._engine_cb.configure(values=labels)
        # Keep the selected engine, by id: its label changes with its status.
        self._engine_cb.set(next(
            (lbl for lbl, eid in self._engine_display_to_id.items()
             if eid == selected),
            labels[0] if labels else "",
        ))

    def _current_engine_id(self) -> str:
        display = self._engine_cb.get()
        return self._engine_display_to_id.get(display, "")

    def _current_engine(self) -> Optional[TTSEngine]:
        eid = self._current_engine_id()
        if not eid:
            return None
        return get_engine(eid)

    def _current_language(self) -> str:
        return LANGUAGES.get(self._lang_cb.get(), "fi")

    def _current_voice(self) -> Optional[Voice]:
        engine = self._current_engine()
        if not engine:
            return None
        display = self._voice_cb.get()
        voice_id = self._voice_display_to_id.get(display)
        for voice in self._all_voices(engine):
            if (voice.display_name == display if voice_id is None
                    else voice.id == voice_id):
                return voice
        return None

    def _all_voices(self, engine: TTSEngine) -> list[Voice]:
        """The engine's own voices, then the imported voice packs."""
        lang = self._current_language()
        return [*engine.list_voices(lang), *self._voice_pack_voices(engine, lang)]

    def _select_voice_id(self, voice_id: str) -> bool:
        """Select a voice in the dropdown by id. False when it is not there."""
        for display, vid in self._voice_display_to_id.items():
            if vid == voice_id:
                self._voice_cb.set(display)
                return True
        return False

    def _voice_pack_voices(self, engine: TTSEngine, language: str) -> list[Voice]:
        """Return Voice entries for installed voice packs that match
        ``engine`` + ``language``.

        Packs are surfaced only for Chatterbox: other engines don't use
        the clone-by-reference path the pack artefact is built around.
        The id uses the ``voicepack:<slug>`` prefix so
        :meth:`_resolve_voice_pack` can map the pick back to a concrete
        ``VoicePack`` and hand the reference audio to the synthesiser.
        """
        if getattr(engine, "id", "") != "chatterbox_grandmom":
            return []
        tag = self._s("voice_pack_tag")
        packs = [
            pack for pack in self._list_installed_voice_packs()
            if not pack.meta.language or pack.meta.language == language
        ]
        names = [pack.display_name for pack in packs]
        out: list[Voice] = []
        for pack in packs:
            name = pack.display_name
            if names.count(name) > 1:  # two packs may share a name
                name = f"{name} [{pack.root.name}]"
            out.append(
                Voice(
                    id=f"voicepack:{pack.root.name}",
                    display_name=f"{name} ({tag})",
                    language=language,
                )
            )
        return out

    def _list_installed_voice_packs(self) -> list[VoicePack]:
        """Return installed voice packs, or an empty list on any error.

        The GUI tolerates a broken packs root (missing dir, stray files,
        invalid meta.yaml) — the pack loader skips unreadable entries,
        but we also shield against any unexpected raise so the voice
        dropdown never empties on account of a voice-pack glitch.
        """
        try:
            return list_packs()
        except Exception as exc:  # pragma: no cover — defensive
            logger.debug("list_packs() failed", exc_info=exc)
            return []

    def _resolve_voice_pack(self, voice_id: Optional[str]) -> Optional[VoicePack]:
        """Map a ``voicepack:<slug>`` voice id to the installed pack."""
        if not voice_id or not voice_id.startswith("voicepack:"):
            return None
        slug = voice_id.split(":", 1)[1]
        for pack in self._list_installed_voice_packs():
            if pack.root.name == slug:
                return pack
        return None

    def _voice_pack_tag_suffixes(self) -> tuple[str, ...]:
        """Every `` (<tag>)`` suffix the Voice dropdown could carry — one per
        UI language.

        The dropdown builds a pack entry with whatever UI language was active
        when it was last populated, and a later UI-language switch does NOT
        repopulate it (``_apply_ui_language`` leaves the Voice list alone). So
        the live suffix can be in a different language than ``_s()`` currently
        returns. Matching against ALL languages' tags keeps pack detection and
        resolution working across a UI-language toggle instead of silently
        falling back to the default voice — the exact silent-fallback class this
        whole resolver exists to kill.
        """
        return tuple(
            f" ({strings['voice_pack_tag']})" for strings in _STRINGS.values()
        )

    def _selection_is_voice_pack(self) -> bool:
        """True when the Voice dropdown currently shows a voice-pack entry.

        A pack entry reads ``"<name> (<tag>)"`` in some UI language; a built-in
        voice ends with no tag suffix. Used to refuse a silent fall-back to the
        default voice when a pack is selected but can't be resolved.
        """
        display = self._voice_cb.get() if hasattr(self, "_voice_cb") else ""
        return bool(display) and display.endswith(self._voice_pack_tag_suffixes())

    def _selected_voice_pack(self) -> Optional[VoicePack]:
        """Resolve the voice pack selected in the Voice dropdown, robustly.

        :meth:`_current_voice` re-derives the pick by regenerating the
        language-filtered pack list and matching the combobox display exactly.
        That can miss — a language toggle, a transient pack-list read, an
        engine-resolution hiccup — and then synthesis silently falls back to
        the default voice (the field bug where an imported pack came out
        sounding like Grandmom). This resolves the selection directly: match the
        shown display against each installed pack's full ``"<name> (<tag>)"``
        form, in every UI language, with no language filter and no
        ``_current_voice`` dependency. Exact full-string matching (rather than
        stripping a fixed-length suffix) survives a UI-language switch that left
        a stale tag, and can't be fooled by a built-in voice whose own name
        happens to end with the tag text. Returns ``None`` only when the
        selection is a built-in voice or no installed pack matches the shown
        name.
        """
        if not self._selection_is_voice_pack():
            return None
        display = self._voice_cb.get()
        pack = self._resolve_voice_pack(self._voice_display_to_id.get(display))
        if pack is not None:
            return pack
        for pack in self._list_installed_voice_packs():
            for suffix in self._voice_pack_tag_suffixes():
                if display == f"{pack.display_name}{suffix}":
                    return pack
        return None

    def _pack_for_run(self) -> Optional[str]:
        """The folder of the voice pack to speak with, if any.

        None next to a reference recording: the recording is the voice, and
        a trained pack would still change it. A job from a version that
        passed both goes on with both.
        """
        if self._ref_audio_var.get():
            return self._resume_pack
        pack = self._selected_voice_pack()
        return str(pack.root) if pack is not None else None

    def _voice_pack_reference_path(self, pack: VoicePack) -> Optional[str]:
        """Pick the audio file Chatterbox should clone from.

        Prefer ``reference.wav`` (curated few-shot reference); fall back
        to ``sample.wav`` so even LoRA packs (where the adapter would
        normally drive voicing, but we don't have the LoRA runtime path
        yet) at least produce *something* in the right voice ballpark.
        """
        if pack.reference_path is not None and pack.reference_path.exists():
            return str(pack.reference_path)
        if pack.sample_path.exists():
            return str(pack.sample_path)
        return None

    def _effective_reference_audio(
        self, voice: Optional[Voice], manual_ref: Optional[str]
    ) -> Optional[str]:
        """Return the reference audio to feed synthesis for ``voice``.

        A voice pack selection auto-populates the reference path from
        the pack artefact, so the Chatterbox clone path runs out of the
        pack's ``reference.wav`` (or ``sample.wav`` fallback) without
        the user having to browse to it manually. If the user has an
        explicit entry in the Ref. ääni field, that wins — lets power
        users override pack choice on a per-run basis.

        Pack resolution prefers the ``voice``-id route (correct for callers
        that pass an explicit voice), but falls back to the robust
        dropdown-based :meth:`_selected_voice_pack` when that route misses —
        e.g. after a UI-language switch, where ``_current_voice`` rebuilds the
        pack list with the current-language tag and no longer matches the stale
        display, so ``voice`` arrives as ``None``. Without the fallback the
        preview/clone paths would silently lose the pack reference and run in
        the default voice (the same silent-fallback class this resolver exists
        to kill).
        """
        if manual_ref:
            return manual_ref
        pack = self._resolve_voice_pack(voice.id) if voice is not None else None
        if pack is None:
            pack = self._selected_voice_pack()
        if pack is None:
            return None
        return self._voice_pack_reference_path(pack)

    # ------------------------------------------------------------------
    # Input mode helpers
    # ------------------------------------------------------------------

    @property
    def _input_mode(self) -> str:
        """Return 'pdf' or 'text' based on the active tabview tab."""
        current_tab = self._input_nb.get()
        return self._tab_name_map.get(current_tab, "pdf")

    def _on_tab_changed(self) -> None:
        """Refresh the auto-generated output path when switching tabs."""
        # Update the raw input mode tracker.
        self._input_mode_raw = self._input_mode
        self._auto_output_path()
        if not self._synth_running:
            # The strip describes the picked book.
            if self._input_mode == "pdf":
                self._refresh_ready_status_strip()
            elif getattr(self, "_status_strip_state", "") == "ready":
                self._set_status_strip("idle")
        self._update_action_buttons_state()

    # ------------------------------------------------------------------
    # Engine change
    # ------------------------------------------------------------------

    def _on_engine_changed(self, selection: str = "") -> None:
        self._refresh_voice_list()
        # Engine change affects the wall-time estimate — refresh the strip.
        self._refresh_ready_status_strip()

    def _on_language_changed(self, selection: str = "") -> None:
        # Kieli drives the whole cascade: first re-filter engines so the
        # user can't stay on one that can't speak the new language, then
        # re-filter voices inside the surviving engine, then persist.
        self._populate_engine_list()
        self._refresh_voice_list()
        # Language change affects both audio rate and wall time — refresh.
        self._refresh_ready_status_strip()
        # Persist the new Kieli so the choice survives across sessions.
        # Safe here because the combobox command is only wired after
        # __init__ finishes — see _wire_engine_bar_callbacks().
        self._save_current_config()

    def _wire_engine_bar_callbacks(self) -> None:
        """Attach command= callbacks to the engine-bar comboboxes.

        Called at the end of __init__, AFTER _build_ui() and
        _apply_loaded_config() have finished programmatically setting
        initial values. This guarantees the Kieli/Moottori cascade only
        runs on real user picks, never on construction-time .set() calls.
        """
        self._lang_cb.configure(command=self._on_language_changed)
        self._engine_cb.configure(command=self._on_engine_changed)
        self._speed_cb.configure(
            command=lambda _choice: self._refresh_ready_status_strip())

    def _update_voice_count_label(self, n: int) -> None:
        """Render the grey side-label e.g. '3 suomenkielist\u00e4 \u00e4\u00e4nt\u00e4'."""
        if not hasattr(self, "_voice_count_lbl"):
            return
        lang = self._current_language()
        lang_key = f"lang_name_{lang}"
        lang_name = self._s(lang_key) if lang_key in _STRINGS.get(self._ui_lang, {}) else lang
        text = self._s("voice_count_label").format(n=n, lang_name=lang_name)
        self._voice_count_lbl.configure(text=text)

    def _refresh_voice_list(self) -> None:
        """Refresh voices, status label, and capability widgets."""
        engine = self._current_engine()
        if engine is None:
            self._voice_display_to_id = {}
            self._voice_cb.configure(values=[])
            self._voice_cb.set("")
            self._update_voice_count_label(0)
            self._engine_status_lbl.configure(text="")
            self._update_capability_widgets(False, False, False)
            return

        status = engine.check_status()
        if not status.available:
            self._engine_status_lbl.configure(text_color=_CLR_UNAVAILABLE)
            self._engine_status_lbl.configure(text=status.reason)
            # Still populate the dropdown so imported voice packs stay
            # visible even when the engine binary/venv is missing — the
            # user can't synthesise yet, but they can see what's imported
            # and keep the pick sticky across install flows.
            self._populate_voice_combobox(engine)
        elif status.needs_download:
            self._engine_status_lbl.configure(text_color=_CLR_NEEDS_SETUP)
            self._engine_status_lbl.configure(
                text=f"{status.reason}  {self._s('download_starts_itself')}"
            )
            self._populate_voice_combobox(engine)
        else:
            self._engine_status_lbl.configure(text_color=_CLR_READY)
            self._engine_status_lbl.configure(text=engine.description)
            self._populate_voice_combobox(engine)

        self._update_capability_widgets(
            supports_cloning=bool(engine.supports_voice_cloning),
            supports_description=bool(engine.supports_voice_description),
            supports_speed=bool(engine.supports_speed),
        )
        self._update_action_buttons_state()

    def _populate_voice_combobox(self, engine: TTSEngine) -> None:
        """Fill the Voice list. The selected voice stays selected when it is
        still there; otherwise the engine's default takes its place."""
        selected = self._voice_display_to_id.get(self._voice_cb.get())
        combined = self._all_voices(engine)
        names = [v.display_name for v in combined]
        self._voice_display_to_id = {v.display_name: v.id for v in combined}
        self._voice_cb.configure(values=names)
        if names:
            default = engine.default_voice(self._current_language())
            if not (selected and self._select_voice_id(selected)
                    or default and self._select_voice_id(default)):
                self._voice_cb.set(names[0])
        else:
            self._voice_cb.set("")
        self._update_voice_count_label(len(names))

    def _update_capability_widgets(
        self, supports_cloning: bool, supports_description: bool,
        supports_speed: bool,
    ) -> None:
        # Greyed out, not hidden: the pack buttons share its row.
        self._speed_cb.configure(
            state="readonly" if supports_speed else "disabled"
        )

        for w in (self._ref_label, self._ref_frame):
            if supports_cloning:
                w.grid()
            else:
                w.grid_remove()

        for w in (self._desc_label, self._voice_desc_entry):
            if supports_description:
                w.grid()
            else:
                w.grid_remove()

        # Chatterbox is the only engine that reads the chunk-chars knob; for
        # every other engine the spinbox is inert clutter, so hide it unless
        # Chatterbox is the active pick. Keeps the engine-bar honest: if a
        # widget is visible, the engine actually uses it.
        engine_id = self._current_engine_id()
        chunk_visible = engine_id == "chatterbox_grandmom"
        for attr in ("_chunk_chars_label", "_chunk_chars_spin"):
            widget = getattr(self, attr, None)
            if widget is None:
                continue
            if chunk_visible:
                widget.grid()
            else:
                widget.grid_remove()

    # ------------------------------------------------------------------
    # Progressive disclosure — action buttons follow configuration state
    # ------------------------------------------------------------------

    def _has_usable_input(self) -> bool:
        """True iff the active input tab actually has something to synthesize."""
        if self._input_mode == "pdf":
            return bool(self._pdf_path)
        if self._text_has_placeholder:
            return False
        return bool(self._text_widget.get("1.0", tk.END).strip())

    def _has_playable_output(self) -> bool:
        """True iff a previous run left a real MP3 for Preview / Open folder."""
        for path in (
            getattr(self, "_last_playable_path", None),
            getattr(self, "_output_path", None),
        ):
            if path and os.path.isfile(path):
                return True
        return False

    def _update_action_buttons_state(self) -> None:
        """Central switchboard for Convert / Make sample / Preview / Open folder.

        Called on every hook that changes input- or voice-configuration
        state (tab change, text edit, PDF load, engine/voice refresh,
        apply_loaded_config, run-complete). Skipped while a run is in
        flight — _set_running_state owns the buttons during synthesis.

        Convert + Make sample: need input + voice.
        Preview + Open folder: need a playable output from a prior run.
        Test voice is on the engine bar and owns its own state.
        """
        if getattr(self, "_synth_running", False):
            return

        has_input = self._has_usable_input()
        has_voice = self._current_voice() is not None
        primary_state = "normal" if has_input and has_voice else "disabled"

        for attr in ("_convert_btn", "_sample_btn"):
            btn = getattr(self, attr, None)
            if btn is not None:
                btn.configure(state=primary_state)

        has_output = self._has_playable_output()
        for attr, usable in (
            # While something plays, Preview is the Stop button.
            ("_listen_btn", has_output or self._is_playing()),
            ("_open_folder_btn", has_output),
        ):
            btn = getattr(self, attr, None)
            if btn is not None:
                btn.configure(state="normal" if usable else "disabled")

        # Continue is driven by saved job state rather than widget state, so
        # it is refreshed here too: this is the one hook that fires on every
        # transition that could change whether there is something to resume.
        self._refresh_resume_affordance()

    # ------------------------------------------------------------------
    # File dialogs
    # ------------------------------------------------------------------

    def _bump_output_path_if_exists(self) -> None:
        """If the current output path already points at an existing file,
        bump it to the next free numbered variant so Muunna never
        overwrites the previous recording.

        Pure numbering logic lives in
        :func:`synthesis_orchestrator.reserve_output_path`;
        this method only updates the widget state.
        """
        if not self._output_path:
            return
        self._release_output_name()
        asked = self._output_path
        if self._numbered_name and self._numbered_name[1] == asked:
            asked = self._numbered_name[0]  # book.mp3, not book_2_2.mp3
        new_path, self._output_lock = reserve_output_path(asked)
        self._numbered_name = (asked, new_path)
        if new_path == self._output_path:
            return  # Fresh name, nothing to do.
        self._output_path = new_path
        self._out_entry.configure(state="normal")
        self._out_entry.delete(0, tk.END)
        self._out_entry.insert(0, new_path)
        self._out_entry.configure(state="disabled")

    def _release_output_name(self) -> None:
        lock, self._output_lock = self._output_lock, None
        if lock is not None:
            lock.release()

    def _default_output_dir(self) -> Path:
        """Thin wrapper around :func:`synthesis_orchestrator.default_output_dir`."""
        return default_output_dir()

    def _auto_output_path(self) -> None:
        """Generate an automatic output path based on current input mode.

        Path computation lives in
        :func:`synthesis_orchestrator.suggest_output_path`; this method
        only syncs the widget + state.
        """
        # Another book may really be called book_2.
        self._numbered_name = None
        try:
            suggested = suggest_output_path(
                self._input_mode, self._pdf_path, self._user_out_dir)
        except OSError as exc:
            # The chosen folder is gone, e.g. an unplugged drive.
            self._append_log_warning(self._s("output_dir_unusable").format(
                folder=self._user_out_dir, error=exc))
            suggested = suggest_output_path(self._input_mode, self._pdf_path)
        self._out_entry.configure(state="normal")
        self._out_entry.delete(0, tk.END)
        self._out_entry.insert(0, suggested)
        self._out_entry.configure(state="disabled")
        self._output_path = suggested

    def _browse_pdf(self) -> None:
        # Accept PDF / EPUB / TXT so the same "Kirja" tab works for any
        # book-shaped input the parsers support. "All files" stays first
        # so the user can see and pick anything by default — the
        # book-only filters trimmed legitimate input on some Windows
        # locales where the extension matching was case-sensitive.
        if self._ui_lang == "fi":
            types = [
                ("Kaikki tiedostot", "*.*"),
                ("Kirjatiedostot", "*.pdf *.epub *.txt *.docx"),
                ("PDF-tiedostot", "*.pdf"),
                ("EPUB-tiedostot", "*.epub"),
                ("Tekstitiedostot", "*.txt"),
                ("Word-asiakirjat", "*.docx"),
            ]
        else:
            types = [
                ("All files", "*.*"),
                ("Book files", "*.pdf *.epub *.txt *.docx"),
                ("PDF files", "*.pdf"),
                ("EPUB files", "*.epub"),
                ("Text files", "*.txt"),
                ("Word documents", "*.docx"),
            ]
        path = filedialog.askopenfilename(
            title=self._s("select_pdf"),
            filetypes=types,
        )
        if path:
            self._pdf_path = path
            self._pdf_entry.configure(state="normal")
            self._pdf_entry.delete(0, tk.END)
            self._pdf_entry.insert(0, path)
            self._pdf_entry.configure(state="disabled")
            self._status_label_val.configure(text=self._s("pdf_selected"))
            self._auto_output_path()
            # Kick off a background parse+estimate so the sticky status
            # strip shows book metadata without blocking the UI thread.
            self._start_ready_estimate(path)
            self._update_action_buttons_state()

    # ---- Sticky status strip: ready-state estimate --------------------

    def _start_ready_estimate(self, path: str) -> None:
        """Parse the book on a worker thread and update the status strip.

        Parsing even a full EPUB/PDF is typically well under a second, but
        we still don't want to freeze the UI thread if the user picks a
        big file. The final text is posted via ``self.after(0, ...)``.
        """
        def _worker() -> None:
            try:
                book = parse_book(path, ocr=False)
                lengths = [len(ch.content) for ch in book.chapters]
            except Exception:
                return  # Silent: strip stays in its previous state.
            self.after(0, lambda: self._apply_ready_estimate(
                path, sum(lengths), max(lengths, default=0)))

        self._pending_ready_chars = None
        self._pending_ready_path = path
        if not self._synth_running:
            self._set_status_strip("idle")  # no longer about this book
        threading.Thread(target=_worker, daemon=True, name="ready-estimate").start()

    def _apply_ready_estimate(
        self, path: str, chars: int, longest: Optional[int] = None,
    ) -> None:
        """Store char count + refresh the strip on the main thread."""
        if path != self._pdf_path:
            return  # another book was picked while this one was read
        self._pending_ready_chars = chars
        self._pending_ready_path = path
        self._pending_ready_longest = longest
        self._refresh_ready_status_strip()

    def _refresh_ready_status_strip(self) -> None:
        """Recompute and show the ``ready`` strip from cached char count.

        Called on file pick, engine change, and language change. Safe to
        call when no file is selected (it becomes a no-op).
        """
        if self._synth_running:
            return  # the strip shows the run's progress
        chars = getattr(self, "_pending_ready_chars", None)
        if (not chars or self._input_mode != "pdf"
                or self._pending_ready_path != self._pdf_path):
            return
        if _duration_estimate is None:
            return  # Sibling agent's module not ready — skip gracefully.

        engine_id = self._current_engine_id() or "edge"
        lang = self._current_language() or "fi"
        engine = self._current_engine()
        speed = 1.0
        if engine is not None and engine.supports_speed:
            speed += int(self._current_rate().rstrip("%")) / 100
        try:
            est = _duration_estimate.estimate_job(
                chars, engine_id, lang, device="cuda", speed=speed,
            )
        except Exception:
            return

        engine_display = self._engine_cb.get() or engine_id
        name = Path(self._pdf_path).name
        self._set_status_strip(
            "ready",
            name=name,
            chars=max(1, round(chars / 1000)),
            audio_human=est.get("audio_human", "?"),
            wall_human=est.get("wall_human", "?"),
            engine_display=engine_display,
        )

    def _report_a_bug(self) -> None:
        """Open a pre-filled GitHub issue in the user's browser.

        The URL carries the app version, OS, and selected engine id so
        the user doesn't have to remember which build they were running.
        Failures are swallowed — if the browser can't be opened, we do
        not want to crash the GUI.
        """
        import webbrowser

        from src.bug_report import build_bug_report_url

        url = build_bug_report_url(
            app_version=APP_VERSION,
            engine_id=self._current_engine_id() or None,
        )
        try:
            webbrowser.open(url, new=2)
        except Exception:  # pragma: no cover - browser launcher is OS-level
            pass

    def _save_error_log(self) -> None:
        """Export the diagnostic log so the user can send it for support.

        Combines the persistent log file (full transcript plus any tracebacks
        and crashes captured by the file logger and the excepthooks) with the
        current on-screen log, then writes the result to a user-chosen path via
        a Save dialog. Always available — the whole point is to make handing a
        developer one complete file trivial.
        """
        parts: list[str] = []
        file_text = error_log.read_log_text().strip()
        if file_text:
            parts.append(file_text)
        else:
            # Fall back to the on-screen log ONLY when the persistent file is
            # empty/unavailable (e.g. logging setup failed). The file already
            # mirrors every on-screen line via tee_line, so adding the widget
            # text whenever the file exists would duplicate the current run in
            # the export.
            widget_text = self._log_text.get("1.0", tk.END).strip()
            if widget_text:
                parts.append(
                    "=== Current session (on-screen log) ===\n" + widget_text
                )
        content = "\n\n".join(parts)
        title = self._s("save_error_log").rstrip("…")
        if not content:
            messagebox.showinfo(title, self._s("save_error_log_empty"))
            return
        dest = filedialog.asksaveasfilename(
            title=title,
            defaultextension=".txt",
            initialfile="audiobookmaker-error-log.txt",
            filetypes=[
                (self._s("log_file_filter"), "*.txt"),
                (self._s("all_files_filter"), "*.*"),
            ],
        )
        if not dest:
            return
        try:
            Path(dest).write_text(content, encoding="utf-8")
        except OSError as exc:
            messagebox.showerror(self._s("error"), str(exc))
            return
        self._append_log_success(
            self._s("save_error_log_done").format(path=dest)
        )

    def _import_voice_pack(self) -> None:
        """File picker → ``install_pack_source`` → refresh Voice dropdown.

        Accepts a portable ``.abvpack.zip`` archive — the form produced by
        Export voice pack… and the easy thing to send between machines.
        The pack is copied into the user-data voice-packs root
        (``~/.audiobookmaker/voice_packs/``) so the app owns the canonical
        copy; the source file can be moved or deleted afterwards without
        breaking the imported voice.
        """
        source = filedialog.askopenfilename(
            title=self._s("import_pack_title"),
            filetypes=[
                (self._s("pack_archive_filter"), "*.zip"),
                (self._s("all_files_filter"), "*.*"),
            ],
        )
        if not source:
            return
        try:
            try:
                pack = install_pack_source(source)
            except FileExistsError:
                if self._synth_running or any_process_busy():
                    # The run may be speaking with this very pack.
                    messagebox.showinfo(
                        self._s("import_pack_title"), self._s("import_pack_busy"))
                    return
                if not messagebox.askyesno(
                    self._s("import_pack_title"), self._s("import_pack_replace")
                ):
                    return
                # Test voice may be playing the old pack's sample.
                _audio_player.get_player().stop()
                pack = install_pack_source(source, overwrite=True)
        except (VoicePackError, OSError) as exc:
            messagebox.showerror(
                self._s("error"),
                self._s("import_pack_error").format(error=str(exc)),
            )
            return
        self._append_log_success(
            self._s("import_pack_success").format(name=pack.display_name)
        )
        self._warn_missing_base_models(pack)
        self._refresh_voice_list()
        # If the active engine is Chatterbox, jump straight to the newly
        # imported pack so the user doesn't have to re-open the dropdown.
        engine = self._current_engine()
        if engine is not None and getattr(engine, "id", "") == "chatterbox_grandmom":
            self._select_voice_id(f"voicepack:{pack.root.name}")

    def _warn_missing_base_models(self, pack: VoicePack) -> None:
        """Log which base models the imported pack needs to actually speak.

        A pack ships only the voice-specific layer (a reference clip or a
        LoRA adapter); the multi-gigabyte base TTS weights download on
        first synthesis. Naming the requirement at import time means a
        missing-model failure later isn't a surprise on a fresh machine.
        """
        requirements = base_model_requirements(pack.meta)
        if not requirements:
            return
        self._append_log_warning(
            self._s("import_pack_base_models").format(models=", ".join(requirements))
        )

    def _export_voice_pack(self) -> None:
        """Bundle the selected voice pack into a portable ``.abvpack.zip``.

        Export targets the currently-selected voice. If the selection is
        not a voice pack (e.g. a built-in voice), there's nothing to
        export, so we tell the user to pick a pack first. Otherwise a Save
        dialog chooses the destination and ``export_pack`` writes the zip.
        """
        voice = self._current_voice()
        pack = self._resolve_voice_pack(voice.id) if voice is not None else None
        if pack is None:
            messagebox.showinfo(
                self._s("export_pack_btn").rstrip("…"),
                self._s("export_pack_no_selection"),
            )
            return
        dest = filedialog.asksaveasfilename(
            title=self._s("export_pack_title"),
            defaultextension=".zip",
            initialfile=f"{pack.root.name}{PACK_ARCHIVE_SUFFIX}",
            filetypes=[
                (self._s("pack_archive_filter"), "*.zip"),
                (self._s("all_files_filter"), "*.*"),
            ],
        )
        if not dest:
            return
        try:
            out = export_pack(pack.root, dest)
        except (VoicePackError, OSError) as exc:
            messagebox.showerror(
                self._s("error"),
                self._s("export_pack_error").format(error=str(exc)),
            )
            return
        self._append_log_success(
            self._s("export_pack_success").format(path=str(out))
        )

    def _browse_reference_audio(self) -> None:
        path = filedialog.askopenfilename(
            title=self._s("select_ref_audio"),
            filetypes=[
                (self._s("audio_files_filter"), "*.wav *.mp3 *.flac *.ogg *.m4a"),
                (self._s("all_files_filter"), "*.*"),
            ],
        )
        if path:
            self._ref_audio_var.set(path)

    def _clear_reference_audio(self) -> None:
        self._ref_audio_var.set("")

    def _browse_output(self) -> None:
        """Let the user pick an output folder. Filename is auto-generated."""
        current = self._out_entry.get()
        initial_dir = str(Path(current).parent) if current else str(Path.home())
        chosen = filedialog.askdirectory(
            title=self._s("save_as"),
            initialdir=initial_dir,
        )
        if not chosen:
            return
        if not can_write_to(chosen):
            messagebox.showerror(
                self._s("error"),
                self._s("output_dir_read_only").format(folder=chosen),
            )
            return
        # The folder stays chosen for every book after this one, and for the
        # next start. The file is named after the book.
        self._user_out_dir = Path(chosen)
        self._output_user_chosen = True
        self._auto_output_path()
        self._save_current_config()

    # ------------------------------------------------------------------
    # Engine installer (placeholder)
    # ------------------------------------------------------------------

    def _open_engine_manager(self) -> None:
        """Legacy entry-point. Routes to the in-place settings view."""
        self._show_settings_view()

    def _refuse_while_updating(self) -> bool:
        """Say no to new work once an update has started: installing it ends
        this process, whatever is running by then."""
        if self._updating is None:
            return False
        messagebox.showinfo(
            self._s("update_busy_title"), self._s("update_running_wait")
        )
        return True

    def _engine_install_in_progress(self) -> bool:
        """True while the engine manager is running an install/repair thread.

        The synth-launch handlers use this to refuse a Convert/Sample against a
        half-built venv, which fails and can corrupt the in-progress install.
        """
        view = getattr(self, "_settings_view", None)
        return view is not None and view.is_installing()

    # ------------------------------------------------------------------
    # Update self-heal: fallback when silent install didn't take effect
    # ------------------------------------------------------------------

    def _pop_to_foreground(self) -> None:
        """Force the main window to the active foreground.

        Called when the app launches as the result of a successful
        auto-update — the user clicked "Päivitä nyt" minutes ago and
        has likely moved on to other windows during the install. Bring
        the new version to the front so they see the result.

        Combines three mechanisms because Windows is picky about
        cross-process foreground stealing:
          1. ``deiconify()`` in case the window came up minimised.
          2. Brief ``-topmost True`` flicker — the canonical Tk way to
             grab focus across processes; the topmost flag is cleared
             on the next tick so the window doesn't stay always-on-top.
          3. Tk ``focus_force()`` for keyboard focus.

        The old process (in ``apply_update``) called
        ``AllowSetForegroundWindow(-1)`` before exiting, granting us
        the right to do this.
        """
        try:
            self.deiconify()
            self.lift()
            self.attributes("-topmost", True)
            self.after(300, lambda: self.attributes("-topmost", False))
            self.focus_force()
        except Exception:
            pass  # never break the app over a foreground hint

    def _check_last_install(self) -> None:
        """Ask about an update that failed, or else about mixed-up files.

        One after the other: an open question does not stop the window's
        timers, so two checks on timers of their own opened two questions on
        top of each other.
        """
        try:
            asked = self._check_pending_update_marker()
        except Exception:
            logger.exception("The check of the last update failed")
            asked = False
        if not asked:
            self._check_install_consistency()

    def _check_install_consistency(self) -> None:
        """Warn + offer a reinstall if the bundle is internally inconsistent.

        A build stamp bundled at build time should equal the running
        APP_VERSION. When it doesn't, a partial update left the .exe and the
        bundled data files (scripts, src modules, assets) from different
        builds — the exact failure behind the field 'new exe + stale runner'
        report. The version check can't see this because the .exe IS new. A
        direct reinstall (Releases page) replaces every file and fixes it.
        """
        from src.auto_updater import detect_inconsistent_install, APP_VERSION

        stale = detect_inconsistent_install()
        if stale is None:
            return
        logger.error(
            "Inconsistent install: bundled files stamped %s but app is %s",
            stale, APP_VERSION,
        )
        if self._ui_lang == "fi":
            msg = (
                "Asennus on epätäydellinen: osa ohjelman tiedostoista on "
                f"vanhemmasta versiosta ({stale}) kuin sovellus itse "
                f"({APP_VERSION}). Tämä voi aiheuttaa virheitä. Korjaa "
                "asentamalla uusin versio uudelleen.\n\nAvataanko lataussivu?"
            )
            title = "Asennus on epätäydellinen"
        else:
            msg = (
                "Your installation is incomplete: some program files are from "
                f"an older version ({stale}) than the app itself "
                f"({APP_VERSION}). This can cause errors. Reinstalling the "
                "latest version fixes it.\n\nOpen the download page?"
            )
            title = "Installation is incomplete"
        if messagebox.askyesno(title, msg):
            self._on_update_browser_click()

    def _check_pending_update_marker(self) -> bool:
        """If the last update failed, offer a visible-installer fallback.

        True when the user was asked something.

        apply_update() writes a marker before exiting. On next launch we
        compare our version to the expected one — if we're still old,
        the silent install didn't work. Offer to run the downloaded
        installer visibly via os.startfile.
        """
        from src.auto_updater import (
            verify_pending_update, clear_pending_marker, run_installer_visibly,
            clear_update_result, APP_VERSION,
        )
        marker = verify_pending_update(APP_VERSION)
        if marker is None:
            # Clean launch (or the update succeeded): no failed-update recovery
            # is pending, so any leftover downloaded installers are dead weight.
            from src.auto_updater import prune_old_installers
            prune_old_installers()
            return False  # No marker, or update succeeded — nothing to do.

        expected = marker.get("expected_version", "")
        installer_path = Path(marker.get("installer_path", ""))

        if not installer_path.exists():
            # The downloaded installer is gone (manual delete, antivirus, disk
            # cleanup). We can't run it, but don't silently strand the user on a
            # failed update — offer the Releases page for a manual reinstall,
            # then clear the marker either way.
            logger.warning(
                "Pending update v%s: installer file missing (%s)",
                expected, installer_path,
            )
            if self._ui_lang == "fi":
                msg = (
                    f"Aiempi päivitys versioon {expected} ei onnistunut, eikä "
                    "asennustiedosto ole enää saatavilla. Avataanko lataussivu?"
                )
                title = "Päivityksen korjaus"
            else:
                msg = (
                    f"The earlier update to version {expected} did not complete, "
                    "and the installer file is no longer available. Open the "
                    "download page?"
                )
                title = "Update recovery"
            if messagebox.askyesno(title, msg):
                self._on_update_browser_click()
            clear_pending_marker()
            return True

        # Tell the user and offer the visible fallback.
        if self._ui_lang == "fi":
            msg = (
                f"Automaattinen päivitys versioon {expected} epäonnistui. "
                f"Haluatko käynnistää asentajan nyt?\n\n"
                f"Asennustiedosto: {installer_path.name}"
            )
            title = "Päivityksen korjaus"
        else:
            msg = (
                f"The auto-update to version {expected} did not take effect. "
                f"Run the installer now?\n\n"
                f"Installer: {installer_path.name}"
            )
            title = "Update recovery"

        if messagebox.askyesno(title, msg):
            self._append_log(
                f"Käynnistetään näkyvä asennus: {installer_path}"
            )
            try:
                # Drop the failed silent attempt's exit code before handing off
                # to the visible installer — otherwise, once it succeeds and we
                # relaunch at the new version, that stale non-zero code would
                # make verify_pending_update re-offer recovery on a good build.
                clear_update_result()
                run_installer_visibly(installer_path)
                # Must exit so the installer can replace our files.
                self.after(100, lambda: os._exit(0))
            except Exception as exc:
                logger.exception("Visible-installer fallback failed")
                messagebox.showerror(title, str(exc))
                clear_pending_marker()
        else:
            # User declined — clear the marker so we don't nag them again, but
            # log it: the app stays on the old version until a manual reinstall,
            # so this leaves a breadcrumb in the diagnostic file.
            logger.warning(
                "User declined update recovery for v%s; staying on v%s",
                expected, APP_VERSION,
            )
            clear_pending_marker()
        return True

    # ------------------------------------------------------------------
    # Old install / orphan shortcut cleanup
    # ------------------------------------------------------------------

    def _check_for_old_installs(self) -> None:
        """Silent background cleanup of old installs and orphan shortcuts.

        Runs once on startup. Removes stale items automatically and logs
        what was done to the loki panel. Never shows a popup — the user
        should not have to manage leftovers from previous versions.
        """
        def worker() -> None:
            try:
                from src.cleanup import (
                    find_old_installs, find_orphan_shortcuts,
                    remove_old_install, remove_orphan_shortcut,
                )
                old = find_old_installs()
                orphans = find_orphan_shortcuts()
                if not old and not orphans:
                    return

                removed = 0
                for inst in old:
                    ok, msg = remove_old_install(inst)
                    if ok:
                        removed += 1
                        self.after(0, lambda p=inst.path, m=msg:
                                   self._append_log(
                                       self._s("cleanup_install_removed").format(
                                           path=p, note=m)
                                   ))
                for short in orphans:
                    ok, _ = remove_orphan_shortcut(short)
                    if ok:
                        removed += 1
                        self.after(0, lambda p=short.shortcut_path: self._append_log(
                            self._s("cleanup_shortcut_removed").format(name=p.name)
                        ))
            except Exception as exc:
                # Bound now: Python deletes `exc` when this block ends.
                self.after(0, lambda e=exc: self._append_log_warning(
                    self._s("cleanup_failed").format(error=e)
                ))

        threading.Thread(
            target=worker, daemon=True, name="cleanup-scan",
        ).start()

    # ------------------------------------------------------------------
    # Auto-update (periodic check + download + install)
    # ------------------------------------------------------------------

    UPDATE_CHECK_INTERVAL_MS = 5 * 60 * 1000  # 5 minutes

    def _check_update_worker(self) -> None:
        """Background thread: check GitHub for a newer release.

        ALWAYS enqueues exactly one result so the main-thread poller
        (_poll_update_check) can stop re-arming. check_for_update is
        contractually no-raise, but belt-and-suspenders it here: on any
        unexpected error, log it and enqueue a "no update" result, so a
        contract violation can never leave the poll spinning every 500 ms
        with nothing to consume.
        """
        try:
            info = check_for_update(APP_VERSION)
        except Exception:
            logger.debug("Update check raised unexpectedly", exc_info=True)
            info = _no_update(APP_VERSION)
        self._update_queue.put(info)

    def _poll_update_check(self) -> None:
        """Main thread: pick up the result from the update check thread."""
        try:
            info = self._update_queue.get_nowait()
        except queue.Empty:
            # The check thread hasn't returned yet — a GitHub round-trip
            # routinely outlasts the initial 500 ms poll. Re-arm until the
            # result lands; otherwise it sits unread in the queue and the
            # banner never appears until the next periodic check (frozen) or
            # never (dev). Safe from spinning forever: check_for_update never
            # raises and always enqueues exactly one UpdateInfo, so the worker
            # always lands a result within API_TIMEOUT.
            self.after(500, self._poll_update_check)
            return

        if info.available and info.sha256:
            # Only offer an update we can actually install. A release published
            # with no SHA-256 (notes + sidecar both missing) would make the
            # button fail with "No SHA-256 published" — misleading the user.
            # Skip it silently; the next periodic check picks it up once a
            # SHA-256 sidecar is added to the release.
            self._pending_update = info
            self._show_update_banner(info)
        elif (self._pending_update is not None and self._updating is None
                and not info.available and not info.error):
            # The release that was on offer has been withdrawn.
            self._pending_update = None
            self._banner_shows = None
            self._update_banner.grid_remove()

        # Result consumed — schedule the next periodic check (frozen only).
        if getattr(sys, "frozen", False):
            self.after(
                self.UPDATE_CHECK_INTERVAL_MS,
                self._schedule_update_check,
            )

    def _schedule_update_check(self) -> None:
        """Launch a new background update check and poll for results."""
        threading.Thread(
            target=self._check_update_worker, daemon=True,
            name="update-check-periodic",
        ).start()
        self.after(500, self._poll_update_check)

    def _show_update_banner(self, info: UpdateInfo) -> None:
        """Show the update banner with the version and, when the release
        carries notes, an expandable "What's new" section the user can read
        before pressing the button."""
        msg = self._s("update_available").format(version=info.latest_version)
        self._update_label.configure(text=msg)

        # The check repeats every few minutes; leave what is open open.
        notes = extract_whats_new(info.release_notes)
        shown, self._banner_shows = self._banner_shows, (info.latest_version, notes)
        if shown == self._banner_shows:
            self._update_banner.grid()
            return

        if notes:
            # Re-collapse on each new release so a long changelog never springs
            # open unbidden; the user opts in via the toggle.
            self._whatsnew_expanded = False
            self._update_whatsnew_text.configure(text=notes)
            self._update_whatsnew_text.grid_remove()
            self._update_whatsnew_toggle.configure(text=self._whatsnew_toggle_text())
            self._update_whatsnew_toggle.grid()
        else:
            # Clear the text too, not just unmap it — otherwise a previous
            # release's notes linger in the hidden widget and could resurface
            # if anything re-grids it later.
            self._update_whatsnew_toggle.grid_remove()
            self._update_whatsnew_text.configure(text="")
            self._update_whatsnew_text.grid_remove()

        self._update_banner.grid()

    # Note: _on_update_click and the download worker live in
    # src/gui_update_mixin.py. Earlier copies here shadowed the mixin
    # and silently swallowed errors (no messagebox, no expected_version
    # passed through to apply_update). Removed so the mixin's more
    # robust event-queue version is the single source of truth.

    # ------------------------------------------------------------------
    # Voice preview
    # ------------------------------------------------------------------

    def _on_test_voice(self) -> None:
        if self._testing_voice:
            return
        engine = self._current_engine()
        voice = self._current_voice()

        if engine is not None and engine.uses_subprocess:
            # Subprocess engines (Chatterbox) are too slow to synthesize
            # on demand from the voice-test button, but we ship pre-baked
            # Grandmom samples for both supported languages so the button
            # still produces something the user can hear immediately. A
            # reference recording or a voice pack is played itself: that is
            # the voice the conversion copies.
            options = self._voice_options()
            pack = self._selected_voice_pack()
            manual = self._ref_audio_var.get().strip()
            if not manual and pack is not None and pack.sample_path.is_file():
                bundled = str(pack.sample_path)
            elif options["reference_audio"]:
                bundled = options["reference_audio"]
            else:
                bundled = self._bundled_voice_sample(options["language"])
            if bundled is not None:
                if (Path(bundled).suffix.lower() in (".m4a", ".aac")
                        and sys.platform == "win32"):
                    # The app's own player cannot read these; Windows can.
                    os.startfile(bundled)
                else:
                    self._safe_play_sample(bundled)
                return
            messagebox.showinfo(
                self._s("voice_sample_title"),
                self._s("chatterbox_no_sample"),
            )
            return

        if engine is None or voice is None:
            messagebox.showerror(self._s("error"), self._s("select_engine_voice"))
            return

        self._testing_voice = True
        self._test_btn.configure(state="disabled")
        self._status_label_val.configure(text=self._s("synthesizing_sample"))

        threading.Thread(
            target=self._test_voice_worker,
            args=(engine, voice, self._current_rate(), self._voice_options()),
            daemon=True, name="voice-test",
        ).start()

    def _voice_options(self) -> dict[str, Any]:
        """The synthesize() arguments that come from the widgets."""
        engine = self._current_engine()
        manual = self._ref_audio_var.get().strip() or None
        if engine is not None and not engine.supports_voice_cloning:
            manual = None  # the field is hidden for these engines
        return {
            "language": self._current_language(),
            "reference_audio": self._effective_reference_audio(
                self._current_voice(), manual),
            "voice_description": self._voice_desc_var.get() or None,
        }

    def _test_voice_worker(
        self, engine: TTSEngine, voice: Voice, rate: str, options: dict[str, Any],
    ) -> None:
        try:
            lang = options["language"]
            text = _SAMPLE_TEXT.get(lang, _SAMPLE_TEXT["fi"])

            path = _preview_file("sample_")
            with quick_failure():
                engine.synthesize(
                    text, path, voice.id, lang,
                    lambda c, t, m: None,
                    reference_audio=options["reference_audio"],
                    voice_description=options["voice_description"],
                    rate=rate,
                )
            self._safe_play_sample(path)
        except Exception as exc:
            logger.exception("Test voice failed")
            self.after(0, lambda e=exc: self._status_label_val.configure(
                text=self._s("sample_failed").format(error=e)
            ))
        finally:
            self.after(0, lambda: self._test_btn.configure(state="normal"))
            self.after(0, lambda: setattr(self, "_testing_voice", False))

    def _bundled_voice_sample(self, lang: str) -> Optional[str]:
        """Return the path to the bundled Grandmom voice sample for ``lang``.

        Used by the Test-voice button on the Chatterbox engine, where
        on-demand synthesis is too slow to give the user instant feedback.
        Falls back to None if the bundled file isn't present (dev box
        without assets, or a fresh checkout).

        Files (relative to install root):
          assets/voices/grandmom_en_sample.mp3   — English Grandmom
          assets/voices/grandmom_reference.wav   — Finnish Grandmom (reused
                                                    from the voice-clone
                                                    reference; it's a
                                                    clean ~11 s clip)

        Layout in frozen install: same paths under ``_internal/``.
        """
        if lang == "en":
            filename = "grandmom_en_sample.mp3"
        else:
            filename = "grandmom_reference.wav"

        # Same search pattern as _bundled_grandmom_ref in the Chatterbox
        # subprocess: dev layout, then frozen-install _internal layout.
        repo_root = Path(__file__).resolve().parent.parent
        candidates = [
            repo_root / "assets" / "voices" / filename,
            repo_root / "_internal" / "assets" / "voices" / filename,
        ]
        # In a frozen build src/ lives at {app}/_internal/src/; assets sit
        # at {app}/_internal/assets/, so repo_root above already points at
        # _internal/. Cover the legacy {app}/assets/ layout too just in
        # case an older installer left things there.
        if getattr(sys, "frozen", False):
            install_root = Path(sys.executable).parent
            candidates.append(install_root / "assets" / "voices" / filename)
            candidates.append(install_root / "_internal" / "assets" / "voices" / filename)

        for cand in candidates:
            if cand.is_file():
                return str(cand)
        return None

    def _safe_play_sample(self, path: str) -> None:
        def _play() -> None:
            self._status_label_val.configure(text=self._s("sample_saved").format(path=path))
            try:
                _audio_player.get_player().play(path)
                self._refresh_listen_btn_label()
            except Exception as exc:
                logger.debug("failed to play sample %s", path, exc_info=exc)
                self._append_log_error(self._s("playback_failed").format(error=exc))
        self.after(0, _play)

    # ------------------------------------------------------------------
    # Listen (synthesize + play without saving)
    # ------------------------------------------------------------------

    def _find_ffplay(self) -> Optional[str]:
        """Locate ffplay, checking the bundled ffmpeg dir first."""
        path = shutil.which("ffplay")
        if path:
            return path
        # On Windows, also check for ffplay.exe next to ffmpeg.
        ffmpeg_dir = get_ffmpeg_dir()
        if ffmpeg_dir:
            candidate = os.path.join(ffmpeg_dir, "ffplay.exe")
            if os.path.isfile(candidate):
                return candidate
        return None

    def _on_listen_click(self) -> None:
        # If a clip is already playing, the button acts as Stop.
        player = _audio_player.get_player()
        if player.is_playing():
            player.stop()
            self._refresh_listen_btn_label()
            return

        if self._listening or self._synth_running:
            return

        # Priority 1: play the most recent finished MP3 from this session,
        # whichever button produced it (Tee näyte / Make sample, or the
        # full Muunna / Convert run). _last_playable_path is set by both
        # success paths in _drain_event_queue. Falls back to _output_path
        # so re-launching the app still finds the user's last planned
        # output if it still exists on disk.
        candidates = [
            p for p in (self._last_playable_path, self._output_path) if p
        ]
        for candidate in candidates:
            cand_file = Path(candidate)
            if os.path.isfile(cand_file) and cand_file.suffix.lower() == ".mp3":
                self._append_log(self._s("playing_file").format(path=cand_file))
                try:
                    player.play(str(cand_file))
                    self._refresh_listen_btn_label()
                except Exception as exc:
                    self._append_log_error(self._s("playback_failed").format(error=exc))
                return

        # Priority 2: synthesize a short preview from the input text.
        text: Optional[str] = None
        if self._input_mode == "text":
            if self._text_has_placeholder:
                text = ""
            else:
                text = self._text_widget.get("1.0", tk.END).strip()
            if not text:
                messagebox.showerror(self._s("error"), self._s("listen_no_text"))
                return
        else:
            # PDF mode: synthesize first paragraph as preview.
            if not self._pdf_path:
                messagebox.showerror(self._s("error"), self._s("no_pdf"))
                return

        # Validate engine/voice.
        engine_id = self._current_engine_id()
        if not engine_id:
            messagebox.showerror(self._s("error"), self._s("select_tts_engine"))
            return

        engine = self._current_engine()
        if engine is None:
            messagebox.showerror(self._s("error"), self._s("engine_not_found"))
            return

        if engine.uses_subprocess:
            # Subprocess engines (Chatterbox) are too slow for an on-demand
            # preview, and there's no existing MP3 to play. Tell the user
            # to run Muunna first.
            messagebox.showinfo(
                self._s("listen"),
                self._s("listen_convert_first"),
            )
            return
        status = engine.check_status()
        if not status.available:
            messagebox.showerror(
                self._s("error"), f"{engine.display_name}: {status.reason}"
            )
            return
        voice = self._current_voice()
        if voice is None:
            messagebox.showerror(self._s("error"), self._s("select_voice"))
            return

        # Enter listening state.
        self._listening = True
        self._listen_btn.configure(state="disabled", text=self._s("listening"))
        self._convert_btn.configure(state="disabled")
        self._sample_btn.configure(state="disabled")
        self._status_label_val.configure(text=self._s("listening"))

        threading.Thread(
            target=self._listen_worker,
            args=(text, self._pdf_path, engine, voice, self._current_rate(),
                  self._voice_options()),
            daemon=True,
            name="listen",
        ).start()

    def _listen_worker(
        self, text: Optional[str], book_path: Optional[str],
        engine: TTSEngine, voice: Voice, rate: str, options: dict[str, Any],
    ) -> None:
        """Speak the start of *text*, or of the book when *text* is None."""
        import time
        tmp_path: Optional[str] = None
        try:
            if text is None:
                if needs_ocr(book_path):
                    self.after(0, lambda: self._status_label_val.configure(
                        text=self._s("ocr_reading")))
                text = read_opening(
                    book_path, tesseract_lang_for(options["language"]))
                self.after(0, lambda: self._status_label_val.configure(
                    text=self._s("listening")))
            text = text.strip()[:1000]
            if not text:
                raise ValueError(self._s("listen_no_text"))
            info = self._s("preview_info").format(
                engine=engine.display_name, voice=voice.display_name,
                n=len(text))
            self.after(0, lambda: self._append_log(info))

            tmp_path = _preview_file("listen_")
            self._listen_temp_path = tmp_path

            t0 = time.perf_counter()
            self.after(0, lambda: self._append_log(
                self._s("preview_synthesizing")))

            with quick_failure():
                engine.synthesize(
                    text, tmp_path, voice.id, options["language"],
                    lambda c, t, m: None,
                    reference_audio=options["reference_audio"],
                    voice_description=options["voice_description"],
                    rate=rate,
                )

            elapsed = time.perf_counter() - t0
            size_kb = os.path.getsize(tmp_path) / 1024
            self.after(0, lambda: self._append_log_success(
                self._s("preview_ready").format(
                    secs=f"{elapsed:.1f}", kb=f"{size_kb:.0f}")
            ))

            # Play in-process via the shared AudioPlayer singleton.
            try:
                _audio_player.get_player().play(tmp_path)
                self.after(0, self._refresh_listen_btn_label)
            except Exception as exc:
                self.after(0, lambda e=exc: self._append_log_error(
                    self._s("playback_failed").format(error=e)
                ))

        except Exception as exc:
            logger.exception("Preview failed")
            self.after(0, lambda e=exc: self._append_log_error(
                self._s("generic_error").format(error=e)))
            self.after(0, lambda e=exc: self._listen_finished(
                self._s("listen_error").format(error=e)))
        else:
            self.after(0, self._listen_finished)
        finally:
            # Don't delete temp file — the external player still needs it.
            # OS temp cleanup will handle it eventually.
            self._listen_temp_path = None
            self._listen_proc = None

    def _listen_finished(self, status: str = "") -> None:
        self._listening = False
        self._update_action_buttons_state()
        self._listen_btn.configure(state="normal")  # it is the Stop button now
        self._refresh_listen_btn_label()
        if not self._synth_running:
            self._status_label_val.configure(
                text=status or self._s("select_input_prompt"))

    def _is_playing(self) -> bool:
        try:
            return bool(_audio_player.get_player().is_playing())
        except Exception as exc:  # noqa: BLE001 — best-effort UI sync
            logger.debug("is_playing query failed: %s", exc)
            return False

    def _refresh_listen_btn_label(self) -> None:
        """Flip the Preview button between Esikuuntele/Preview and Pys\u00e4yt\u00e4/Stop.

        Polls the AudioPlayer once per ~250ms while playback is active so the
        label reverts to Preview when the clip ends naturally without the user
        clicking Stop.
        """
        playing = self._is_playing()
        if self._listening:
            # Mid-synthesis: keep the "Toistetaan..." label that
            # _on_listen_click set so the user knows we're working.
            return
        target = self._s("stop") if playing else self._s("listen")
        try:
            current = self._listen_btn.cget("text")
        except Exception:  # noqa: BLE001 — widget may be torn down
            return
        if current != target:
            self._listen_btn.configure(text=target)
        if not playing and self._synth_running:
            self._listen_btn.configure(state="disabled")
        elif not playing and current != target:
            self._update_action_buttons_state()  # nothing left to stop
        if playing:
            self._listen_btn.configure(state="normal")
            # Re-poll until playback ends so the label can flip back.
            self.after(250, self._refresh_listen_btn_label)

    def _on_close_request(self) -> None:
        """The window's X: ask first when closing would end something."""
        question = None
        if self._synth_running:
            question = "close_while_converting"
        elif self._engine_install_in_progress():
            question = "close_while_installing"
        if question and not messagebox.askyesno(
            self._s("window_title"), self._s(question)
        ):
            return
        self._save_changed_choices()  # before anything that takes a while
        if self._chatterbox_runner is not None:
            self._chatterbox_runner.cancel()
        if self._engine_install_in_progress():
            self._settings_view.cancel_install()
            # Its thread ends pip, and it ends together with this process.
            self._settings_view.wait_for_install(15)
        self.destroy()

    def destroy(self) -> None:  # type: ignore[override]
        """Tear down the window cleanly to prevent the Tcl notifier thread hang.

        Background: when any tkinter.Tk / CTk window is created, the C extension
        _tkinter.pyd spawns a Win32 Tcl notifier thread.  That thread is invisible
        to Python's threading.enumerate() and is NOT stopped by Tk.destroy().
        On headless Windows (GitHub Actions), Python's shutdown waits for it before
        reaching Py_Finalize() — and the thread never exits because pending Tcl
        ``after`` callbacks (from customtkinter's AppearanceModeTracker.update)
        keep rescheduling themselves on the destroyed window.

        Fix:
        1. Cancel every pending ``after`` callback so the rescheduling loop stops.
        2. Clear AppearanceModeTracker.app_list so update() finds nothing to
           reschedule against and sets update_loop_running = False.
        3. Stop the audio player (existing behaviour).
        4. Call super().destroy() as normal.

        Each step is wrapped individually so a single failure cannot abort the
        rest of teardown.
        """
        # Mark teardown so report_callback_exception stays silent for the
        # transient TclErrors that a closing window naturally produces.
        self._closing = True

        # Step 1 — cancel every after-callback WE scheduled.
        # We use our own tracking set (_scheduled_afters, populated by the
        # overridden after() / after_idle() methods) instead of the previous
        # approach of asking Tcl for all pending IDs and filtering by script
        # name substring.  That substring heuristic was fragile: it relied on
        # "update" appearing in the Tcl script name, which is an implementation
        # detail of AppearanceModeTracker that could change without notice.
        #
        # We deliberately do NOT touch CTk-internal after-IDs (e.g.
        # _windows_set_titlebar_icon).  Those are scheduled directly by CTk
        # internals, not via our overridden after(), so they are absent from
        # _scheduled_afters.  Cancelling them would cause a
        # "_tkinter.TclError: can't delete Tcl command" in super().destroy().
        try:
            # pop() one at a time: the set shrinks with each iteration so no
            # separate .clear() is needed.  after_cancel() (overridden above)
            # also discards from the set, but set.discard is idempotent so
            # the double-discard is harmless.
            while self._scheduled_afters:
                after_id = self._scheduled_afters.pop()
                try:
                    self.after_cancel(after_id)
                except Exception:  # noqa: BLE001 — already fired or invalid
                    pass
        except Exception as exc:  # noqa: BLE001 — Tcl may already be torn down
            logger.debug("after-cancel sweep failed: %s", exc)

        # Step 2 — clear AppearanceModeTracker.app_list so the 30 ms rescheduling
        # loop in customtkinter stops immediately rather than spinning forever on
        # a destroyed window (the root cause of the Tcl notifier thread hang).
        try:
            from customtkinter.windows.widgets.appearance_mode.appearance_mode_tracker import (
                AppearanceModeTracker,
            )
            AppearanceModeTracker.app_list.clear()
            AppearanceModeTracker.update_loop_running = False
        except Exception as exc:  # noqa: BLE001 — future customtkinter version change
            logger.warning(
                "AppearanceModeTracker cleanup failed; check for customtkinter "
                "version change: %s", exc,
            )

        # Step 3 — stop in-process audio so the mixer thread releases resources.
        try:
            _audio_player.get_player().stop()
        except Exception as exc:  # noqa: BLE001 — best-effort cleanup
            logger.debug("audio player stop on destroy failed: %s", exc)

        # Step 4 — hand off to CTk / Tk for the rest of widget teardown.
        super().destroy()

    # ------------------------------------------------------------------
    # Config persistence
    # ------------------------------------------------------------------

    def _apply_loaded_config(self) -> None:
        """Restore persisted preferences to widgets."""
        cfg = self._user_cfg

        # Language. Empty config.language = first run — pick a default
        # based on the system locale so Finnish users get Finnish out
        # of the box and everyone else defaults to English.
        lang_code = cfg.language or app_config._default_language_from_locale()
        for label, code in LANGUAGES.items():
            if code == lang_code:
                self._lang_cb.set(label)
                break
        # Now that the language widget reflects the resolved default,
        # re-filter the engine list so the Moottori dropdown matches
        # (it was first populated inside _build_engine_bar before the
        # config had been applied, and may contain engines for 'fi'
        # when the user's actual default is 'en').
        self._populate_engine_list()

        # Engine: match the persisted id against the dropdown labels so
        # the dot-prefixed label (e.g. "🟢  Edge-TTS") round-trips cleanly.
        for lbl, eid in self._engine_display_to_id.items():
            if eid == cfg.engine_id:
                self._engine_cb.set(lbl)
                break

        self._refresh_voice_list()

        # Voice.
        eng = self._current_engine()
        if eng and cfg.voice_id:
            self._select_voice_id(cfg.voice_id)

        # Save-to folder.
        if cfg.output_dir:
            # os.path, not pathlib: Path.is_dir() raises for a locked drive or
            # a share that is away, and the app would not start.
            if os.path.isdir(cfg.output_dir):
                self._user_out_dir = Path(cfg.output_dir)
            else:
                self._append_log_warning(
                    self._s("output_dir_away").format(folder=cfg.output_dir))

        # Speed.
        for label, val in SPEED_OPTIONS[self._ui_lang].items():
            if val == cfg.speed:
                self._set_speed_label(label)
                break

        # Reference audio + voice description.
        if cfg.reference_audio:
            self._ref_audio_var.set(cfg.reference_audio)
        if cfg.voice_description:
            self._voice_desc_var.set(cfg.voice_description)

        # Input mode tab.
        if cfg.input_mode == "text":
            self._show_tab("text")

        # Output mode.
        for label, val in OUTPUT_MODES[self._ui_lang].items():
            if val == cfg.output_mode:
                self._output_mode_cb.set(label)
                break

        self._chunk_chars_var.set(cfg.chunk_chars)

        # Log panel visibility (visible by default; hide if user previously chose to).
        if not cfg.log_panel_visible:
            self._toggle_log()

        # The planned MP3 name was made before the folder and tab were known.
        self._auto_output_path()

        # Paint the action-row gating now that every input signal
        # (input mode, voice, pdf path) is back to the persisted value.
        self._update_action_buttons_state()

    def _current_rate(self) -> str:
        """The Speed choice as an edge-tts rate string ("+0%", "-25%")."""
        return SPEED_OPTIONS[self._ui_lang].get(self._speed_cb.get(), "+0%")

    def _current_output_mode(self) -> str:
        """"single" or "chapters", from the Output dropdown."""
        return OUTPUT_MODES[self._ui_lang].get(
            self._output_mode_cb.get(), "single"
        )

    def _set_speed_label(self, label: str) -> None:
        """Select a Speed entry. CTkComboBox.set() does nothing while the
        widget is disabled, which it is for engines that ignore speed."""
        state = self._speed_cb.cget("state")
        self._speed_cb.configure(state="readonly")
        self._speed_cb.set(label)
        self._speed_cb.configure(state=state)

    def _choices(self) -> dict[str, Any]:
        """The settings as the window shows them now."""
        voice = self._current_voice()
        choices: dict[str, Any] = {
            "engine_id": self._current_engine_id() or "edge",
            "voice_id": voice.id if voice else "",
            "language": self._current_language(),
            "speed": self._current_rate(),
            "reference_audio": self._ref_audio_var.get(),
            "voice_description": self._voice_desc_var.get(),
            "chunk_chars": self._chunk_chars(),
            "input_mode": self._input_mode,
            "output_mode": self._current_output_mode(),
            "log_panel_visible": self._log_visible,
            "ui_language": self._ui_lang,
        }
        if self._user_out_dir is not None:
            choices["output_dir"] = str(self._user_out_dir)
        return choices

    def _save_current_config(self) -> None:
        """Snapshot current UI state into on-disk config."""
        now = self._choices()
        self._store(now)
        self._saved_choices = now

    def _store(self, values: dict[str, Any]) -> None:
        """Save *values*, and leave every other setting as it is in the file:
        another window or the command line may have changed it."""
        if not app_config.file_problem():
            self._user_cfg = app_config.load()
        for key, value in values.items():
            setattr(self._user_cfg, key, value)
        app_config.save(self._user_cfg)

    def _save_changed_choices(self) -> None:
        """Save what the user has changed since the settings were last saved.

        Only that: a saved voice that is missing just now shows as another
        one, and opening and closing the app must not make it forgotten.
        """
        try:
            now = self._choices()
            changed = {key: value for key, value in now.items()
                       if self._saved_choices.get(key) != value}
            if not changed:
                return
            self._store(changed)
            self._saved_choices = now
        except Exception:  # noqa: BLE001 - closing must always work
            logger.exception("could not save the settings")

    # ------------------------------------------------------------------
    # Conversion dispatch
    # ------------------------------------------------------------------

    def _input_text(self) -> str:
        """What the Text tab holds, "" while it shows the placeholder."""
        if self._text_has_placeholder:
            return ""
        return self._text_widget.get("1.0", tk.END).strip()

    def _ready_to_run(self) -> bool:
        """Check everything a run needs, and say what is missing.

        Shared by Convert and Make sample. Reads no book: that can take
        minutes, and is done off the UI thread.
        """
        def refuse(message: str) -> bool:
            messagebox.showerror(self._s("error"), message)
            return False

        # A conversion against a half-built engine fails and can corrupt the
        # install (pip cannot replace files the conversion has open).
        if self._engine_install_in_progress():
            return refuse(self._s("engine_installing_wait"))
        if self._input_mode == "pdf" and not self._pdf_path:
            return refuse(self._s("no_pdf"))
        if self._input_mode == "text" and not self._input_text():
            return refuse(self._s("no_text"))

        if not self._output_path:
            self._auto_output_path()
        if not self._output_path:
            return refuse(self._s("no_pdf"))
        folder = Path(self._output_path).parent
        if not can_write_to(folder):
            return refuse(self._s("output_dir_read_only").format(folder=folder))

        if not self._current_engine_id():
            return refuse(self._s("select_tts_engine"))
        engine = self._current_engine()
        if engine is None:
            return refuse(self._s("engine_not_found"))
        # Asked of EVERY engine (cheap, path-only), so Chatterbox is refused
        # while its environment is missing or half-built.
        status = engine.check_status()
        if not status.available:
            return refuse(f"{engine.display_name}: {status.reason}")
        # Voice selection only applies to in-process engines.
        if not engine.uses_subprocess and self._current_voice() is None:
            return refuse(self._s("select_voice"))
        reference = self._ref_audio_var.get().strip()
        if (reference and engine.supports_voice_cloning
                and not os.path.isfile(reference)):
            return refuse(self._s("ref_audio_missing").format(path=reference))
        return True

    def _on_sample_click(self) -> None:
        """Generate a short ~30 s sample from the start of the input.

        Lets the user audition the chosen voice/engine before committing
        to a full-book synthesis run that may take an hour or more. The
        sample lands next to the planned full-run MP3 with a ``_sample``
        suffix, so the user can A/B compare across engines without
        polluting their Documents folder.
        """
        from src.sample_helpers import compute_sample_output_path

        if self._synth_running or self._listening:
            return
        if self._refuse_while_updating() or not self._ready_to_run():
            return

        # Persist current selections (engine, voice, etc.) before kicking off.
        self._save_current_config()

        # Mark this run as a sample so _set_running_state shows the
        # right status text and the "done" event announces it correctly.
        self._is_sample_run = True
        # A free name: an earlier sample is wanted for comparison, and a book
        # can be called "..._sample" too.
        self._release_output_name()
        self._sample_output_path, lock = reserve_output_path(
            compute_sample_output_path(self._output_path))
        _audio_player.get_player().release(self._sample_output_path)
        self._set_running_state()
        self._output_lock = lock
        # The engine, voice and language as they are now. Reading a scanned
        # book takes minutes, and the next one can be prepared meanwhile.
        if self._current_engine().uses_subprocess:
            request = self._chatterbox_request(
                text_override="",
                output_basename_override=Path(self._sample_output_path).stem)
            if request is None:
                return
        else:
            request = self._inprocess_request(
                self._current_engine_id(), text_override="",
                output_path_override=self._sample_output_path)
        self._note_reference_audio()
        if self._input_mode == "text":
            self._start_sample(self._input_text(), request)
        else:
            self._read_book_for_sample(request)

    def _read_book_for_sample(self, request: Any) -> None:
        path = self._pdf_path
        lang = tesseract_lang_for(request.language)
        result: dict = {}

        def work() -> None:
            try:
                result["scanned"] = needs_ocr(path)
                result["text"] = parse_book(path, ocr_language=lang).full_text
            except Exception as exc:
                logger.exception("Make sample: could not read the book")
                result["error"] = str(exc)

        def done() -> None:
            if "error" in result:
                self._fail(result["error"])
            else:
                self._start_sample(result["text"], request)

        self._run_off_thread(
            work, done, self._finish_cancelled,
            lambda: self._show_reading(result))

    def _start_sample(self, source_text: str, request: Any) -> None:
        """Speak the start of the text as *request* says. The run state is
        already set."""
        from src.sample_helpers import extract_sample_text

        sample_text = extract_sample_text(source_text)
        if not sample_text:
            self._fail(self._s("no_text"))
            return
        self._append_log(
            f"Sample: {len(sample_text)} chars → {self._sample_output_path}")
        self._status_label_val.configure(text=self._s("making_sample"))
        if isinstance(request, InprocessRequest):
            self._run_inprocess(replace(request, input_text=sample_text))
        else:
            self._run_chatterbox(replace(request, text_override=sample_text))

        self.after(self.POLL_INTERVAL_MS, self._pump_events)

    def _text_length(self) -> int:
        """Characters in what is about to be converted, 0 while unknown."""
        if self._input_mode == "text":
            return len(self._input_text())
        if self._pending_ready_path == self._pdf_path:
            return self._pending_ready_chars or 0
        return 0

    def _note_reference_audio(self) -> None:
        """Say when a reference recording takes the place of the Voice."""
        engine = self._current_engine()
        reference = self._ref_audio_var.get().strip()
        if reference and engine is not None and engine.supports_voice_cloning:
            self._append_log_warning(self._s("ref_audio_used").format(
                name=Path(reference).name))

    def _on_convert_click(self) -> None:
        if self._synth_running or self._listening:
            return
        if self._refuse_while_updating():
            return

        # Reset the sample-run flag — a full Muunna press is never a sample.
        self._is_sample_run = False
        self._sample_output_path = None

        if not self._ready_to_run():
            return
        engine_id = self._current_engine_id()
        engine = self._current_engine()

        # Never overwrite an existing file — if the target already exists
        # (from a previous Muunna press this session, or from an earlier
        # run that auto-picked the same number), bump the filename to the
        # next free variant.
        self._bump_output_path_if_exists()

        # Disk-space sanity check for the output drive. The length of a book
        # comes from the background estimate; until that is ready the check
        # only sees whether the drive is nearly full.
        disk_note = ""
        try:
            from src.system_checks import check_output_disk_space
            per_chapter = (engine.supports_per_chapter
                           and self._current_output_mode() == "chapters")
            ok, free_mb, need_mb = check_output_disk_space(
                self._output_path, self._text_length(), engine_id,
                made_share=self._resume_share,
                longest_chapter=(self._pending_ready_longest
                                 if per_chapter and self._input_mode == "pdf"
                                 else None),
            )
            sizes = {"free": f"{free_mb:.0f}", "need": f"{need_mb:.0f}"}
            if not ok:
                self._append_log_error(self._s("disk_space_log").format(**sizes))
                # A question: finished parts of an earlier try may be on the
                # drive already, and the estimate does not know about them.
                if not messagebox.askyesno(
                        self._s("error"),
                        self._s("disk_space_msg").format(**sizes)):
                    return
                if self._synth_running:
                    return  # the automatic retry started behind the question
            disk_note = self._s("disk_space_ok").format(**sizes)
        except Exception as exc:
            self._append_log_warning(f"Disk check skipped: {exc}")

        # Persist settings before synthesis.
        self._save_current_config()

        # Enter running state.
        self._set_running_state()

        # After _set_running_state, which clears the log.
        if disk_note:
            self._append_log(disk_note)
        self._note_reference_audio()
        if (self._current_output_mode() == "chapters"
                and not engine.supports_per_chapter):
            self._append_log_warning(self._s("per_chapter_unsupported"))

        if engine.uses_subprocess:
            self._start_chatterbox_subprocess()
        else:
            self._start_inprocess_engine(engine_id)

        self.after(self.POLL_INTERVAL_MS, self._pump_events)

    # ------------------------------------------------------------------
    # In-process engine synthesis (Edge-TTS, Piper, VoxCPM2)
    # ------------------------------------------------------------------

    def _start_inprocess_engine(
        self,
        engine_id: str,
        text_override: Optional[str] = None,
        output_path_override: Optional[str] = None,
    ) -> None:
        """Start synthesis in a background thread for registry engines."""
        self._run_inprocess(self._inprocess_request(
            engine_id, text_override, output_path_override))

    def _inprocess_request(
        self,
        engine_id: str,
        text_override: Optional[str] = None,
        output_path_override: Optional[str] = None,
    ) -> InprocessRequest:
        """What the window shows now, as a job for a registry engine.

        Widget state is captured on the main thread and frozen into an
        :class:`InprocessRequest`; the background thread then hands it
        to :func:`run_inprocess_synthesis`, which emits
        ``ProgressEvent``s back through our queue. Tkinter widgets are
        never read off-thread.

        ``text_override`` and ``output_path_override`` let the sample
        flow inject a truncated text snippet and a sibling ``_sample``
        output path without mutating the host's state.
        """
        output_path = output_path_override or self._output_path
        engine = self._current_engine()
        # A sample (text_override) is always one file.
        per_chapter = (
            text_override is None
            and self._current_output_mode() == "chapters"
            and engine is not None and engine.supports_per_chapter
        )
        # Capture input on the main thread (thread-safe).
        if text_override is not None:
            input_mode = "text"
            pdf_path = None
            input_text = text_override
        else:
            input_mode = self._input_mode
            pdf_path = self._pdf_path
            input_text = self._input_text() if input_mode == "text" else None
        voice = self._current_voice()
        voice_id = voice.id if voice else None

        return InprocessRequest(
            engine_id=engine_id,
            input_mode=input_mode,
            output_path=output_path,
            voice_id=voice_id,
            pdf_path=pdf_path,
            input_text=input_text,
            **self._voice_options(),
            rate=self._current_rate(),
            output_mode="per-chapter" if per_chapter else "single",
            pick_folder=per_chapter,
        )

    def _run_inprocess(self, request: InprocessRequest) -> None:
        engine_id, pdf_path = request.engine_id, request.pdf_path
        self._append_log(f"Engine: {engine_id}")
        if not request.pick_folder:  # it is picked when the book is read
            self._append_log(f"Output: {request.output_path}")
        cancelled = self._cancel_flag.is_set

        def speak(ready: InprocessRequest) -> None:
            threading.Thread(
                target=run_inprocess_synthesis,
                args=(ready, self._event_queue.put, cancelled),
                daemon=True, name=f"tts-{engine_id}",
            ).start()

        if request.input_mode != "pdf":
            speak(request)
            return
        # Reading a book with scanned pages takes minutes, and Cancel must not
        # wait for the last page.
        result: dict = {}

        def work() -> None:
            try:
                result["scanned"] = needs_ocr(pdf_path)
                result["book"] = parse_book(
                    pdf_path, ocr_language=tesseract_lang_for(request.language))
            except Exception as exc:
                logger.exception("Convert: could not read the book")
                result["error"] = str(exc)

        def done() -> None:
            if "error" in result:
                self._fail(result["error"])
            else:
                self._status_label_val.configure(text=self._s("converting"))
                speak(replace(request, book=result["book"]))

        self._run_off_thread(work, done, self._finish_cancelled,
                             lambda: self._show_reading(result))

    # Note: _relay_chatterbox_events lives ONLY on SynthMixin. An earlier copy
    # here shadowed it but lacked the try/except crash guard, so a poll_event
    # failure silently killed the relay thread and the UI hung forever in
    # "Converting…". The mixin version has both the crash guard and the final
    # drain; do not re-add a copy here (a test enforces this).

    # ------------------------------------------------------------------
    # Event pump (main thread — processes events from background threads)
    # ------------------------------------------------------------------

    def _pump_events(self) -> None:
        """Poll the event queue and update UI. Reschedules itself while running."""
        while True:
            try:
                ev = self._event_queue.get_nowait()
            except queue.Empty:
                break

            # An event from a run that is no longer the current one. The
            # bridge queues "exit" right after "done", and the "done" branch
            # stops the pump, so that "exit" stayed in the queue and was read
            # as the first event of the NEXT run: the new run was reported
            # dead within a tenth of a second, the auto-retry cleaned up its
            # text file while its runner was still starting (which then died
            # with "text file not found"), and the run after that inherited
            # the same mix-up.
            origin = getattr(ev, "origin", None)
            if origin is not None and origin is not self._chatterbox_runner:
                logger.debug("dropped %r event from a finished run", ev.kind)
                continue

            # Route the line to the right severity color (yellow for
            # WARNING/FutureWarning/DeprecationWarning, red for ERROR /
            # Traceback, green for success markers). _log_line_by_severity
            # wraps _append_log_* with keyword heuristics so subprocess
            # stdout from Chatterbox gets the same treatment as in-process
            # events.
            if ev.raw_line:
                self._log_line_by_severity(ev.raw_line, kind=ev.kind)

            if ev.kind == "setup_loading":
                # Engine import / model load — slow and silent (tens of
                # seconds; minutes on a first-run download). The bar keeps
                # animating (indeterminate); just tell the user why.
                self._status_label_val.configure(text=self._s("loading_engine"))

            elif ev.kind == "gpu_fallback":
                # The GPU has no kernels in the installed torch build; the
                # runner carries on on the CPU. A log line is easy to miss on
                # a 10x slower run, so say it, and how to fix it, in a dialog.
                # after(0) lets the pump keep the progress moving behind it.
                message = self._s("gpu_fallback_msg").format(
                    gpu=ev.gpu_name, cap=ev.gpu_capability, torch=ev.torch_build
                )
                self.after(0, lambda m=message: messagebox.showwarning(
                    self._s("gpu_fallback_title"), m, parent=self
                ))

            elif ev.kind == "setup_cached":
                # The runner counted healthy chunks already on disk and is
                # about to skip them. Seed the bar and the status from that.
                #
                # This event existed in the bridge from the start and nothing
                # consumed it, so a resumed run opened at 0% and counted up
                # from zero — indistinguishable from starting over. A user who
                # had just lost a 14 hour run watched that and concluded the
                # app could not continue.
                #
                # A Continue run says which way it went: "continue" must not
                # be the last word when nothing could be reused.
                resuming, self._resuming = self._resuming, False
                if ev.total_chunks > 0 and ev.total_done > 0:
                    self._progress_to_determinate()
                    self._progress_bar.set(ev.total_done / ev.total_chunks)
                    status = self._s("resuming_count").format(
                        done=ev.total_done, total=ev.total_chunks
                    )
                    self._status_label_val.configure(text=status)
                    if resuming:
                        self._append_log(status)
                elif resuming:
                    self._append_log_warning(self._s("resume_nothing_reused"))

            elif ev.kind == "chunk":
                if ev.total_chunks > 0:
                    # A one-MP3-per-chapter run counts from zero in every
                    # chapter; show the share of the whole book instead.
                    # Such events carry chapter_total but no chunk_total.
                    progress = f"{ev.total_done}/{ev.total_chunks}"
                    if ev.chapter_total > 1 and not ev.chunk_total:
                        progress = f"{ev.chapter_idx + 1}/{ev.chapter_total}"
                        ev = replace(
                            ev,
                            total_done=ev.chapter_idx * 100
                            + round(100 * ev.total_done / ev.total_chunks),
                            total_chunks=ev.chapter_total * 100,
                        )
                    # First real progress — leave the loading animation for a
                    # true percentage bar.
                    self._progress_to_determinate()
                    pct = ev.total_done / ev.total_chunks
                    self._progress_bar.set(pct)
                    self._status_label_val.configure(text=progress)
                    if not self._cancel_requested:
                        self._update_synthesizing_strip(ev)
                    self._record_job_progress(ev.total_done, ev.total_chunks)

            elif ev.kind == "chunk_skipped":
                # The runner gave one chunk up and carries on. Remember it so
                # the success line below is not the last word on this run.
                self._skipped_chunks.append(ev)

            elif ev.kind in ("chapter_done", "full_done"):
                # A file was written — treat this as "done enough" for
                # progress-bar purposes. Chatterbox's final "assembling
                # MP3" phase doesn't produce chunk events, so the bar
                # would otherwise stay stuck at the last chunk count.
                # Only Chatterbox needs its file moved afterwards.
                if self._chatterbox_runner is not None:
                    if ev.kind == "full_done" or ev.chapter_idx >= ev.chapter_total:
                        self._progress_to_determinate()
                        self._progress_bar.set(1.0)
                    self._chatterbox_last_mp3 = ev.output_path
                elif (self._last_playable_path is None
                      or Path(self._last_playable_path).parent
                      != Path(ev.output_path).parent):
                    # First MP3 of a one-per-chapter run: what Listen plays.
                    self._last_playable_path = ev.output_path

            elif ev.kind == "done":
                self._progress_to_determinate()
                # Force the bar to full and flush pending paint events
                # so the user sees 100% when Valmis! appears — not the
                # last partial chunk value left over from progress pulses.
                self._progress_bar.set(1.0)
                self.update_idletasks()
                # If this was Chatterbox, move its output to where the user
                # asked for it. Chatterbox doesn't honor a --output-file path.
                self._finalize_chatterbox_output_if_needed()
                wanted = self._current_run_target()
                if (self._chatterbox_runner is not None and wanted
                        and not os.path.exists(long_path(wanted))):
                    # Never "Saved" for a file that is not there.
                    self._fail(self._s("output_missing").format(
                        folder=self._chatterbox_runner.out_dir))
                    return
                was_sample = self._is_sample_run
                if was_sample:
                    # Sample run: announce the sample path but do NOT
                    # mutate self._output_path — the user's planned full
                    # run target stays as it was so Muunna won't bump.
                    # Prefer the flat sample path set by the finalizer
                    # (Chatterbox reports its nested `00_full.mp3` in
                    # ev.output_path, which we've already relocated).
                    sample_path = wanted or ev.output_path or ""
                    self._status_label_val.configure(
                        text=self._s("sample_run_saved").format(path=sample_path)
                    )
                    if sample_path:
                        self._log_success_summary(sample_path)
                        self._last_playable_path = sample_path
                    self._is_sample_run = False
                    self._sample_output_path = None
                else:
                    self._status_label_val.configure(text=self._s("done"))
                    if ev.output_path and os.path.isdir(ev.output_path):
                        # One MP3 per chapter: _output_path stays the planned
                        # .mp3 name, and _last_playable_path is chapter 1.
                        self._log_success_summary(ev.output_path)
                        self._update_done_strip(ev.output_path)
                    else:
                        saved = ev.output_path or wanted
                        if saved:
                            self._log_success_summary(saved)
                            self._last_playable_path = saved
                        self._update_done_strip(saved)
                self._log_skipped_chunks()
                if self._copy_problem:
                    problem = self._copy_problem
                    self._status_label_val.configure(text=_one_line(problem))
                    self.after(0, lambda: messagebox.showwarning(
                        self._s("error"), problem))
                # Finished for real: nothing left to continue.
                self._record_job_finished("done")
                self._set_idle_state()
                if was_sample:
                    self._set_status_strip("idle")
                    self._refresh_ready_status_strip()
                # One final set(1.0) after idle-state toggles anything
                # that might have reset the widget.
                self._progress_bar.set(1.0)
                self.update_idletasks()
                return  # Stop pumping.

            elif ev.kind == "cancelled":
                self._finish_cancelled()
                return  # Stop pumping.

            elif ev.kind == "error":
                message = ev.raw_line or "Unknown error"
                if origin is not None:
                    # The engine's process says more after this line, often
                    # the real cause. Report the failure when it has ended.
                    # The first one has the reason; Python's own report follows.
                    self._run_error = self._run_error or message
                    continue
                self._fail(message)
                return  # Stop pumping.

            elif ev.kind == "exit":
                # The runner process is gone.
                #
                # A healthy run prints its completion line, which the parser
                # turns into a "done" event, and the branch above returns
                # before this one is ever reached. So arriving here means the
                # subprocess died WITHOUT reporting completion: a crash, a
                # terminate from the shutdown ceiling, or a traceback that did
                # not match the `[error]` prefix the line parser looks for
                # (a Python traceback never does).
                #
                # Before this branch existed the loop fell through to the
                # reschedule below and re-armed itself forever. The bar froze,
                # the status still read "Converting…", Convert stayed greyed
                # out, and no dialog ever appeared — the app looked busy for
                # as long as the user was willing to wait.
                self._handle_runner_exit(ev)
                return  # Stop pumping.

            elif ev.kind not in _IGNORED_EVENT_KINDS:
                # Defensive: a kind added to the bridge but not handled here
                # would otherwise vanish silently, which is exactly how the
                # "exit" hang survived so long. The ignore list has to name
                # every kind the GUI deliberately drops, or the guard fires on
                # every run and a genuinely new kind is lost in the noise.
                logger.debug("unhandled progress event kind: %r", ev.kind)

        # Reschedule if still running.
        if self._synth_running:
            self.after(self.POLL_INTERVAL_MS, self._pump_events)

    def _log_line_by_severity(self, line: str, kind: str = "log") -> None:
        """Append a log line and color-code it based on kind + keywords.

        Called from both the main pump loop and the _handle_event mixin
        method so Chatterbox subprocess stdout gets the same treatment.
        """
        upper = line.upper()
        if (kind == "error"
            or "ERROR:" in upper
            or "TRACEBACK" in upper
            or "\u2718" in line):
            self._append_log_error(line)
        elif ("WARNING" in upper
              or "WARN:" in upper
              or "FUTUREWARNING" in upper
              or "DEPRECATIONWARNING" in upper):
            self._append_log_warning(line)
        elif (
            "\u2714" in line
            or "VALMIS" in upper
            or line.startswith("[done]")
            or _PROGRESS_SUCCESS_RE.search(line) is not None
        ):
            self._append_log_success(line)
        else:
            self._append_log(line)

    def _finalize_chatterbox_output_if_needed(self) -> None:
        """Copy Chatterbox's per-chapter MP3 to the user's target path.

        Chatterbox writes `{out_dir}/{book_stem}/01_Title.mp3` (and
        `00_full.mp3` for multi-chapter books). The user requested a
        single file at the path shown when the run started — copy the
        result there and log the final location. Never `self._output_path`:
        by now that may name the next book, or one finished earlier.

        In sample mode the target is the flat sibling path, so the sample
        lands at `<out_dir>/<base>_sample.mp3`. Its work folder is a
        temporary one, which the plan's cleanup() deletes.
        """
        src = getattr(self, "_chatterbox_last_mp3", "")
        target = self._current_run_target()
        if not src or not target:
            return

        src_path = Path(src)
        dst_path = Path(target)
        if src_path.resolve() == dst_path.resolve():
            return  # Already at target

        if not os.path.exists(src_path):
            self._append_log(f"Chatterbox output not found: {src_path}")
            return

        if os.path.exists(long_path(dst_path)):
            # The name was free when the run started. Somebody used it since.
            dst_path = Path(next_available_numbered_path(str(dst_path)))
            self._run_target = str(dst_path)

        try:
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            _audio_player.get_player().release(dst_path)
            copy_into_place(src_path, dst_path)
            note_delivered(src_path)
            self._append_log(f"Saved: {dst_path}")
            self._chatterbox_last_mp3 = ""
        except OSError as exc:
            # The audiobook is finished; say where it really is, and keep it.
            self._run_target = str(getattr(exc, "saved_as", src_path))
            self._copy_problem = self._s("final_copy_failed").format(
                target=dst_path, path=self._run_target,
                error=exc.strerror or exc)
            self._append_log_warning(self._copy_problem)
            plan = self.__dict__.get("_chatterbox_plan")
            if plan is not None:
                plan.cleanup_dirs.clear()
            return

    # ------------------------------------------------------------------
    # Running/idle state management — inherited from SynthMixin.
    # _set_running_state / _set_idle_state live in gui_synth_mixin.py as
    # the single canonical impl. The mixin version sets _synth_started_at,
    # toggles all the buttons including Open-folder, and clears the
    # chatterbox_runner on idle, so no override is needed here anymore.
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Output folder
    # ------------------------------------------------------------------

    def _open_output_folder(self) -> None:
        # The newest finished file first: a one-MP3-per-chapter run puts its
        # files in a folder of their own.
        folder = next(
            (Path(p).parent for p in (self._last_playable_path, self._output_path)
             if p and os.path.isfile(p)),
            None,
        )
        if folder is None:
            return
        if sys.platform == "win32":
            os.startfile(folder)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            # start_new_session detaches the child from our process group
            # so it (a) survives GUI shutdown and (b) is reaped by init,
            # not left as a zombie hanging off this Python interpreter.
            subprocess.Popen(["open", str(folder)], start_new_session=True)
        else:
            subprocess.Popen(
                ["xdg-open", str(folder)], start_new_session=True
            )

    # ------------------------------------------------------------------
    # Log panel
    # ------------------------------------------------------------------

    def _toggle_log(self) -> None:
        if self._log_visible:
            self._log_frame.grid_remove()
            self._log_toggle_btn.configure(text=self._s("show_log"))
        else:
            self._log_frame.grid()
            self._log_toggle_btn.configure(text=self._s("hide_log"))
        self._log_visible = not self._log_visible

    def _clear_log(self) -> None:
        self._log_text.configure(state="normal")
        self._log_text.delete("1.0", tk.END)
        self._log_text.configure(state="disabled")

    def _append_log(self, line: str) -> None:
        error_log.tee_line(line, "info")
        self._log_text.configure(state="normal")
        self._log_text.insert(tk.END, line + "\n")
        self._log_text.see(tk.END)
        self._log_text.configure(state="disabled")

    def _append_log_styled(self, line: str, severity: str = "info") -> None:
        """Append a log line with a colored/bold tag based on severity.

        severity values:
          success → bold green
          warning → bold amber/yellow (for issues, not failures)
          error   → bold red
          info    → default (no styling)

        Colors come from the Cold Forge palette so the log panel stays
        legible in both light and dark appearance modes. Tk tags don't
        accept (light, dark) tuples, so we pick the index that matches
        the current ``ctk.get_appearance_mode()`` at render time.
        """
        error_log.tee_line(line, severity)
        self._log_text.configure(state="normal")
        start_index = self._log_text.index(tk.END + "-1c")
        self._log_text.insert(tk.END, line + "\n")
        end_index = self._log_text.index(tk.END + "-1c")

        # Pick the palette index (0=light, 1=dark) that matches the
        # current CTk appearance mode. Unknown / "system" → dark, since
        # the app defaults to dark.
        try:
            mode = ctk.get_appearance_mode().lower()
        except Exception:
            mode = "dark"
        idx = 0 if mode == "light" else 1

        mono_family = gui_style.font_log().cget("family")
        bold_font = (mono_family, 12, "bold")
        palette = {
            "success": gui_style.SUCCESS,
            "warning": gui_style.WARNING,
            "error":   gui_style.DANGER,
        }
        if severity in palette:
            color = palette[severity][idx]
            try:
                inner = self._log_text._textbox  # type: ignore[attr-defined]
                inner.tag_configure(
                    f"log_{severity}",
                    foreground=color, font=bold_font,
                )
                inner.tag_add(f"log_{severity}", start_index, end_index)
            except Exception:
                pass  # Fall back to plain text if tag setup fails

        self._log_text.see(tk.END)
        self._log_text.configure(state="disabled")

    def _append_log_success(self, line: str) -> None:
        self._append_log_styled(line, severity="success")

    def _append_log_warning(self, line: str) -> None:
        self._append_log_styled(line, severity="warning")

    def _append_log_error(self, line: str) -> None:
        self._append_log_styled(line, severity="error")

    def _log_skipped_chunks(self) -> None:
        """Say which chunks became silence, right under the success line."""
        skipped = getattr(self, "_skipped_chunks", [])
        if not skipped:
            return
        self._append_log_warning(
            self._s("skipped_chunks_summary").format(n=len(skipped))
        )
        for ev in skipped:
            self._append_log_warning(self._s("skipped_chunk_item").format(
                chapter=ev.chapter_idx, chunk=ev.chunk_idx,
                total=ev.chunk_total, text=ev.text,
            ))
        self._skipped_chunks = []

    def _log_success_summary(self, saved_path: str, elapsed_s: Optional[float] = None) -> None:
        """Write a friendly final summary line to the log after a job finishes."""
        size_note = ""
        size_kb = _output_size_bytes(saved_path) / 1024
        if size_kb > 1024:
            size_note = f" ({size_kb / 1024:.1f} MB)"
        elif size_kb > 0:
            size_note = f" ({size_kb:.0f} KB)"

        time_note = ""
        if elapsed_s is not None and elapsed_s > 0:
            if elapsed_s >= 60:
                time_note = f" \u2014 {int(elapsed_s // 60)}m {int(elapsed_s % 60)}s"
            else:
                time_note = f" \u2014 {elapsed_s:.1f}s"

        if self._ui_lang == "fi":
            msg = f"\u2714 Valmis! Tallennettu: {saved_path}{size_note}{time_note}"
        else:
            msg = f"\u2714 Done! Saved: {saved_path}{size_note}{time_note}"
        self._append_log_success(msg)

    # ------------------------------------------------------------------
    # Error helper
    # ------------------------------------------------------------------

    def report_callback_exception(self, exc, val, tb) -> None:  # noqa: N802
        """Capture exceptions raised inside Tk widget callbacks.

        Tk's default handler prints the traceback to stderr — invisible in a
        frozen windowed .exe, so these crashes used to vanish entirely. Always
        log the full traceback to the diagnostic file. Surface a dialog for a
        genuine unexpected bug (so the user knows to hit Save error log), but
        stay SILENT for the teardown-class ``TclError``s ("application has been
        destroyed" / "invalid command name") and while the window is closing —
        Tk used to print those to stderr and a modal dialog there is pure noise
        (it could pop on a transient close-time fault the user gains nothing
        from seeing).
        """
        import traceback
        logger.error(
            "Unhandled exception in a GUI callback:\n%s",
            "".join(traceback.format_exception(exc, val, tb)),
        )
        if getattr(self, "_closing", False) or isinstance(val, tk.TclError):
            return
        try:
            if not self.winfo_exists():
                return
        except Exception:  # noqa: BLE001 — root may already be torn down
            return
        try:
            messagebox.showerror(self._s("error"), str(val) or exc.__name__)
        except Exception:  # noqa: BLE001 — the error dialog must never re-raise
            pass

    # ------------------------------------------------------------------
    # Continuing an unfinished conversion
    #
    # The runner caches every synthesized chunk as a WAV and skips the
    # healthy ones on a re-run, so a conversion that died at hour 13 is
    # minutes from finishing — but only if it is restarted with the SAME
    # source file and the SAME output directory. Neither was discoverable:
    # a tester lost a 14 hour run and started over with a different file.
    # ------------------------------------------------------------------

    def _describe_job(self) -> Any:
        """What Continue needs to know about the run now starting.

        Read from the widgets when the run starts: with a scanned book it is
        minutes until the engine is up, and the user may have picked another
        book by then.

        Chunk size and voice pack both invalidate the cache, so they have to
        be recorded to be checked on resume. The cache key is the chunk
        INDEX, and the health check only compares duration against character
        count — so re-chunking the same text at a different size still finds
        every old WAV "healthy" and plays the wrong audio for most of the
        book, silently.
        """
        from src import job_state

        pack = self._pack_for_run()
        reference = self._ref_audio_var.get() or None
        return job_state.JobState(
            chunk_chars=self._chunk_chars(),
            voice_pack_path=pack,
            voice_pack_sha256=job_state.folder_sha256(pack),
            input_mode=self._input_mode,
            pdf_path=(str(self._pdf_path)
                      if self._pdf_path and self._input_mode == "pdf" else None),
            text_chars=self._text_length(),
            input_text=(
                self._input_text() or None if self._input_mode == "text" else None
            ),
            language=self._current_language() or "",
            engine_id=self._current_engine_id() or "",
            reference_audio=reference,
            reference_sha256=job_state.file_sha256(reference),
            job_id=uuid.uuid4().hex,
            output_path_hint=self._run_target or self._output_path or None,
            status="running",
            # Carried over so an automatic retry is not mistaken for a first
            # attempt, which would let the app retry forever. A conversion the
            # user starts from Convert gets a budget of its own.
            auto_retries=self._pending_auto_retries if self._resuming else 0,
        )

    def _record_job_start(self) -> None:
        """Remember the running job so a death is recoverable."""
        from src import job_state

        state, self._starting_job = self._starting_job, None
        if state is None:
            state = self._describe_job()
        plan = getattr(self, "_chatterbox_plan", None)
        state.out_dir = str(getattr(plan, "out_dir", "") or "") or None
        self._pending_auto_retries = state.auto_retries
        self._job_state = state
        job_state.start(state)
        self._resume_cache_valid = False  # a new job exists on disk

    def _record_job_progress(self, done: int, total: int) -> None:
        """Keep the saved job's progress roughly current.

        Written every 50 chunks rather than every chunk: the number only has
        to be good enough to tell the user what Continue would skip, and a
        book-length run would otherwise rewrite this file thousands of times.
        """
        from src import job_state

        state = getattr(self, "_job_state", None)
        if state is None or total <= 0:
            return
        state.total_done, state.total_chunks = done, total
        if done % 50 == 0 or done >= total:
            job_state.save(state)

    def _record_job_finished(self, status: str = "done") -> None:
        """Clear the saved job — but ONLY if this run is the one it describes.

        The "done" event fires for every run, including a 20-second sample and
        any Edge/Piper conversion. Clearing unconditionally meant that checking
        the voice with Make sample, right after a 14-hour run died, deleted the
        pointer to its 2229 cached chunks and made the Continue button vanish.
        A run that never recorded a job has no business ending one.
        """
        from src import job_state

        state = getattr(self, "_job_state", None)
        if state is None:
            # Not our job to finish. Leave any saved job alone.
            self._refresh_resume_affordance(reload=True)
            return
        state.status = status
        job_state.save(state)
        job_state.forget(state)
        self._job_state = None
        self._pending_auto_retries = 0
        self._refresh_resume_affordance(reload=True)

    def _refresh_resume_affordance(self, reload: bool = False) -> None:
        """Show or hide Continue based on whether there is anything to continue.

        Safe to call before the widgets exist (startup ordering) and while a
        run is in flight, when the affordance must stay hidden.

        The saved job is CACHED. This runs from _update_action_buttons_state,
        which is bound to <KeyRelease>, so reading the file here meant a stat +
        read + JSON parse + another stat on the Tk main thread for every single
        keystroke in the text box. What the button shows only changes when a
        run starts or ends, so those call sites pass ``reload=True`` and
        everything else uses the cached value.
        """
        from src import job_state

        btn = getattr(self, "_continue_btn", None)
        hint = getattr(self, "_resume_hint", None)
        if btn is None or hint is None:
            return
        if getattr(self, "_synth_running", False):
            btn.grid_remove()
            hint.grid_remove()
            return

        if reload or not getattr(self, "_resume_cache_valid", False):
            self._resume_cache = job_state.load_resumable()
            self._resume_cache_valid = True
        state = self._resume_cache
        if state is None:
            btn.grid_remove()
            hint.grid_remove()
            return

        name = (Path(state.pdf_path).name
                if state.input_mode == "pdf" and state.pdf_path
                else self._s("tab_text"))
        if state.total_chunks > 0:
            text = self._s("resume_available").format(
                name=name, done=state.total_done, total=state.total_chunks
            )
        else:
            text = self._s("resume_available_nocount").format(name=name)
        if state.auto_retries:
            text = f"{text}  ({self._s('resume_auto_failed')})"

        btn.configure(text=self._s("continue_btn"))
        btn.grid()
        hint.configure(text=text)
        hint.grid()

    def _why_not_continue(self, state: Any) -> str:
        """Why the unfinished job cannot be continued now, "" when it can.

        A different voice would append chunks in one voice to a cache full
        of another, a book that changes narrator partway through. Chunk size
        changes where the text is cut, so every cached WAV would be reused
        for different words. Refuse rather than make either: nobody notices
        until they are listening to it.
        """
        problem = self._what_is_missing(state)
        if problem:
            return problem
        current_lang = self._current_language() or ""
        if state.language and current_lang and current_lang != state.language:
            return self._s("resume_language_changed").format(saved=state.language)
        pack = self._selected_voice_pack()
        current_pack = str(pack.root) if pack is not None else None
        if state.engine_id and state.engine_id != self._current_engine_id():
            return self._s("resume_voice_changed")
        if not state.reference_audio and (
                (state.voice_pack_path or None) != current_pack):
            return self._s("resume_voice_changed")
        return ""

    def _what_is_missing(self, state: Any) -> str:
        """What the unfinished job needs and can no longer have, "" if nothing."""
        from src import job_state

        if state.input_mode == "pdf" and (
            not state.pdf_path or not os.path.isfile(state.pdf_path)
        ):
            return self._s("resume_source_missing").format(path=state.pdf_path)
        if not self._part_length_allowed(state):
            return self._s("resume_must_restart").format(saved=state.chunk_chars)
        # The reference recording is the voice, so it is restored rather than
        # compared: the user may have cleared or replaced the field since.
        if state.reference_audio:
            current_sha = job_state.file_sha256(state.reference_audio)
            if not current_sha:
                return self._s("resume_reference_missing").format(
                    path=state.reference_audio)
            if state.reference_sha256 and current_sha != state.reference_sha256:
                return self._s("resume_reference_changed").format(
                    path=state.reference_audio)
        if state.voice_pack_sha256 and os.path.isdir(state.voice_pack_path):
            if (job_state.folder_sha256(state.voice_pack_path)
                    != state.voice_pack_sha256):
                return self._s("resume_pack_changed").format(
                    name=Path(state.voice_pack_path).name)
        return ""

    @staticmethod
    def _part_length_allowed(state: Any) -> bool:
        """Versions up to 3.24 allowed up to 1000 characters. The engine would
        cut the text again and find none of the old parts."""
        return not state.chunk_chars or (
            MIN_CHUNK_CHARS <= state.chunk_chars <= MAX_CHUNK_CHARS)

    def _on_continue_click(self) -> None:
        """Restore the unfinished job and run it again.

        Deliberately re-runs rather than doing anything clever: the runner's
        chunk cache makes a re-run a resume, provided the arguments match.
        """
        from src import job_state

        # Everything below rewrites the settings a running conversion uses. What
        # would stop Convert must stop here, before anything is changed.
        if self._synth_running or self._listening:
            return
        if self._refuse_while_updating():
            return
        if self._engine_install_in_progress():
            messagebox.showerror(
                self._s("error"), self._s("engine_installing_wait"))
            return

        # The job on the button, read again. Not load_resumable(): one whose
        # source file has since been moved or deleted still needs to produce
        # an explanation rather than a button that does nothing when clicked.
        shown = self._resume_cache if self._resume_cache_valid else None
        state = job_state.load_job(shown.job_id) if shown else job_state.load()
        if state is None:
            self._refresh_resume_affordance(reload=True)
            return
        if job_state.runs_elsewhere(state):
            messagebox.showinfo(
                self._s("continue_btn"), self._s("resume_in_other_window"))
            self._refresh_resume_affordance(reload=True)
            return

        # Check first, touch the widgets after: a refused Continue must leave
        # the window as it was.
        problem = self._why_not_continue(state)
        target, out_dir = self._where_to_continue(state)
        if not problem and target is None:
            problem = self._s("resume_folder_missing").format(
                folder=Path(state.output_path_hint).parent)
        if problem:
            messagebox.showerror(self._s("error"), problem)
            deleted = (
                state.input_mode == "pdf"
                and not os.path.isfile(state.pdf_path or "")
                # On a drive that is only away the job can wait.
                and os.path.isdir(os.path.dirname(state.pdf_path or ".")))
            if deleted or not self._part_length_allowed(state):
                job_state.forget(state)
            self._refresh_resume_affordance(reload=True)
            return
        if state.input_mode == "text":
            typed = self._input_text()
            if typed and typed != (state.input_text or "").strip() and (
                not messagebox.askyesno(
                    self._s("continue_btn"), self._s("resume_replace_text"))
            ):
                return

        # `_input_mode` is a property reading the active tab, so Continue would
        # otherwise run against whichever tab happened to be selected —
        # converting the text box when the saved job was a PDF, or vice versa.
        # Select the tab the job was started from before anything reads it.
        self._show_tab(state.input_mode)

        if state.input_mode == "text":
            # Restore the text itself: after an app restart the widget holds
            # the placeholder, and Convert would refuse with "no text".
            if state.input_text:
                self._text_widget.delete("1.0", tk.END)
                self._text_widget.insert("1.0", state.input_text)
                self._text_has_placeholder = False
                self._text_widget.configure(text_color=("black", "white"))
        else:
            # Same widget updates the file browser performs, minus
            # _auto_output_path: the saved output path is restored below.
            self._pdf_path = state.pdf_path
            self._pdf_entry.configure(state="normal")
            self._pdf_entry.delete(0, tk.END)
            self._pdf_entry.insert(0, state.pdf_path)
            self._pdf_entry.configure(state="disabled")
            if self._pending_ready_path != state.pdf_path:
                self._start_ready_estimate(state.pdf_path)
                self._pending_ready_chars = state.text_chars or None
        # The job's own values, for this run only. The user may have chosen
        # others for the next book.
        chosen = self._ref_audio_var.get(), self._chunk_chars()
        self._ref_audio_var.set(state.reference_audio or "")
        if state.chunk_chars:
            self._chunk_chars_var.set(state.chunk_chars)

        # Restore the output path into the widget the unified app uses.
        if target:
            self._output_path = target
            self._out_entry.configure(state="normal")
            self._out_entry.delete(0, tk.END)
            self._out_entry.insert(0, target)
            self._out_entry.configure(state="disabled")

        # Carry the retry count forward so a manual Continue of an
        # already-auto-retried job does not reset the budget.
        self._pending_auto_retries = state.auto_retries
        self._append_log(self._s("resume_started"))
        # Read back when the runner reports how many chunks it found.
        self._resuming = True
        # The finished chunks are where the job put them, which is not
        # always next to the MP3. Anywhere else the run starts from zero.
        self._resume_out_dir = out_dir
        self._resume_share = state.progress_fraction()
        self._resume_pack = state.voice_pack_path
        try:
            self._on_convert_click()
        finally:
            self._ref_audio_var.set(chosen[0])
            self._chunk_chars_var.set(chosen[1])
            self._save_changed_choices()
        self._resume_pack = None
        self._resume_out_dir = None
        self._resume_share = 0.0
        if not self._synth_running:
            # Convert stopped before starting a run (a missing file, a
            # setting to fix): a later plain Convert is not a Continue.
            self._resuming = False

    def _where_to_continue(self, state: Any) -> tuple[Optional[str], Optional[str]]:
        """The MP3 to make, and the folder with the job's finished parts.

        Where the job was. When the Save to folder is gone, for example a USB
        stick with another drive letter: the folder with the finished parts if
        it is still there, or else the one that the user has picked since, when
        the parts are in it. ``(None, None)`` otherwise: starting from zero
        somewhere else would also forget the parts on the stick.
        """
        saved = state.output_path_hint
        if not saved or os.path.isdir(os.path.dirname(saved)):
            return saved or self._output_path or "", state.out_dir
        picked = str(self._user_out_dir or "")
        if state.out_dir and os.path.isdir(state.out_dir):
            folder = picked if os.path.isdir(picked) else state.out_dir
            return os.path.join(folder, os.path.basename(saved)), state.out_dir
        if _has_parts_of(picked, state.pdf_path, state.input_text or ""):
            return os.path.join(picked, os.path.basename(saved)), picked
        return None, None

    def _auto_retry_or_offer_continue(self) -> bool:
        """Silently resume once; afterwards leave it to the user.

        Returns True when a retry was started, in which case the caller must
        not also report a failure.
        """
        from src import job_state

        # Only a job this run recorded. A crashed sample has none, and falling
        # back to the saved file would start a whole book nobody asked for.
        state = self._job_state
        if state is None:
            return False
        state.status = "failed"
        job_state.save(state)

        if not state.may_auto_retry():
            self._refresh_resume_affordance(reload=True)
            return False

        # Return to idle FIRST. _on_convert_click refuses to start while
        # _synth_running is set, and nothing else clears it on this path: the
        # exit branch returns straight out of the pump without reaching the
        # "done" handler that normally calls _set_idle_state. Scheduling the
        # retry without this left the app wedged forever — status stuck on
        # "retrying", Convert greyed out, pump dead, no way out but to kill it.
        # Strictly worse than the hang this whole branch was written to fix.
        self._resume_cache_valid = False
        self._set_idle_state()

        message = self._s("resume_auto_retrying").format(
            n=state.auto_retries + 1)
        self._append_log(message)
        self._status_label_val.configure(text=message)
        # Off the event-pump call stack: this starts a new subprocess, which
        # must not happen inside the pump still unwinding the previous one.
        self.after(1500, lambda: self._auto_retry(state.job_id))
        return True

    def _auto_retry(self, job_id: str) -> None:
        """Run the scheduled retry, unless the user started something else.

        The run is made from the saved job, not from what the window shows:
        during a long conversion the user may already have picked the next
        book, or another voice for it.
        """
        from src import job_state

        state = job_state.load_job(job_id)
        if self._synth_running or self._updating is not None or state is None:
            logger.info("Automatic retry dropped: something else was started")
            self._refresh_resume_affordance(reload=True)
            return
        if self._listening:
            self.after(2000, lambda: self._auto_retry(job_id))
            return
        problem = self._why_no_retry(state)
        if problem:
            # Nobody may be there to answer a dialog. The retry stays unused.
            message = self._s("resume_retry_refused").format(reason=problem)
            self._append_log_warning(message)
            self._status_label_val.configure(text=message)
            self._refresh_resume_affordance(reload=True)
            return

        self._is_sample_run = False
        self._sample_output_path = None
        self._release_output_name()
        target, lock = reserve_output_path(state.output_path_hint)
        state.output_path_hint = target
        state.auto_retries += 1
        state.status = "running"
        self._set_running_state()
        self._output_lock = lock
        self._run_target = target
        self._run_name = Path(state.pdf_path).name if state.pdf_path else ""
        self._resuming = True
        self._append_log(self._s("resume_started"))
        self._start_chatterbox_subprocess(job=state)
        self.after(self.POLL_INTERVAL_MS, self._pump_events)

    def _why_no_retry(self, state: Any) -> str:
        """Why the saved job cannot run by itself now, "" when it can."""
        from src.system_checks import check_output_disk_space
        from src.tts_base import get_engine

        if self._engine_install_in_progress():
            return self._s("engine_installing_wait")
        engine_id = state.engine_id or "chatterbox_grandmom"
        engine = get_engine(engine_id)
        if engine is None:
            return self._s("engine_not_found")
        status = engine.check_status()
        if not status.available:
            return f"{engine.display_name}: {status.reason}"
        problem = self._what_is_missing(state)
        if problem:
            return problem
        if state.voice_pack_path and not os.path.isdir(state.voice_pack_path):
            return self._s("resume_pack_missing").format(
                path=state.voice_pack_path)
        folder = os.path.dirname(state.output_path_hint or "")
        if not os.path.isdir(folder) or not can_write_to(folder):
            return self._s("output_dir_read_only").format(folder=folder)
        ok, free_mb, need_mb = check_output_disk_space(
            state.output_path_hint, state.text_chars, engine_id,
            made_share=state.progress_fraction())
        if not ok:
            return self._s("disk_space_log").format(
                free=f"{free_mb:.0f}", need=f"{need_mb:.0f}")
        return ""

    def _handle_runner_exit(self, ev) -> None:
        """Turn a runner subprocess death into a visible failure.

        Reached only when the runner exited without printing its completion
        line. ``returncode`` is informative but not sufficient on its own: a
        run terminated by the bridge's shutdown escalation can still report 0
        on Windows, so the ABSENCE of the done event is what decides this is a
        failure, not the code.
        """
        from src import job_state

        rc = getattr(ev, "returncode", None)
        logger.error("Runner exited without completing (returncode=%r)", rc)

        # A cancelled run also exits without a completion line, so it arrives
        # here looking exactly like a crash. Without this check the app would
        # report the user's own Cancel as a failure and then silently relaunch
        # the 14-hour conversion they had just stopped.
        if getattr(self, "_cancel_requested", False):
            self._finish_cancelled()
            return

        # The last stdout lines are the only description of the failure the
        # user has: a Python traceback does not match the `[error]` prefix the
        # line parser looks for, so it arrives here as ordinary log lines.
        tail: list[str] = []
        runner = getattr(self, "_chatterbox_runner", None)
        if runner is not None:
            try:
                tail = [ln for ln in runner.tail_lines(200) if ln.strip()]
            except Exception:
                logger.debug("tail_lines failed", exc_info=True)

        # The engine named a reason. Trying the same again would only hide it.
        if self._run_error:
            if self._job_state is not None:
                self._job_state.status = "failed"
                job_state.save(self._job_state)
                self._resume_cache_valid = False
            rest = [ln for ln in tail[-6:] if ln != self._run_error]
            self._fail("\n\n".join(
                filter(None, [self._run_error, "\n".join(rest)])), tail)
            return

        # One silent resume before bothering the user. Returns True when a
        # retry is under way, in which case reporting a failure now would
        # contradict the retry the user can see starting.
        try:
            if self._auto_retry_or_offer_continue():
                return
        except Exception:
            logger.exception("auto-retry decision failed; reporting the failure")

        detail = "\n".join(tail[-6:]) if tail else ""
        message = self._s("runner_died").format(rc=rc if rc is not None else "?")
        if detail:
            message = f"{message}\n\n{detail}"
        self._fail(message, tail)

    def _finish_cancelled(self) -> None:
        self._record_job_finished("cancelled")
        self._set_idle_state()
        self._set_status_strip("idle")
        self._status_label_val.configure(text=self._s("cancelled"))

    def _fail(self, message: str, output: Sequence[str] = ()) -> None:
        """End the run and show *message*. *output* is what the engine's
        process printed last; it may name a broken install."""
        logger.error("Run failed: %s", message)
        failed_engine = (
            "chatterbox_grandmom" if self._chatterbox_runner is not None
            else self._current_engine_id()
        )
        self._set_idle_state()
        self._status_label_val.configure(text=_one_line(message))
        # Revert the sticky strip: no green "done", no lingering progress.
        if hasattr(self, "_status_strip_frame"):
            self._set_status_strip("idle")
        # A broken/drifted engine venv (the "Could not import module
        # 'LlamaModel'" failure) is recoverable in one click: offer to open
        # Install engines, which re-pins the venv. Defensive — if anything in
        # the offer path misbehaves, fall through to the plain error dialog so
        # the failure is never swallowed.
        if is_engine_load_failure("\n".join([message, *output])):
            try:
                if messagebox.askyesno(
                    self._s("engine_repair_title"),
                    f"{message}\n\n{self._s('engine_repair_prompt')}",
                ):
                    self._open_engine_manager()
                    # Don't dead-end on the engine panel (which used to show
                    # only Uninstall): kick off the force-reinstall repair
                    # right away, targeting the engine that actually failed.
                    # is_engine_load_failure() matches on the message, not the
                    # engine, so fall back to Chatterbox — the only engine that
                    # drifts this way today — when the selection is unknown.
                    self._settings_view.start_repair(
                        failed_engine or "chatterbox_grandmom"
                    )
                return
            except Exception:
                logger.debug("engine-repair offer failed; showing plain error",
                             exc_info=True)
        messagebox.showerror(self._s("error"), message)

    def _request_cancel(self) -> None:  # type: ignore[override]
        """Override mixin's cancel to also hide the status strip."""
        super()._request_cancel()
        if hasattr(self, "_status_strip_frame"):
            self._set_status_strip("idle")

    def _current_run_target(self) -> Optional[str]:
        """The file the run in progress makes."""
        return self._run_target or (
            self._sample_output_path if self._is_sample_run
            else self._output_path
        )

    def _set_running_state(self) -> None:  # type: ignore[override]
        super()._set_running_state()
        self._eta_start = self._eta_last = None
        self._copy_problem = ""
        self._run_target = None
        self._run_target = self._current_run_target()
        self._run_name = (
            Path(self._pdf_path).name
            if self._input_mode == "pdf" and self._pdf_path else ""
        )
        try:
            if _audio_player.get_player().is_playing():
                self._listen_btn.configure(state="normal")  # keep Stop usable
                self._refresh_listen_btn_label()
        except Exception as exc:  # noqa: BLE001 — best-effort UI sync
            logger.debug("is_playing query failed: %s", exc)
        self._refresh_resume_affordance()  # nothing to continue during a run

    def _set_idle_state(self) -> None:  # type: ignore[override]
        """Override mixin's idle transition to re-paint progressive-disclosure
        state. The mixin force-enables Open folder unconditionally; we need
        to reassert that Open folder / Preview are only live when an output
        actually exists, and Convert / Make sample only when input + voice
        are configured. Runs once per run-end."""
        super()._set_idle_state()
        from src import job_state
        job_state.release_all()
        self._release_output_name()
        self._run_target = None
        self._starting_job = None
        self._resuming = False
        self._update_action_buttons_state()


# ---------------------------------------------------------------------------
# Self-test (for CI / frozen-exe verification)
# ---------------------------------------------------------------------------


def assert_true(condition: bool, msg: str = "") -> None:
    """Raise AssertionError if *condition* is falsy."""
    if not condition:
        raise AssertionError(msg or "assertion failed")


def self_test() -> int:
    """Headless sanity check: construct + destroy the window, verify core functionality."""
    errors: list[str] = []

    def check(label: str, fn) -> None:  # noqa: ANN001
        try:
            fn()
            print(f"[self-test] \u2713 {label}", flush=True)
        except Exception as exc:
            errors.append(f"{label}: {exc!r}")
            print(f"[self-test] \u2717 {label}: {exc!r}", flush=True)

    try:
        # -- Engine registry --------------------------------------------------
        engines = list_engines()
        print(
            f"[self-test] engines registered: {[e.id for e in engines]}",
            flush=True,
        )

        for engine in engines:
            check(
                f"engine '{engine.id}' status",
                lambda e=engine: e.check_status(),
            )

        # -- Module imports ----------------------------------------------------
        check("pdf_parser import", lambda: __import__("src.pdf_parser"))
        check("tts_engine import", lambda: __import__("src.tts_engine"))

        # -- App creation ------------------------------------------------------
        app = UnifiedApp()
        app.update_idletasks()
        print(f"[self-test] window title={app.title()!r}", flush=True)

        # -- Engine dropdown ---------------------------------------------------
        values = list(app._engine_cb.cget("values"))
        check(
            "engine dropdown populated",
            lambda: assert_true(len(values) >= 1, f"got {len(values)} engines"),
        )
        print(f"[self-test] engine dropdown: {values}", flush=True)

        # -- Settings widgets --------------------------------------------------
        check("language combobox", lambda: app._lang_cb.cget("values"))
        check("speed combobox", lambda: app._speed_cb.cget("values"))
        check("voice combobox", lambda: app._voice_cb.cget("values"))

        # -- Input tabs --------------------------------------------------------
        check(
            "input tabs exist",
            lambda: assert_true(
                hasattr(app, "_input_nb"), "missing _input_nb tabview"
            ),
        )
        tab_names = list(app._tab_name_map.keys())
        check(
            "input tabs switchable",
            lambda: [app._input_nb.set(t) for t in tab_names],
        )
        print(f"[self-test] input tabs: {tab_names}", flush=True)

        # -- Text widget -------------------------------------------------------
        check(
            "text widget input",
            lambda: (
                app._text_widget.delete("1.0", "end"),
                app._text_widget.insert("1.0", "Self-test input"),
            ),
        )

        # -- Config load/save --------------------------------------------------
        from src import app_config

        check("config load", lambda: app_config.load())
        cfg = app_config.load()
        check("config save", lambda: app_config.save(cfg))

        # -- Cleanup -----------------------------------------------------------
        app.destroy()

        if errors:
            print(f"\n[self-test] FAILED \u2014 {len(errors)} error(s):", flush=True)
            for e in errors:
                print(f"  \u2022 {e}", flush=True)
            return 1

        print("[self-test] ALL CHECKS PASSED", flush=True)
        return 0

    except Exception as exc:
        print(f"[self-test] FATAL: {exc!r}", flush=True, file=sys.stderr)
        return 1


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run() -> None:
    """Launch the unified GUI application."""
    app = UnifiedApp()
    app.mainloop()


def main(argv: Optional[list[str]] = None) -> int:
    argv = list(argv if argv is not None else sys.argv[1:])
    if "--self-test" in argv:
        return self_test()
    run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
