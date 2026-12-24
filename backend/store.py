"""The database under DATA_DIR: what TMDB and ffprobe said about the titles, how each came to its Chinese subtitle, and
each person's own records.

Titles, matches, media and Chinese subtitles belong to the house; the rest is kept by person, whose id is the name of
their device key.
"""

import sqlite3
import threading
from contextlib import closing, contextmanager
from pathlib import Path

import config

_schema_lock = threading.Lock()
# The databases whose tables have been seen to.
_prepared: set[Path] = set()

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS matches (
        title_id TEXT PRIMARY KEY, tmdb_id INTEGER, title TEXT, year INTEGER,
        overview TEXT, poster_path TEXT, backdrop_path TEXT, looked_up REAL NOT NULL, metadata TEXT,
        manual INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS candidates (
        title_id TEXT, tmdb_id INTEGER, poster_path TEXT, PRIMARY KEY (title_id, tmdb_id)
    )""",
    # When TMDB was last asked about a season.
    """CREATE TABLE IF NOT EXISTS seasons (
        tmdb_id INTEGER, season INTEGER, fetched REAL, PRIMARY KEY (tmdb_id, season)
    )""",
    """CREATE TABLE IF NOT EXISTS episodes (
        tmdb_id INTEGER, season INTEGER, episode INTEGER, title TEXT,
        overview TEXT, air_date TEXT, runtime INTEGER, still_path TEXT,
        PRIMARY KEY (tmdb_id, season, episode)
    )""",
    """CREATE TABLE IF NOT EXISTS media (
        path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, metadata TEXT
    )""",
    # What came of looking for a video's Chinese subtitle: the one made here, with where it is from, who made it, since
    # when it is there and its file's `mtime_ns` as it was written; which of the film's own was looked into, a track by
    # its index or a file by its path and time; why there is none; and when it was tried last and how often in vain.
    # `refused` are the sources whose subtitle was deleted.
    """CREATE TABLE IF NOT EXISTS chinese (
        path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, source TEXT, maker TEXT, subtitle TEXT,
        written INTEGER, made INTEGER, own TEXT, error TEXT, tried REAL, tries INTEGER NOT NULL DEFAULT 0,
        refused TEXT NOT NULL DEFAULT ''
    )""",
    # Whether a subtitle file is in Chinese, and whether another language is in it as well.
    """CREATE TABLE IF NOT EXISTS subtitle_files (
        path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, chinese INTEGER NOT NULL,
        bilingual INTEGER NOT NULL
    )""",
    # `sitting` is the one that moved the bookmark last, none when it was not by watching.
    """CREATE TABLE IF NOT EXISTS progress (
        person TEXT, path TEXT, position REAL NOT NULL, duration REAL NOT NULL, updated INTEGER NOT NULL,
        sitting TEXT, PRIMARY KEY (person, path)
    )""",
    """CREATE TABLE IF NOT EXISTS subtitle_choices (
        person TEXT, path TEXT, title_id TEXT NOT NULL, choice TEXT NOT NULL, updated INTEGER NOT NULL,
        PRIMARY KEY (person, path)
    )""",
    # The titles that are a person's, and since when.
    """CREATE TABLE IF NOT EXISTS shelf (
        person TEXT, title_id TEXT, added INTEGER NOT NULL, PRIMARY KEY (person, title_id)
    )""",
    # Titles whose files are gone, for each person who had finished them.
    """CREATE TABLE IF NOT EXISTS watched (
        person TEXT, title_id TEXT, kind TEXT NOT NULL, added INTEGER NOT NULL, watched INTEGER NOT NULL,
        PRIMARY KEY (person, title_id)
    )""",
    # Who was watching a title when a person last did, on the TV and on a device.
    """CREATE TABLE IF NOT EXISTS company (
        person TEXT, title_id TEXT, screen TEXT, people TEXT NOT NULL, PRIMARY KEY (person, title_id, screen)
    )""",
    # Who is watching what on the TV now, for a restart in the middle of it.
    """CREATE TABLE IF NOT EXISTS sitting (
        id INTEGER PRIMARY KEY CHECK (id = 1), people TEXT NOT NULL, title_id TEXT NOT NULL, file TEXT NOT NULL,
        sitting TEXT NOT NULL, last INTEGER NOT NULL
    )""",
)


def _prepare(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=10)) as connection, connection:
        for statement in _SCHEMA:
            connection.execute(statement)


@contextmanager
def database():
    path = config.DATA_DIR / "library.db"
    with _schema_lock:
        if path not in _prepared:
            _prepare(path)
            _prepared.add(path)
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()
