"""Tells whoever follows the server that something it shows has changed."""

import time

# Counts the catalog's changes. It starts at the clock, so a restart never gives a number twice.
revision = int(time.time() * 1000)


def changed(name: str) -> None:
    """`name` is the part: "player", "downloads" or "catalog"."""
    global revision
    if name == "catalog":
        revision += 1
