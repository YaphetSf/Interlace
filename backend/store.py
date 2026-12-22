"""The database under DATA_DIR: what TMDB and ffprobe said about the titles, and each person's own records.

A person is the name of their device key. Titles, matches and media belong to the house; progress, subtitle
choices, the DVD shelf and what is locked or hidden on it belong to one person.
"""

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

import config

_schema_lock = threading.Lock()
# Whose the records are that were made while the house kept one set of them.
_FIRST_PERSON = "ding"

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
    """CREATE TABLE IF NOT EXISTS progress (
        person TEXT, path TEXT, position REAL NOT NULL, duration REAL NOT NULL, updated INTEGER NOT NULL,
        PRIMARY KEY (person, path)
    )""",
    """CREATE TABLE IF NOT EXISTS subtitle_choices (
        person TEXT, path TEXT, title_id TEXT NOT NULL, choice TEXT NOT NULL, updated INTEGER NOT NULL,
        PRIMARY KEY (person, path)
    )""",
    # The DVDs on a person's shelf, `access` being what the others may do with that one.
    """CREATE TABLE IF NOT EXISTS shelf (
        person TEXT, title_id TEXT, added INTEGER NOT NULL, access TEXT NOT NULL DEFAULT 'open',
        PRIMARY KEY (person, title_id)
    )""",
    # What the others may do with everything on a person's shelf; no row is open.
    "CREATE TABLE IF NOT EXISTS shelf_access (person TEXT PRIMARY KEY, access TEXT NOT NULL)",
    # Titles whose files are gone, for each person who had finished them.
    """CREATE TABLE IF NOT EXISTS watched (
        person TEXT, title_id TEXT, kind TEXT NOT NULL, added INTEGER NOT NULL, watched INTEGER NOT NULL,
        PRIMARY KEY (person, title_id)
    )""",
    # Titles the house watches together: progress on one goes to everyone.
    "CREATE TABLE IF NOT EXISTS together (title_id TEXT PRIMARY KEY)",
)

# The columns of each table that held one shared set of records before it had a person.
_SHARED = {
    "progress": "path, position, duration, updated",
    "subtitle_choices": "path, title_id, choice, updated",
    "watched": "title_id, kind, added, watched",
}


def _is_shared(connection: sqlite3.Connection, table: str) -> bool:
    columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
    return bool(columns) and "person" not in columns


def _give_shared_records_to_the_first_person(connection: sqlite3.Connection) -> None:
    """Progress, subtitle choices and the Watched shelf the house shared become the first person's, whose
    shelf gets every title they name."""
    shared = {table: columns for table, columns in _SHARED.items() if _is_shared(connection, table)}
    if not shared:
        return
    connection.execute("BEGIN IMMEDIATE")
    for table in shared:
        connection.execute(f"ALTER TABLE {table} RENAME TO shared_{table}")
    for statement in _SCHEMA:
        connection.execute(statement)
    for table, columns in shared.items():
        # The order rows were written in breaks ties between plays in the same second.
        connection.execute(
            f"INSERT INTO {table} (person, {columns}) SELECT ?, {columns} FROM shared_{table} ORDER BY rowid",
            (_FIRST_PERSON,),
        )
        connection.execute(f"DROP TABLE shared_{table}")
    added: dict[str, int] = {}
    root = config.DOWNLOAD_DIR.resolve()
    for row in connection.execute("SELECT path, updated FROM progress"):
        if Path(row["path"]).is_relative_to(root):
            title_id = Path(row["path"]).relative_to(root).parts[0]
            added[title_id] = min(added.get(title_id, row["updated"]), row["updated"])
    for row in connection.execute("SELECT title_id, watched FROM watched"):
        added.setdefault(row["title_id"], row["watched"])
    connection.executemany(
        "INSERT OR IGNORE INTO shelf (person, title_id, added) VALUES (?, ?, ?)",
        [(_FIRST_PERSON, title_id, when) for title_id, when in added.items()],
    )
    # Closing the connection before this, as an error does, leaves the shared tables as they were.
    connection.execute("COMMIT")


@contextmanager
def database(data_dir: Path | None = None):
    data_dir = data_dir if data_dir is not None else config.DATA_DIR
    data_dir.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(data_dir / "library.db", timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        with _schema_lock:
            _give_shared_records_to_the_first_person(connection)
            for statement in _SCHEMA:
                connection.execute(statement)
        with connection:
            yield connection
    finally:
        connection.close()
