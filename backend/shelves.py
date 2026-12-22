"""Whose DVD is whose, and what the others may do with it.

A title is on a person's shelf once they put it there or play it. `access` is set by its owner, on one DVD or
on the whole shelf, and the stricter of the two holds for everyone else, an admin's key included:

- open: they may open it;
- locked: they see that it is there and cannot open it;
- hidden: they do not see it, on the shelf, in the library or on the player.

A DVD on your own shelf is yours whatever another person did with theirs.
"""

import time
from dataclasses import dataclass
from typing import Literal, NamedTuple, get_args

import auth
from store import database

Access = Literal["open", "locked", "hidden"]
_STRICTNESS = get_args(Access)


class Bar(NamedTuple):
    """What keeps a person out of a title, and whose it is."""

    access: Access
    owner: str


def _stricter(*access: Access) -> Access:
    return max(access, key=_STRICTNESS.index)


@dataclass(frozen=True)
class Shelves:
    """Every person's shelf, as read once."""

    people: dict[str, str]
    # person -> title id -> (when it was put there, its own access)
    rows: dict[str, dict[str, tuple[int, Access]]]
    # person -> the whole shelf's access
    whole: dict[str, Access]
    together: frozenset[str]

    def has(self, person: str, title_id: str) -> bool:
        return title_id in self.rows.get(person, {})

    def shelf_access(self, person: str) -> Access:
        return self.whole.get(person, "open")

    def access(self, person: str, title_id: str) -> Access:
        """What the others may do with a DVD on this person's shelf."""
        return _stricter(self.rows[person][title_id][1], self.shelf_access(person))

    def bar(self, viewer: str, title_id: str) -> Bar | None:
        """Why this person may not open a title, or None when they may."""
        if self.has(viewer, title_id):
            return None
        bars = [Bar(self.access(person, title_id), person) for person in self.people if self.has(person, title_id)]
        strictest = max(bars, key=lambda bar: _STRICTNESS.index(bar.access), default=None)
        return strictest if strictest and strictest.access != "open" else None

    def hides(self, viewer: str, title_id: str) -> bool:
        bar = self.bar(viewer, title_id)
        return bar is not None and bar.access == "hidden"

    def shares(self, person: str, title_id: str) -> bool:
        """The house watches the title together and this person has not locked or hidden theirs."""
        return title_id in self.together and self.has(person, title_id) and self.access(person, title_id) == "open"

    def companions(self, person: str, title_id: str) -> list[str]:
        """Who else watches it when this person does."""
        if not self.shares(person, title_id):
            return []
        return [other for other in self.people if other != person and self.shares(other, title_id)]


def read() -> Shelves:
    people = auth.registry.people()
    rows: dict[str, dict[str, tuple[int, Access]]] = {}
    with database() as db:
        for row in db.execute("SELECT * FROM shelf"):
            rows.setdefault(row["person"], {})[row["title_id"]] = (row["added"], row["access"])
        whole = {row["person"]: row["access"] for row in db.execute("SELECT * FROM shelf_access")}
        together = frozenset(row["title_id"] for row in db.execute("SELECT title_id FROM together"))
    return Shelves(people, rows, whole, together)


def put(person: str, title_id: str) -> None:
    with database() as db:
        db.execute(
            "INSERT OR IGNORE INTO shelf (person, title_id, added) VALUES (?, ?, ?)",
            (person, title_id, int(time.time())),
        )


def take(person: str, title_id: str) -> None:
    """Takes a DVD off a person's shelf. Their progress stays, for when it goes back."""
    with database() as db:
        for table in ("shelf", "watched"):
            db.execute(f"DELETE FROM {table} WHERE person = ? AND title_id = ?", (person, title_id))
        db.execute("DELETE FROM together WHERE title_id = ?", (title_id,))


def set_access(person: str, title_id: str | None, access: Access) -> None:
    """Locks, hides or opens one DVD on a person's shelf, or the whole shelf for None."""
    with database() as db:
        if title_id is None:
            db.execute("INSERT OR REPLACE INTO shelf_access (person, access) VALUES (?, ?)", (person, access))
        else:
            db.execute("UPDATE shelf SET access = ? WHERE person = ? AND title_id = ?", (access, person, title_id))


def set_together(title_id: str, together: bool) -> None:
    """Puts a title on everyone's shelf, and what one of them watches of it goes to all, or ends that."""
    with database() as db:
        if not together:
            db.execute("DELETE FROM together WHERE title_id = ?", (title_id,))
            return
        db.execute("INSERT OR IGNORE INTO together (title_id) VALUES (?)", (title_id,))
        db.executemany(
            "INSERT OR IGNORE INTO shelf (person, title_id, added) VALUES (?, ?, ?)",
            [(person, title_id, int(time.time())) for person in auth.registry.people()],
        )
