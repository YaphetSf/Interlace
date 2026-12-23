"""What the TV plays after a file."""

from dataclasses import dataclass
from itertools import takewhile
from pathlib import Path

import bookmarks
import library
from store import database


@dataclass(frozen=True)
class Playlist:
    # The file itself, as the catalog has it.
    file: dict
    # The paths that follow it, and the first of them as the phones are told.
    after: list[str]
    next: dict | None


def of(video: Path) -> Playlist | None:
    """A file is followed by the title's later ones, in the catalog's order, up to the first that is still arriving;
    extras neither follow nor are followed. None for a file the catalog leaves out."""
    try:
        title = library.scan_title(bookmarks.title_id(video))
    except library.NotFound:
        return None
    files = title["files"]
    index = next((index for index, file in enumerate(files) if file["path"] == str(video)), None)
    if index is None:
        return None
    later = [] if _extra(files[index]) else [file for file in files[index + 1 :] if not _extra(file)]
    following = list(takewhile(lambda file: file.get("download") is None, later))
    return Playlist(files[index], [file["path"] for file in following], _named(title, following[0]) if following else None)


def _extra(file: dict) -> bool:
    return file.get("extra", file["episode"] is None)


def _named(title: dict, file: dict) -> dict:
    with database() as db:
        match = db.execute(
            "SELECT tmdb_id, title FROM matches WHERE title_id = ? AND tmdb_id IS NOT NULL", (title["id"],)
        ).fetchone()
        names = match and db.execute(
            "SELECT title FROM episodes WHERE tmdb_id = ? AND season = ? AND episode BETWEEN ? AND ? "
            "AND title IS NOT NULL ORDER BY episode",
            (match["tmdb_id"], file["season"], file["episode"], file["lastEpisode"] or file["episode"]),
        ).fetchall()
    return {
        "path": file["path"],
        "title": match["title"] if match else title["title"],
        "season": file["season"],
        "episode": file["episode"],
        "episodeTitle": " / ".join(dict.fromkeys(row["title"] for row in names or [])) or None,
    }
