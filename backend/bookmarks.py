"""Each person's own records: which titles are theirs, where they are in them, who they watch them with, and
their subtitles.

A person is the name of their device key. A title is theirs once they want to watch it, play it or mark it
watched. Everyone watching a file shares one sitting, and `save_progress` moves the bookmark of each of them.
"""

import json
import math
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import auth
import chinese
import config
from store import database

# Where a sitting is: on the TV, or on somebody's own device.
Screen = Literal["tv", "device"]


@dataclass(frozen=True)
class Records:
    """Everyone's records, as read once."""

    # person -> title id -> when it became theirs
    owned: dict[str, dict[str, int]] = field(default_factory=dict)
    # person -> path -> their bookmark, with the order it was written in to break same-second ties
    progress: dict[str, dict[str, dict]] = field(default_factory=dict)
    # person -> title id -> the title they had finished when its files went
    gone: dict[str, dict[str, sqlite3.Row]] = field(default_factory=dict)
    # person -> (title id, screen) -> who was watching when they last did, the latest last
    company: dict[str, dict[tuple[str, str], list[str]]] = field(default_factory=dict)


def title_id(path: Path) -> str:
    return path.relative_to(config.DOWNLOAD_DIR.resolve()).parts[0]


def _record(row: sqlite3.Row) -> dict:
    return {
        "position": row["position"],
        "duration": row["duration"],
        "finished": row["duration"] > 0 and row["position"] >= 0.9 * row["duration"],
        "updated": int(row["updated"]),
    }


def read() -> Records:
    records = Records()
    with database() as db:
        for row in db.execute("SELECT * FROM shelf"):
            records.owned.setdefault(row["person"], {})[row["title_id"]] = row["added"]
        for row in db.execute("SELECT rowid, * FROM progress"):
            records.progress.setdefault(row["person"], {})[row["path"]] = _record(row) | {"order": row["rowid"]}
        for row in db.execute("SELECT * FROM watched"):
            records.gone.setdefault(row["person"], {})[row["title_id"]] = row
        for row in db.execute("SELECT * FROM company ORDER BY rowid"):
            records.company.setdefault(row["person"], {})[row["title_id"], row["screen"]] = json.loads(row["people"])
    return records


def progress(path: Path) -> dict[str, dict]:
    """Everyone's bookmark in a file."""
    with database() as db:
        rows = db.execute("SELECT * FROM progress WHERE path = ?", (str(path),)).fetchall()
    return {row["person"]: _record(row) for row in rows}


def place(people: Sequence[str], path: Path) -> float:
    """Where these people start a file together: with whoever is furthest back. Those who have finished it hold
    nobody back, and once all have, it starts over."""
    marks = progress(path)
    unfinished = [marks.get(person) for person in people if not (person in marks and marks[person]["finished"])]
    return min((mark["position"] if mark else 0 for mark in unfinished), default=0)


def _reached(row: sqlite3.Row | None) -> float:
    if row is None:
        return 0
    return math.inf if _record(row)["finished"] else row["position"]


def save_progress(
    people: Sequence[str],
    path: Path,
    position: float,
    duration: float,
    sitting: str | None = None,
    screen: Screen = "device",
) -> None:
    """Moves the bookmarks of everyone watching to where the file is, which makes its title theirs.

    Someone who is further on than the others keeps their place until the sitting gets there, so watching with
    somebody never puts anyone back, not even when the others leave before it does. Whoever is furthest back
    moves whichever way the file does, and so does everyone the sitting has moved once.
    """
    now = int(time.time())
    title = title_id(path)
    with database() as db:
        marks = {row["person"]: row for row in db.execute("SELECT * FROM progress WHERE path = ?", (str(path),))}
        moved = {person for person, mark in marks.items() if sitting is not None and mark["sitting"] == sitting}
        furthest_back = min(_reached(marks.get(person)) for person in {*people, *moved})
        for person in people:
            db.execute("INSERT OR IGNORE INTO shelf (person, title_id, added) VALUES (?, ?, ?)", (person, title, now))
            if sitting is not None:
                db.execute(
                    "INSERT OR REPLACE INTO company (person, title_id, screen, people) VALUES (?, ?, ?, ?)",
                    (person, title, screen, json.dumps(list(people))),
                )
            if person not in moved and _reached(marks.get(person)) > max(position, furthest_back):
                continue
            # Replacing the row gives every write a fresh rowid to break same-second ties.
            db.execute(
                "INSERT OR REPLACE INTO progress (person, path, position, duration, updated, sitting) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (person, str(path), position, duration, now, sitting),
            )


def keep_sitting(people: Sequence[str], title: str, file: str, sitting: str, last: bool) -> None:
    """Notes what is being watched on the TV, for a restart in the middle of it."""
    with database() as db:
        db.execute(
            "INSERT OR REPLACE INTO sitting (id, people, title_id, file, sitting, last) VALUES (1, ?, ?, ?, ?, ?)",
            (json.dumps(list(people)), title, file, sitting, last),
        )


def kept_sitting() -> sqlite3.Row | None:
    with database() as db:
        return db.execute("SELECT * FROM sitting").fetchone()


def drop_sitting() -> None:
    with database() as db:
        db.execute("DELETE FROM sitting")


def company(person: str, title: str, screen: Screen, records: Records | None = None) -> list[str]:
    """Who watched a title on this kind of screen when this person last did, themself alone before that."""
    people = auth.registry.people()
    last = (records or read()).company.get(person, {}).get((title, screen), [])
    return [other for other in last if other in people] or [person]


def screen(person: str, title: str, records: Records) -> Screen | None:
    """The kind of screen this person last watched a title on."""
    return next((screen for owned, screen in reversed(records.company.get(person, {})) if owned == title), None)


def want(person: str, title: str) -> None:
    with database() as db:
        db.execute(
            "INSERT OR IGNORE INTO shelf (person, title_id, added) VALUES (?, ?, ?)", (person, title, int(time.time()))
        )


def remove(person: str, title: str, paths: Sequence[str]) -> None:
    """Takes a person's bookmark out of a title, and with it everything it kept."""
    clear(person, paths)
    with database() as db:
        for table in ("shelf", "watched", "company"):
            db.execute(f"DELETE FROM {table} WHERE person = ? AND title_id = ?", (person, title))


def clear(person: str, paths: Sequence[str]) -> None:
    """Puts a person back at the start of these files."""
    with database() as db:
        db.executemany("DELETE FROM progress WHERE person = ? AND path = ?", [(person, path) for path in paths])


def finish(person: str, title: str, durations: dict[str, float]) -> None:
    """Puts a person at the end of these files of a title, each with its duration, which makes the title theirs."""
    now = int(time.time())
    with database() as db:
        db.execute("INSERT OR IGNORE INTO shelf (person, title_id, added) VALUES (?, ?, ?)", (person, title, now))
        db.executemany(
            "INSERT OR REPLACE INTO progress (person, path, position, duration, updated) VALUES (?, ?, ?, ?, ?)",
            [(person, path, duration, duration, now) for path, duration in durations.items()],
        )


def forget(paths: Sequence[str]) -> None:
    """Forgets everyone's places in files that go, and their subtitles for them."""
    with database() as db:
        for table in ("progress", "subtitle_choices"):
            db.executemany(f"DELETE FROM {table} WHERE path = ?", [(path,) for path in paths])


def forget_subtitle(name: str, paths: Sequence[str]) -> None:
    """Forgets who chose a subtitle file that goes, so that their choice in the title's other files counts again."""
    with database() as db:
        db.executemany(
            "DELETE FROM subtitle_choices WHERE path = ? AND json_extract(choice, '$.name') = ?",
            [(path, name) for path in paths],
        )


def delete_title(title: dict, records: Records) -> None:
    """Forgets a title whose files go, except that everyone who had finished it had."""
    finished = [
        (person, title["id"], title["kind"], title["added"], stands["since"])
        for person, owned in records.owned.items()
        if title["id"] in owned and (stands := standing(person, title, records))["state"] == "watched"
    ]
    forget([file["path"] for file in title["files"]])
    with database() as db:
        db.executemany(
            "INSERT OR REPLACE INTO watched (person, title_id, kind, added, watched) VALUES (?, ?, ?, ?, ?)", finished
        )
        db.execute("DELETE FROM company WHERE title_id = ?", (title["id"],))
        db.execute(
            "DELETE FROM shelf WHERE title_id = ? AND person NOT IN (SELECT person FROM watched WHERE title_id = ?)",
            (title["id"], title["id"]),
        )


def standing(person: str, title: dict, records: Records) -> dict:
    """How far a person is with a title: wanted, being watched or watched, since when, and the file to go on with,
    None while it has not arrived. The state is None for a title that is not theirs."""
    owned = records.owned.get(person, {}).get(title["id"])
    gone = records.gone.get(person, {}).get(title["id"])
    if owned is None or not title["files"] and gone is None:
        return {"person": person, "state": None, "since": None, "next": None}
    if not title["files"]:
        return {"person": person, "state": "watched", "since": int(gone["watched"]), "next": None}
    marks = records.progress.get(person, {})
    # A title's extras count for nothing.
    files = {file["path"]: file for file in title["files"] if not file["extra"]}
    order = list(files)
    played = [path for path in order if path in marks]
    if not played:
        state, since = "want", owned
    else:
        last = max(played, key=lambda path: (marks[path]["updated"], marks[path]["order"]))
        # The file played last, then those after it, then any passed over before it.
        index = order.index(last)
        unfinished = [path for path in order[index:] + order[:index] if not (path in marks and marks[path]["finished"])]
        state, since = "watching" if unfinished else "watched", marks[last]["updated"]
        order = unfinished or order
    # What comes next can still be on its way.
    whole = files[order[0]]["download"] is None
    return {"person": person, "state": state, "since": since, "next": order[0] if whole else None}


def subtitle_choice(people: Sequence[str], path: Path, files: Sequence[dict]) -> dict | None:
    """What these people see a file with: the choice of the first of them who has one, for the file or else their latest
    for another of its title, and without any the file's Chinese subtitle. `files` are the title's.

    What somebody chose while there was no Chinese one to choose is no choice against it."""
    usual = next((chinese.choice(file) for file in files if file["path"] == str(path)), None)
    since = chinese.since(files)
    with database() as db:
        for person in people:
            for row in db.execute(
                "SELECT path, choice, updated FROM subtitle_choices WHERE person = ? AND title_id = ? "
                "ORDER BY path = ? DESC, updated DESC, rowid DESC",
                (person, title_id(path), str(path)),
            ):
                if usual is None or row["updated"] >= since.get(row["path"], math.inf):
                    return json.loads(row["choice"])
    return usual


def save_subtitle_choice(person: str, path: Path, choice: dict) -> dict:
    with database() as db:
        # Replacing the row gives every write a fresh rowid to break same-second ties.
        db.execute(
            "INSERT OR REPLACE INTO subtitle_choices (person, path, title_id, choice, updated) VALUES (?, ?, ?, ?, ?)",
            (person, str(path), title_id(path), json.dumps(choice), int(time.time())),
        )
    return {"path": str(path), "subtitle": choice}
