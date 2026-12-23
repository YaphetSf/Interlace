"""What the lock has to bring along."""

import importlib.util
from pathlib import Path

import certifi


def test_the_authority_whose_keys_were_stolen_is_not_trusted():
    assert "emSign ECC Root CA - G3" not in Path(certifi.where()).read_text()


def test_yt_dlp_can_solve_youtubes_scripts():
    assert importlib.util.find_spec("yt_dlp_ejs") is not None
