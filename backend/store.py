"""The database under DATA_DIR: what TMDB and ffprobe said about the titles, and each person's own records.

Titles, matches and media belong to the house; the rest is kept by person, whose id is the name of their
device key.
"""

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

import config

_schema_lock = threading.Lock()

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS matches (
        title_id TEXT PRIMARY KEY, tmdb_id INTEGER, title TEXT, year INTEGER,
        overview TEXT, poster_path TEXT, backdrop_path TEXT, looked_up REAL NOT NULL, metadata TEXT,
        manual INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS candidates (
        title_id TEXT, tmdb_id INTEGER, poster_path TEXT, PRIMARY KEY (title_id, tmdb_id)
    )""",
    """CREATE TABLE IF NOT EXISTS seasons (
        tmdb_id INTEGER, season INTEGER, enriched INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (tmdb_id, season)
    )""",
    """CREATE TABLE IF NOT EXISTS episodes (
        tmdb_id INTEGER, season INTEGER, episode INTEGER, title TEXT,
        overview TEXT, air_date TEXT, runtime INTEGER, still_path TEXT,
        PRIMARY KEY (tmdb_id, season, episode)
    )""",
    """CREATE TABLE IF NOT EXISTS media (
        path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, metadata TEXT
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


def _unlock(connection: sqlite3.Connection) -> None:
    """Drops what a shelf could be locked and hidden with, and what watching together was before sittings."""
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(shelf)")}
    if "access" not in columns:
        return
    connection.execute("BEGIN IMMEDIATE")
    connection.execute("ALTER TABLE shelf DROP COLUMN access")
    connection.execute("DROP TABLE shelf_access")
    connection.execute("DROP TABLE together")
    connection.execute("ALTER TABLE progress ADD COLUMN sitting TEXT")
    connection.execute("COMMIT")


@contextmanager
def database(data_dir: Path | None = None):
    data_dir = data_dir if data_dir is not None else config.DATA_DIR
    data_dir.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(data_dir / "library.db", timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        with _schema_lock:
            _unlock(connection)
            for statement in _SCHEMA:
                connection.execute(statement)
        with connection:
            yield connection
    finally:
        connection.close()
