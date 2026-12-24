"""A Chinese subtitle for every film and episode, with the film's own words under the Chinese, by itself once its file is
whole.

The first of these that there is counts: a track of the film, a file that came with it or that somebody added, a
fansub's that fits it, a translation of what is said in it. What it takes is made here, one at a time and whoever
watches meanwhile; the first two stay as they are when they have both languages already or are pictures.
"""

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from starlette.concurrency import run_in_threadpool

import cues
import dialogue
import events
import fansubs
import translator
from cues import Cue
from dialogue import Dialogue
from store import database
from tv_subtitles import kept

logger = logging.getLogger("interlace.chinese")

# The subtitles being made and those whose turn comes, as the `subtitles` event tells them.
under_way: list[dict] = []

# Seconds between two looks at how things stand, and so between two words about how far one is.
LOOK = 1
# Seconds until whoever did not answer is asked again, and until a film that has none is tried again, which doubles each
# time.
AWAY = 600
DAY = 86400
# How much of the finding is reading the film.
READING = 0.8
# How often the subtitle library may leave a film without an answer before it is translated all the same, and in a row the
# model may be at work on it for nothing before the lines it leaves out stay as they are; and how much of the film it has
# to have translated for that.
VAIN = 3
ENOUGH = 0.95

# How a track or a file says that it is in Chinese, in which characters, and that another language is in it as well.
_CHINESE = re.compile(
    r"\b(?:zh|zho|chi|cmn|yue|cn|chs|cht|hans|hant|chinese|mandarin|cantonese)\b|中(?![国國])|[简簡繁]|[国國粤粵][语語]"
)
_SIMPLIFIED = re.compile(r"\b(?:cn|chs|sc|gb|hans|simplified)\b|[简簡]")
_TRADITIONAL = re.compile(r"\b(?:tw|hk|cht|tc|big5|hant|yue|cantonese|traditional|taiwan|hong kong)\b|[繁粤粵]")
_BILINGUAL = re.compile(r"\b(?:en|eng|english|jp|jpn|japanese|bilingual)\b|[双雙英日韩韓法]")
# One that holds only some of what is said, or something else.
_PARTIAL = re.compile(r"forced|signs|songs|comment|评论|評論")
_PICTURES = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}
# The sources of one that the film neither has nor came with.
_FOUND = ("fansub", "translated")


@dataclass(frozen=True)
class _Own:
    """The Chinese subtitle a film has or came with."""

    # `embedded` or `supplied`.
    source: str
    # Its track by the stream index, or its file.
    place: int | Path
    # As a person's choice is kept.
    choice: dict
    # What tells it from another that takes its place.
    mark: str
    # Whether nothing can be made of it, or need be: it is pictures, or a file with both languages.
    stays: bool


# ---------- what the catalog says ----------


def records() -> dict[str, dict]:
    """What is known of every video and of every subtitle file, by its path; read once for a catalog and given to
    `of`."""
    with database() as db:
        return {
            row["path"]: dict(row)
            for table in ("subtitle_files", "chinese")
            for row in db.execute(f"SELECT * FROM {table}")
        }


def of(file: dict, records: Mapping[str, dict]) -> dict | None:
    """`chinese` of a file of the catalog, which has everything else in it by now."""
    if not _wants_one(file):
        return None
    record = _record(file["path"], records)
    ours = _ours(file, record)
    if own := _own(file, record, records):
        return _answer(own.source, path=ours["path"] if ours and _is_of(record, own) else None)
    if ours:
        return _answer(record["source"], record["maker"], ours["path"])
    return _answer(error=record["error"]) if record.get("error") else None


def choice(file: dict) -> dict | None:
    """A file's Chinese subtitle as a person's choice is kept; None when it has none."""
    if not file["chinese"] or not file["chinese"]["source"]:
        return None
    if path := file["chinese"]["path"]:
        return kept(next(subtitle for subtitle in file["subtitles"] if subtitle["path"] == path))
    known = records()
    own = _own(file, _record(file["path"], known), known)
    return own and own.choice


def since(files: Iterable[dict]) -> dict[str, int]:
    """From when on those of these files that have a Chinese subtitle have had one, by path and in Unix seconds: from the
    beginning, unless it had to be found."""
    found = {path: record["made"] for path, record in records().items() if record.get("source") in _FOUND}
    return {
        file["path"]: found.get(file["path"], 0) if file["chinese"]["source"] in _FOUND else 0
        for file in files
        if file["chinese"] and file["chinese"]["source"]
    }


def _answer(
    source: str | None = None, by: str | None = None, path: str | None = None, error: str | None = None
) -> dict:
    return {"source": source, "by": by, "path": path, "error": error}


def _wants_one(file: dict, original: str | None = None) -> bool:
    """Whether a file is whole, has been looked into, and is a film or an episode that is not in Chinese: by the tag of
    its sound, else by the language TMDB has for it."""
    if file["extra"] or file["media"] is None:
        return False
    sounds = file["media"]["audio"]
    spoken = next((sound for sound in sounds if sound["default"]), sounds[0] if sounds else None)
    if spoken is None:
        return True
    unnamed = spoken["language"] in (None, "und")
    return not _CHINESE.search(_said(spoken["title"], original) if unnamed else _said(spoken["language"]))


def _stamp(path: str | Path) -> tuple[int, int] | None:
    """What tells a file from another one of its name; None when it is gone."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_size, stat.st_mtime_ns


def _record(path: str, records: Mapping[str, dict]) -> dict:
    """What is known of a file; nothing when there is another one of its name by now."""
    record = records.get(path)
    return record if record and _stamp(path) == (record["size"], record["mtime_ns"]) else {}


def _said(*words: str | None) -> str:
    """What names and tags say, for the patterns above."""
    return " ".join(filter(None, words)).lower().replace("_", " ")


def _rank(said: str) -> int:
    """Which of several goes first: one in simplified characters that has the film's own words as well, one in
    simplified, one that says nothing of that, one in traditional."""
    simplified = _SIMPLIFIED.search(said)
    if _TRADITIONAL.search(said) and not simplified:
        return 3
    return 0 if _BILINGUAL.search(said) else 1 if simplified else 2


def _track(file: dict, record: Mapping) -> dict | None:
    """The film's own Chinese subtitle; of several that are alike it is text before pictures."""

    def is_one(track: dict, said: str) -> bool:
        # One that says nothing of it, and turned out to be when it was read.
        if str(track["index"]) == record.get("own"):
            return True
        return bool(_CHINESE.search(said)) and not track["forced"] and not _PARTIAL.search(said)

    tracks = [(track, _said(track["language"], track["title"])) for track in file["media"]["subtitles"]]
    fitting = [
        (_rank(said), track["codec"] in _PICTURES, place)
        for place, (track, said) in enumerate(tracks)
        if is_one(track, said)
    ]
    return tracks[min(fitting)[2]][0] if fitting else None


def _is_chinese(subtitle: dict, records: Mapping[str, dict]) -> bool:
    said = _said(subtitle["label"])
    if _PARTIAL.search(said):
        return False
    return bool(_CHINESE.search(said) or _record(subtitle["path"], records).get("chinese"))


def _own(file: dict, record: Mapping, records: Mapping[str, dict]) -> _Own | None:
    """The one a film has itself, else the one it came with or that somebody added."""
    if track := _track(file, record):
        return _embedded(track)
    ours = _ours(file, record)
    others = [
        (subtitle, _record(subtitle["path"], records))
        for subtitle in file["subtitles"]
        if subtitle is not ours and _is_chinese(subtitle, records)
    ]
    if not others:
        return None

    def rank(other: tuple[dict, dict]) -> int:
        subtitle, known = other
        return _rank(_said(subtitle["label"], "bilingual" if known.get("bilingual") else None))

    best, known = min(others, key=rank)
    mark = f"{best['path']} {known.get('mtime_ns')}"
    return _Own("supplied", Path(best["path"]), kept(best), mark, bool(known.get("bilingual")))


def _embedded(track: dict) -> _Own:
    choice = {"kind": "stream", "index": track["index"], "language": track["language"]}
    return _Own("embedded", track["index"], choice, str(track["index"]), track["codec"] in _PICTURES)


def _is_of(record: Mapping, own: _Own) -> bool:
    """Whether the subtitle made here was made of this one."""
    return (record.get("source"), record.get("own")) == (own.source, own.mark)


def _ours(file: dict, record: Mapping) -> dict | None:
    """The subtitle made here, as long as it is there and nobody has put another in its place."""
    ours = next((subtitle for subtitle in file["subtitles"] if subtitle["path"] == record.get("subtitle")), None)
    return ours if ours and _is_replaced(record) is False else None


def _is_replaced(record: Mapping) -> bool | None:
    """Whether there is another file in the place of the subtitle made here; None when there is none."""
    stamp = _stamp(record["subtitle"])
    return stamp and stamp[1] != record["written"]


# ---------- when files go ----------


# A row without the subtitle that was made.
_WITHOUT = "source = NULL, maker = NULL, subtitle = NULL, written = NULL, made = NULL"


def refuse(subtitle: Path) -> None:
    """Somebody has deleted this subtitle file. If it was made here another source takes its place, or none."""
    with database() as db:
        db.execute(
            f"UPDATE chinese SET refused = refused || ' ' || source, {_WITHOUT} WHERE subtitle = ?", (str(subtitle),)
        )


def forget(videos: Iterable[str]) -> None:
    """These videos are gone."""
    with database() as db:
        db.executemany("DELETE FROM chinese WHERE path = ?", [(video,) for video in videos])


# ---------- making them ----------


@dataclass(eq=False)
class _Film:
    """A video that lacks a Chinese subtitle or the film's own words under it, and how far it is on its way to one."""

    file: dict
    title: dict
    stamp: tuple[int, int]
    refused: set[str]
    own: _Own | None
    # How often it was tried in vain.
    tries: int
    # The language TMDB has for it.
    original: str | None = None
    # From when on it may be tried, in Unix seconds, and whether that is so because somebody did not answer.
    due: float = 0
    put_off: bool = False
    stage: str = "waiting"
    share: float = 0
    # What is known of it, so that nothing is done twice when somebody does not answer: what is said in it, the words to
    # translate, and those of them that have been.
    said: Dialogue | None = None
    words: list[Cue] | None = None
    chinese: dict[int, str] = field(default_factory=dict)
    # How often the library did not answer, and in a row the model was at work on it for nothing.
    unanswered: int = 0
    vain: int = 0

    @property
    def path(self) -> str:
        return self.file["path"]

    @property
    def name(self) -> str:
        return self.file["name"]

    def hear(self, share: float) -> None:
        self.share = share


@dataclass(frozen=True)
class _Outcome:
    """What there is for a film in the end. Only `own` when that stays as it is."""

    source: str | None = None
    by: str | None = None
    cues: list[Cue] | None = None
    # The film's own that was looked into.
    own: _Own | None = None
    # Why there is nothing.
    error: str | None = None


async def keep_up(scan: Callable[[], list[dict]], made: Callable[[Path, Path], Awaitable[None]]) -> None:
    """Makes those that are missing, one after the other. `scan` gives the titles with all their files, also those that
    are still to come; `made` hears of a video and its new subtitle."""
    await _Job(scan, made).run()


class _Job:
    def __init__(self, scan: Callable[[], list[dict]], made: Callable[[Path, Path], Awaitable[None]]):
        self._scan = scan
        self._made = made
        # The revision of the catalog that was looked at last.
        self._seen: int | None = None
        # The films without one, by path and in the order they get it.
        self._films: dict[str, _Film] = {}
        # The one at work, and since when.
        self._film: _Film | None = None
        self._work: asyncio.Task[_Outcome] | None = None
        self._began = 0.0

    async def run(self) -> None:
        try:
            while True:
                try:
                    if events.revision != self._seen:
                        # Read before the titles are, so that a change in between is looked at as well.
                        revision = events.revision
                        self._films = await run_in_threadpool(_missing, self._scan, self._films)
                        self._seen = revision
                        if self._film and self._films.get(self._film.path) is not self._film:
                            logger.info("%s: gone, replaced, or with a Chinese subtitle by now", self._film.name)
                            await self._end()
                    if self._work and self._work.done():
                        await self._finish()
                        continue
                    if self._work is None:
                        self._begin()
                    self._tell()
                except Exception:
                    logger.exception("Making the Chinese subtitles failed")
                    # A disk that does not answer is not back at once.
                    await asyncio.sleep(60 * LOOK)
                if self._work:
                    await asyncio.wait({self._work}, timeout=LOOK)
                else:
                    await asyncio.sleep(LOOK)
        finally:
            await self._end()

    def _tell(self) -> None:
        """Tells the phones of those on their way, when that is news."""
        global under_way
        now = time.time()
        waiting = [film for film in self._films.values() if film.put_off or film.due <= now]
        # Those that somebody did not answer for have their turn after the others.
        waiting.sort(key=lambda film: (film is not self._film, max(film.due, now)))
        listed = [
            {"path": film.path, "titleId": film.title["id"], "stage": film.stage, "share": round(film.share, 3)}
            for film in waiting
        ]
        if listed != under_way:
            under_way = listed
            events.changed("subtitles")

    def _begin(self) -> None:
        now = time.time()
        if film := next((film for film in self._films.values() if film.due <= now), None):
            film.put_off = False
            self._film, self._work, self._began = film, asyncio.create_task(self._make(film)), time.monotonic()

    async def _end(self) -> None:
        """Leaves the one at work."""
        work, self._film, self._work = self._work, None, None
        if work:
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)

    async def _finish(self) -> None:
        """Keeps what has come of the one at work."""
        film, work, self._film, self._work = self._film, self._work, None, None
        # Whatever it ended with, it is not the end of the others.
        [came] = await asyncio.gather(work, return_exceptions=True)
        if isinstance(came, fansubs.Away | translator.Away):
            film.stage, film.share, film.put_off = "waiting", 0, True
            film.due = max(time.time() + AWAY * 2**film.vain, getattr(came, "until", None) or 0)
            again = time.strftime("%F %H:%M", time.localtime(film.due))
            logger.info("%s: put off until %s: %s", film.name, again, came)
            return
        del self._films[film.path]
        if _stamp(film.path) != film.stamp:
            logger.info("%s: gone or replaced by now", film.name)
            return
        subtitle = None
        if isinstance(came, _Outcome) and came.cues is not None:
            try:
                subtitle = await run_in_threadpool(_write, Path(film.path), came.cues)
            except OSError as error:
                came = error
        if isinstance(came, BaseException):
            logger.error("%s: making its subtitle failed", film.name, exc_info=came)
            came = _Outcome(error="The subtitle could not be made")
        await run_in_threadpool(_note, film, came, subtitle)
        result = came.error or (came.source or "its own stays as it is") + (f" by {came.by}" if came.by else "")
        logger.info("%s: %s, after %.0f s", film.name, result, time.monotonic() - self._began)
        events.changed("catalog")
        if subtitle:
            await self._made(Path(film.path), subtitle)

    # ---------- one film ----------

    def _at(self, film: _Film, stage: str) -> None:
        film.stage, film.share = stage, 0
        self._tell()

    async def _make(self, film: _Film) -> _Outcome:
        if film.words is None:
            self._at(film, "finding")
            if found := await self._find(film):
                return found
        try:
            by = await self._translate(film, film.words, {})
        except translator.Away as away:
            # Every try costs a whole film's reading, and some lines a model leaves out each time.
            film.vain = film.vain + 1 if away.by and not away.lines and not away.until else 0
            if film.vain < VAIN or len(film.chinese) < ENOUGH * len(film.words):
                raise
            by = away.by
        left_out = [word for number, word in enumerate(film.words) if number not in film.chinese]
        return _Outcome("translated", by, cues.merged(cues.translated(film.words, film.chinese), left_out))

    async def _find(self, film: _Film) -> _Outcome | None:
        """What comes of the Chinese that the film has or a fansub has made for it. None when it has to be translated,
        and from which words is known then."""
        own = film.own
        if film.said is None:
            logger.info("%s: %s a Chinese subtitle", film.name, "completing" if own else "looking for")
            reading = 1 if own else READING
            film.said = await dialogue.of(
                Path(film.path),
                film.file["media"],
                film.file["subtitles"],
                film.original,
                lambda share: film.hear(reading * share),
                own=own.place if own else None,
            )
        said = film.said
        lines, text, there = (len(found or []) for found in (said.times, said.words, said.own))
        logger.info(
            "%s: spoken in %s, %d lines, %d as text, %d in Chinese", film.name, said.language, lines, text, there
        )
        if said.chinese is not None:
            own = next(_embedded(track) for track in film.file["media"]["subtitles"] if track["index"] == said.chinese)
        facts = await run_in_threadpool(_facts, film)
        wanted = fansubs.Film(facts["title"], facts["year"], facts["season"], facts["episode"], film.name)

        async def under(lines: list[Cue]) -> list[Cue] | None:
            """The film's own words, for lines that do not have them already."""
            return said.words or (None if cues.is_bilingual(lines) else await fansubs.words(wanted, said))

        if own:
            if not said.own or cues.is_bilingual(said.own) or not (words := await under(said.own)):
                return _Outcome(own=own)
            return _Outcome(own.source, None, await self._completed(film, said.own, words), own)
        if "fansub" not in film.refused:
            try:
                fansub = await fansubs.find(wanted, said, lambda share: film.hear(READING + (1 - READING) * share))
            except fansubs.Away:
                film.unanswered += 1
                if film.unanswered < VAIN:
                    raise
                fansub = None
            if fansub:
                words = await under(fansub.cues)
                return _Outcome("fansub", fansub.by, await self._completed(film, fansub.cues, words or []))
            logger.info("%s: no fansub's %s", film.name, "is to be had" if film.unanswered == VAIN else "fits")
        film.words = said.words or await fansubs.words(wanted, said)
        return None if film.words else _Outcome(error="There is nothing to translate it from")

    async def _completed(self, film: _Film, lines: list[Cue], words: list[Cue]) -> list[Cue]:
        """Chinese lines with the film's own words under them, and those of these they pass over translated, if somebody
        does that now."""
        joined, chinese = await run_in_threadpool(cues.together, lines, words)
        if len(chinese) < len(words):
            try:
                await self._translate(film, words, chinese)
            except translator.Away as away:
                without = len(words) - len(chinese) - len(film.chinese)
                logger.info("%s: %d of %d lines without Chinese: %s", film.name, without, len(words), away)
            joined = cues.merged(joined, cues.translated(words, film.chinese))
        return joined

    async def _translate(self, film: _Film, words: list[Cue], given: Mapping[int, str]) -> str:
        """Has those of the `words` translated that are not among the `given`, and gives the model's name."""
        self._at(film, "translating")
        there = {**given, **film.chinese}
        logger.info("%s: translating %d of %d lines", film.name, len(words) - len(there), len(words))
        facts, lines = await run_in_threadpool(_facts, film), [word.text for word in words]
        try:
            chinese, by = await translator.translate(facts, film.said.language, lines, there, film.hear)
        except translator.Away as away:
            film.chinese |= away.lines
            raise
        film.chinese |= chinese
        return by


def _missing(scan: Callable[[], list[dict]], before: Mapping[str, _Film]) -> dict[str, _Film]:
    """The films without a Chinese subtitle, in the order they get one. Those that were among them `before` are as far
    as they were."""
    titles = scan()
    _read([file for title in titles for file in title["files"]])
    known, originals, missing = records(), _originals(), {}
    for title in titles:
        original = originals.get(title["id"])
        for file in title["files"]:
            stamp = _stamp(file["path"])
            if stamp is None or not _wants_one(file, original):
                continue
            record = _record(file["path"], known)
            own, refused = _own(file, record, known), set(record.get("refused", "").split())
            if not _lacks_something(file, record, own, refused):
                continue
            film = before.get(file["path"])
            if film is None or (film.stamp, film.refused, film.own) != (stamp, refused, own) or _tells_more(file, film):
                film = _Film(file, title, stamp, refused, own, record.get("tries", 0))
            film.file, film.title, film.original = file, title, original
            if not film.put_off:
                film.due = _due(file, record)
            missing[film.path] = film
    return missing


def _lacks_something(file: dict, record: Mapping, own: _Own | None, refused: set[str]) -> bool:
    """Whether there is something to be made for a film."""
    ours = _ours(file, record)
    if own is None:
        return ours is None and "translated" not in refused
    if own.stays or own.source in refused:
        return False
    if record.get("own") != own.mark:
        return True
    # What was made of it may be gone. If nothing was, that is because it needed nothing or something was missing.
    return ours is None if _is_of(record, own) else _has_more(file, record)


def _tells_more(file: dict, film: _Film) -> bool:
    """Whether a film whose words were not to be had has other subtitle files by now."""
    return film.said is not None and not film.said.words and file["subtitles"] != film.file["subtitles"]


def _has_more(file: dict, record: Mapping) -> bool:
    """Whether a subtitle file has come since the last time, which may be what was missing."""
    newest = max((stamp[1] / 1e9 for subtitle in file["subtitles"] if (stamp := _stamp(subtitle["path"]))), default=0)
    return record["tried"] < newest <= time.time()


def _due(file: dict, record: Mapping) -> float:
    """From when on a film may be tried, in Unix seconds."""
    if not record.get("error") or _has_more(file, record):
        return 0
    return record["tried"] + DAY * 2 ** (record["tries"] - 1)


def _read(files: list[dict]) -> None:
    """Reads the subtitle files for the languages they are in, each once, and forgets those made here that somebody has
    put another in the place of."""
    known = records()
    beside = {subtitle["path"]: subtitle for file in files for subtitle in file["subtitles"]}
    new = []
    for path in beside:
        stamp = _stamp(path)
        if stamp is None or _record(path, known):
            continue
        try:
            lines = cues.read(Path(path).read_bytes())
            new.append((path, *stamp, cues.is_chinese(lines), cues.is_bilingual(lines)))
        except Exception:
            logger.exception("%s can't be read", path)
            new.append((path, *stamp, False, False))
    gone = [path for path, record in known.items() if "chinese" in record and path not in beside]
    replaced = [path for path, record in known.items() if record.get("subtitle") and _is_replaced(record)]
    with database() as db:
        db.executemany("INSERT OR REPLACE INTO subtitle_files VALUES (?, ?, ?, ?, ?)", new)
        db.executemany("DELETE FROM subtitle_files WHERE path = ?", [(path,) for path in gone])
        # Whoever deletes the file that is there now has nothing against the one made here.
        db.executemany(f"UPDATE chinese SET {_WITHOUT} WHERE path = ?", [(path,) for path in replaced])
    if any(chinese and not _CHINESE.search(_said(beside[path]["label"])) for path, _, _, chinese, _ in new):
        events.changed("catalog")


def _originals() -> dict[str, str | None]:
    """What each title was first made in, by TMDB."""
    with database() as db:
        rows = db.execute("SELECT title_id, metadata FROM matches WHERE metadata IS NOT NULL")
        return {row["title_id"]: json.loads(row["metadata"]).get("language") for row in rows}


def _facts(film: _Film) -> dict:
    """What a film is, as whoever translates it is told: by TMDB, else by its name."""
    title, file = film.title, film.file
    with database() as db:
        match = db.execute(
            "SELECT * FROM matches WHERE title_id = ? AND tmdb_id IS NOT NULL", (title["id"],)
        ).fetchone()
        episodes = (
            match
            and db.execute(
                "SELECT title, overview FROM episodes WHERE tmdb_id = ? AND season = ? AND episode BETWEEN ? AND ? "
                "ORDER BY episode",
                (match["tmdb_id"], file["season"], file["episode"], file["lastEpisode"] or file["episode"]),
            ).fetchall()
        )
    cast = json.loads(match["metadata"] or "{}").get("cast", []) if match else []
    names = dict.fromkeys(row["title"] for row in episodes or [] if row["title"])
    overviews = [row["overview"] for row in ([match] if match else []) + (episodes or []) if row["overview"]]
    return {
        "title": match["title"] if match else title["title"],
        "year": match["year"] if match else title["year"],
        "season": file["season"],
        "episode": file["episode"],
        "name": " / ".join(names) or None,
        "overview": "\n".join(overviews) or None,
        "cast": [f"{who['name']} as {who['character']}" if who["character"] else who["name"] for who in cast],
    }


def _write(video: Path, lines: list[Cue]) -> Path:
    """Puts a subtitle beside its video, whole at once: in the place of the one made here before, never in that of
    another."""
    record = _record(str(video), records())
    # Hidden, so that nobody takes it for one. There is only one at a time.
    part = video.with_name(".zh.srt.part")
    try:
        part.write_text(cues.srt(lines), encoding="utf-8")
        if record.get("subtitle") and _is_replaced(record) is False:
            os.unlink(record["subtitle"])
        try:
            subtitle = video.with_name(f"{video.stem}.zh.srt")
            os.link(part, subtitle)
        except FileExistsError:
            # The one that came with the film can be called that.
            subtitle = video.with_name(f"{video.stem}.zh-Hans.srt")
            os.link(part, subtitle)
    finally:
        part.unlink(missing_ok=True)
    return subtitle


def _note(film: _Film, outcome: _Outcome, subtitle: Path | None) -> None:
    """Keeps what has come of a film, beside what is known of it."""
    now = time.time()
    row = _record(film.path, records()) | {
        "path": film.path,
        "size": film.stamp[0],
        "mtime_ns": film.stamp[1],
        "error": outcome.error,
        "tried": now,
        "tries": film.tries + 1 if outcome.error else 0,
    }
    if outcome.own:
        row["own"] = outcome.own.mark
    if subtitle:
        row |= {"source": outcome.source, "maker": outcome.by, "subtitle": str(subtitle)}
        row |= {"written": _stamp(subtitle)[1], "made": int(now)}
    with database() as db:
        db.execute(
            f"INSERT OR REPLACE INTO chinese ({', '.join(row)}) VALUES ({', '.join(':' + column for column in row)})",
            row,
        )
