"""Library titles, cached metadata, and what each person has watched of them."""

import asyncio
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import httpx
from starlette.concurrency import run_in_threadpool

import config
import media
import shelves
import tmdb
from shelves import Access, Shelves
from store import database

logger = logging.getLogger("interlace.library")
_probe_lock = threading.Lock()
_probe_executor: ThreadPoolExecutor | None = None
_pending_probes: set[tuple[Path, str]] = set()
# Enrichment and manual matching of one title never interleave.
_title_locks: dict[str, asyncio.Lock] = {}

VIDEO_EXT = {
    ".mkv",
    ".mp4",
    ".avi",
    ".mov",
    ".m4v",
    ".ts",
    ".m2ts",
    ".webm",
    ".flv",
    ".wmv",
    ".mpg",
    ".mpeg",
}
SUBTITLE_SUFFIXES = {".srt", ".ass", ".ssa", ".vtt"}
_SEASON = re.compile(r"\b(?:S(\d{1,3})(?:E(\d{1,3}))?|SEASON\s+(\d{1,3}))\b", re.IGNORECASE)
# A double episode is named S03E12E13, S03E12-E13 or S03E12-13.
_EPISODE = re.compile(r"\bS(\d{1,3})E(\d{1,3})(?:(?:-?E|-)(\d{1,3}))?\b", re.IGNORECASE)
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_RELEASE = re.compile(
    r"\b(?:\d{3,4}[pi]|[48]K|BluRay|Blu-Ray|BDRip|BRRip|DVDRip|DVD|HDTV|WEB(?:-?DL|-?Rip)?|"
    r"REMASTERED|REPACK\d*|PROPER|UHD|[xh][ .-]?26[45]|HEVC|AVC|Criterion|COMPLETE|"
    r"\d{1,2}bit|AAC|DDP|DTS|AC3|DoVi|HDR\d*|REMUX)\b",
    re.IGNORECASE,
)
_SAMPLE = re.compile(r"(?:^|[\W_])sample(?:$|[\W_])", re.IGNORECASE)
_FIELDS = {"movie": ("title", "release_date"), "show": ("name", "first_air_date")}
_MATCH_COLUMNS = (
    "title_id",
    "tmdb_id",
    "title",
    "year",
    "overview",
    "poster_path",
    "backdrop_path",
    "looked_up",
    "metadata",
    "manual",
)
_TMDB_FAILURES = (httpx.HTTPError, ValueError, KeyError, TypeError)


class NotFound(LookupError):
    """The title, or the TMDB entry a manual match names, does not exist."""


class Locked(PermissionError):
    """Another person locked the title."""


class TMDBError(RuntimeError):
    """TMDB could not answer a matching request."""


@dataclass(frozen=True)
class ParsedName:
    title: str
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    last_episode: int | None = None


def parse_name(name: str) -> ParsedName | None:
    suffix = Path(name).suffix.lower()
    if name.startswith(".") or suffix in SUBTITLE_SUFFIXES | {".tmp", ".txt", ".aria2", ".torrent", ".nfo"}:
        return None
    if suffix in VIDEO_EXT:
        name = name[: -len(suffix)]
    name = re.sub(r"^www\.\S+\s+-\s*", "", name, flags=re.IGNORECASE)
    name = re.sub(r"[._]", " ", name).strip()
    season_match = _SEASON.search(name)
    season = episode = last_episode = None
    boundaries = []
    if season_match:
        season = int(season_match[1] or season_match[3])
        boundaries.append(season_match.start())
    episode_match = _EPISODE.search(name)
    if episode_match:
        season, episode = int(episode_match[1]), int(episode_match[2])
        if episode_match[3] and int(episode_match[3]) > episode:
            last_episode = int(episode_match[3])
        boundaries.append(episode_match.start())
    release = _RELEASE.search(name)
    if release:
        boundaries.append(release.start())
    group = re.search(r"[\[(]", name)
    if group:
        boundaries.append(group.start())
    year = None
    for match in _YEAR.finditer(name):
        # A leading number can itself be the title, as in "1917 (2019)".
        if re.search(r"\w", name[: match.start()]):
            if match.start() <= min(boundaries, default=len(name)) or (
                group and group.start() < match.start() and not name[group.end() : match.start()].strip()
            ):
                year = int(match[0])
                boundaries.append(match.start())
            break
    title = " ".join(name[: min(boundaries, default=len(name))].split()).strip(" -([{ ")
    return ParsedName(title, year, season, episode, last_episode) if title else None


def _progress_record(row: sqlite3.Row) -> dict:
    return {
        "path": row["path"],
        "position": row["position"],
        "duration": row["duration"],
        "finished": row["duration"] > 0 and row["position"] >= 0.9 * row["duration"],
        "updated": int(row["updated"]),
    }


def _title_id(path: Path) -> str:
    return path.relative_to(config.DOWNLOAD_DIR.resolve()).parts[0]


def title_of(file: str | None) -> str | None:
    """The title a file Kodi names belongs to; None for a stream or a file outside the library."""
    if not file or not file.startswith("/"):
        return None
    path = Path(file).resolve()
    return _title_id(path) if config.DOWNLOAD_DIR.resolve() in path.parents else None


def require_open(person: str, title_id: str) -> None:
    """Raises unless this person may open the title: NotFound when it is hidden from them, so an answer never
    tells it from a title that is not there, and Locked when it is locked."""
    snapshot = shelves.read()
    if snapshot.hides(person, title_id):
        raise NotFound("Title not found")
    if bar := snapshot.bar(person, title_id):
        raise Locked(f"Locked by {snapshot.people[bar.owner]}")


def require_path_open(person: str, path: Path) -> None:
    """The same for a file under the download directory. A loose film's sidecar is named after it."""
    title_id = _title_id(path)
    if path.name == title_id and path.suffix.lower() in SUBTITLE_SUFFIXES:
        for film in path.parent.iterdir():
            if film.suffix.lower() in VIDEO_EXT and path.name.startswith(film.stem):
                require_open(person, film.name)
    require_open(person, title_id)


def get_progress(person: str, path: Path) -> dict | None:
    with database() as db:
        row = db.execute("SELECT * FROM progress WHERE person = ? AND path = ?", (person, str(path))).fetchone()
    return _progress_record(row) if row else None


def save_progress(person: str, path: Path, position: float, duration: float) -> dict:
    """Stores where a person is in a file, which puts its title on their shelf. A title the house watches
    together moves everyone along, though never back."""
    title_id = _title_id(path)
    shelves.put(person, title_id)
    record = _write_progress(person, path, position, duration)
    for other in shelves.read().companions(person, title_id):
        theirs = get_progress(other, path)
        if theirs is None or not theirs["finished"] and theirs["position"] < position:
            _write_progress(other, path, position, duration)
    return record


def _write_progress(person: str, path: Path, position: float, duration: float) -> dict:
    with database() as db:
        # Replacing the row gives every write a fresh rowid to break same-second ties.
        row = db.execute(
            "INSERT OR REPLACE INTO progress (person, path, position, duration, updated) "
            "VALUES (?, ?, ?, ?, ?) RETURNING *",
            (person, str(path), position, duration, int(time.time())),
        ).fetchone()
    return _progress_record(row)


def delete_progress(person: str, path: Path) -> None:
    with database() as db:
        db.execute("DELETE FROM progress WHERE person = ? AND path = ?", (person, str(path)))


def subtitle_choice(person: str, path: Path) -> dict:
    """The person's choice for the file, else their latest for another file of its title."""
    with database() as db:
        row = db.execute(
            "SELECT choice FROM subtitle_choices WHERE person = ? AND title_id = ? "
            "ORDER BY path = ? DESC, updated DESC, rowid DESC LIMIT 1",
            (person, _title_id(path), str(path)),
        ).fetchone()
    return {"path": str(path), "subtitle": json.loads(row["choice"]) if row else None}


def save_subtitle_choice(person: str, path: Path, choice: dict) -> dict:
    with database() as db:
        # Replacing the row gives every write a fresh rowid to break same-second ties.
        db.execute(
            "INSERT OR REPLACE INTO subtitle_choices (person, path, title_id, choice, updated) VALUES (?, ?, ?, ?, ?)",
            (person, str(path), _title_id(path), json.dumps(choice), int(time.time())),
        )
    return {"path": str(path), "subtitle": choice}


def _probe_and_save(path: Path, size: int, mtime_ns: int, data_dir: Path, probe, settings: dict) -> None:
    try:
        try:
            metadata = probe(path, **settings)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
            logger.warning("Media probe failed for %s: %s", path, error)
            metadata = None
        # A download or replacement during probing must never populate the new file's cache.
        stat = path.stat()
        if (stat.st_size, stat.st_mtime_ns) == (size, mtime_ns):
            with database(data_dir) as db:
                db.execute(
                    "INSERT OR REPLACE INTO media VALUES (?, ?, ?, ?)",
                    (str(path), size, mtime_ns, json.dumps(metadata) if metadata is not None else None),
                )
    except (OSError, sqlite3.Error) as error:
        logger.warning("Media cache failed for %s: %s", path, error)
    finally:
        with _probe_lock:
            _pending_probes.discard((data_dir, str(path)))


def _queue_probe(path: Path, size: int, mtime_ns: int) -> None:
    global _probe_executor
    data_dir = config.DATA_DIR.resolve()
    key = (data_dir, str(path))
    with _probe_lock:
        if key in _pending_probes:
            return
        # Another catalog's job may have completed since scan read its cache snapshot.
        with database(data_dir) as db:
            if db.execute(
                "SELECT 1 FROM media WHERE path = ? AND size = ? AND mtime_ns = ?", (str(path), size, mtime_ns)
            ).fetchone():
                return
        if _probe_executor is None:
            _probe_executor = ThreadPoolExecutor(
                max_workers=config.MEDIA_PROBE_CONCURRENCY, thread_name_prefix="media-probe"
            )
        _pending_probes.add(key)
        _probe_executor.submit(
            _probe_and_save,
            path,
            size,
            mtime_ns,
            data_dir,
            media.probe,
            {
                "ffprobe_path": config.FFPROBE_PATH,
                "ffmpeg_path": config.FFMPEG_PATH,
                "runtime_dir": config.FFMPEG_RUNTIME_DIR,
                "timeout": config.MEDIA_PROBE_TIMEOUT,
            },
        )


def close_media_probes() -> None:
    global _probe_executor
    with _probe_lock:
        executor, _probe_executor = _probe_executor, None
    if executor is not None:
        executor.shutdown(wait=True, cancel_futures=True)
    with _probe_lock:
        _pending_probes.clear()


def _visible_file(path: Path, root: Path) -> bool:
    return root in path.resolve().parents and not any(part.startswith(".") for part in path.relative_to(root).parts)


def _video(path: Path, root: Path) -> bool:
    return (
        _visible_file(path, root)
        and path.is_file()
        and path.suffix.lower() in VIDEO_EXT
        and not path.with_name(path.name + ".aria2").exists()
        and not _SAMPLE.search(path.stem)
    )


def _file(path: Path, root: Path, media_cache: dict) -> dict:
    parsed = parse_name(path.name)
    subtitles = [
        {
            "path": str(subtitle.resolve()),
            "name": subtitle.name,
            "label": subtitle.stem[len(path.stem) :].lstrip(".-_ "),
        }
        for subtitle in sorted(path.parent.iterdir())
        if subtitle.suffix.lower() in SUBTITLE_SUFFIXES
        and subtitle.name.startswith(path.stem)
        and subtitle.is_file()
        and _visible_file(subtitle, root)
    ]
    name = path.name
    path = path.resolve()
    stat = path.stat()
    cached = media_cache.get(str(path))
    metadata = None
    if cached and (cached["size"], cached["mtime_ns"]) == (stat.st_size, stat.st_mtime_ns):
        metadata = json.loads(cached["metadata"]) if cached["metadata"] else None
    else:
        _queue_probe(path, stat.st_size, stat.st_mtime_ns)
    return {
        "path": str(path.resolve()),
        "name": name,
        "size": stat.st_size,
        "season": parsed.season if parsed and parsed.episode is not None else None,
        "episode": parsed.episode if parsed else None,
        "lastEpisode": parsed.last_episode if parsed else None,
        "episodeTitle": None,
        "episodeOverview": None,
        "airDate": None,
        "runtime": None,
        "still": False,
        "media": metadata,
        "subtitles": subtitles,
        "progress": None,
    }


def _videos(entry: Path, root: Path) -> list[Path]:
    if entry.name.startswith(".") or root not in entry.resolve().parents or parse_name(entry.name) is None:
        return []
    if entry.is_dir():
        return [path for path in entry.rglob("*") if _video(path, root)]
    return [entry] if _video(entry, root) else []


def _entry(title_id: str) -> tuple[Path, list[Path]] | None:
    """The entry a title id names and its videos, or None when the id names no title."""
    if not title_id or "\0" in title_id or Path(title_id).name != title_id:
        return None
    entry = config.DOWNLOAD_DIR.resolve() / title_id
    videos = _videos(entry, entry.parent)
    return (entry, videos) if videos else None


def _media_cache() -> dict[str, dict]:
    with database() as db:
        return {row["path"]: dict(row) for row in db.execute("SELECT * FROM media")}


def _all_progress() -> dict[str, dict[str, dict]]:
    """Person -> path -> their record, with the order it was written in to break same-second ties."""
    progress: dict[str, dict[str, dict]] = {}
    with database() as db:
        for row in db.execute("SELECT rowid, * FROM progress"):
            progress.setdefault(row["person"], {})[row["path"]] = _progress_record(row) | {"order": row["rowid"]}
    return progress


def _base(title_id: str, kind: str, added: int, files: list[dict]) -> dict:
    parsed = parse_name(title_id)
    return {
        "id": title_id,
        "kind": kind,
        "title": parsed.title,
        "year": parsed.year,
        "season": parsed.season,
        "overview": None,
        "tmdbId": None,
        "poster": False,
        "backdrop": False,
        "logo": False,
        "runtime": None,
        "certification": None,
        "genres": [],
        "crew": [],
        "matched": None,
        "cast": [],
        "added": added,
        "files": files,
    }


def _title(entry: Path, videos: list[Path], media_cache: dict) -> dict:
    files = [_file(path, entry.parent, media_cache) for path in videos]
    kind = "show" if any(file["episode"] is not None for file in files) else "movie"
    files.sort(
        key=lambda file: (
            (
                file["episode"] is None,
                file["season"] if file["season"] is not None else 0,
                file["episode"] if file["episode"] is not None else 0,
                file["name"],
                file["path"],
            )
            if kind == "show"
            else (file["name"], file["path"])
        )
    )
    return _base(entry.name, kind, int(entry.stat().st_mtime), files)


def scan() -> list[dict]:
    """The titles on disk, newest first."""
    root = config.DOWNLOAD_DIR.resolve()
    if not root.is_dir():
        return []
    media_cache = _media_cache()
    titles = [_title(entry, videos, media_cache) for entry in sorted(root.iterdir()) if (videos := _videos(entry, root))]
    titles.sort(key=lambda title: (-title["added"], title["id"]))
    return titles


def scan_title(title_id: str) -> dict:
    found = _entry(title_id)
    if found is None:
        raise NotFound("Title not found")
    return _title(*found, _media_cache())


def _gone(row: sqlite3.Row) -> dict:
    """A title someone finished whose files are gone."""
    return _base(row["title_id"], row["kind"], int(row["added"]), [])


def _gone_title(title_id: str) -> dict | None:
    with database() as db:
        row = db.execute("SELECT * FROM watched WHERE title_id = ?", (title_id,)).fetchone()
    return _gone(row) if row else None


def known_title(title_id: str) -> dict:
    """The title on disk, else on a Watched shelf."""
    gone = _gone_title(title_id) if _entry(title_id) is None else None
    return gone or scan_title(title_id)


def _watched_at(title: dict, progress: dict) -> int | None:
    """When a title was watched: the latest finish once every movie file or episode is finished."""
    counted = [
        progress.get(file["path"]) for file in title["files"] if title["kind"] == "movie" or file["episode"] is not None
    ]
    if not counted or not all(record and record["finished"] for record in counted):
        return None
    return max(record["updated"] for record in counted)


def _last_played(title: dict, progress: dict) -> tuple[int, dict] | None:
    """The file of a title played last, by its place in the title, with its record."""
    played = [(index, progress[file["path"]]) for index, file in enumerate(title["files"]) if file["path"] in progress]
    return max(played, key=lambda play: (play[1]["updated"], play[1]["order"]), default=None)


def _resume(title: dict, progress: dict) -> str | None:
    """The file to go on with: the one played last if unfinished, else a show's next one."""
    index, record = _last_played(title, progress)
    if not record["finished"]:
        return title["files"][index]["path"]
    if title["kind"] != "show" or index + 1 >= len(title["files"]):
        return None
    return title["files"][index + 1]["path"]


def _standing(title: dict, progress: dict, added: int) -> tuple[str, tuple[int, int]]:
    """Where a DVD stands on a shelf, and since when: watched, being watched, or wanted."""
    watched = _watched_at(title, progress)
    if watched is not None:
        return "watched", (watched, 0)
    if played := _last_played(title, progress):
        return "watching", (played[1]["updated"], played[1]["order"])
    return "want", (added, 0)


def _shelf(person: str, viewer: str, snapshot: Shelves, titles: dict, progress: dict, gone: dict) -> dict:
    """A person's shelf as the viewer sees it: title ids by where each stands, latest first."""
    standing: dict[str, list] = {"want": [], "watching": [], "watched": []}
    for title_id, (added, _) in snapshot.rows.get(person, {}).items():
        title = titles.get(title_id)
        if title is None or person != viewer and snapshot.access(person, title_id) == "hidden":
            continue
        if title["files"]:
            state, since = _standing(title, progress, added)
        elif title_id in gone:
            state, since = "watched", (int(gone[title_id]["watched"]), 0)
        else:
            continue
        standing[state].append((since, title_id))
    return {
        "person": {"id": person, "name": snapshot.people[person]},
        "access": snapshot.shelf_access(person),
    } | {
        state: [title_id for since, title_id in sorted(entries, key=lambda entry: (-entry[0][0], -entry[0][1], entry[1]))]
        for state, entries in standing.items()
    }


def _view(viewer: str) -> dict:
    """The catalog as one person sees it, before TMDB's part. What another person hid from them is nowhere in it."""
    snapshot = shelves.read()
    progress = _all_progress()
    own = progress.get(viewer, {})
    titles = {title["id"]: title for title in scan()}
    library = list(titles)
    gone: dict[str, dict[str, sqlite3.Row]] = {}
    with database() as db:
        for row in db.execute("SELECT * FROM watched"):
            if row["person"] in snapshot.people and snapshot.has(row["person"], row["title_id"]):
                gone.setdefault(row["person"], {})[row["title_id"]] = row
                titles.setdefault(row["title_id"], _gone(row))
    for title_id, title in list(titles.items()):
        if snapshot.hides(viewer, title_id):
            del titles[title_id]
            continue
        bar = snapshot.bar(viewer, title_id)
        finished = gone.get(viewer, {}).get(title_id)
        title["lockedBy"] = bar.owner if bar else None
        title["access"] = snapshot.rows[viewer][title_id][1] if snapshot.has(viewer, title_id) else None
        title["together"] = snapshot.shares(viewer, title_id)
        title["watched"] = _watched_at(title, own) if title["files"] else finished and int(finished["watched"])
        for file in title["files"]:
            if record := own.get(file["path"]):
                file["progress"] = {key: record[key] for key in ("position", "duration", "finished", "updated")}
    listed = [
        _shelf(person, viewer, snapshot, titles, progress.get(person, {}), gone.get(person, {}))
        for person in sorted(snapshot.people, key=lambda person: person != viewer)
        if person == viewer or snapshot.shelf_access(person) != "hidden"
    ]
    watching = listed[0]["watching"] if viewer in snapshot.people else []
    return {
        "titles": list(titles.values()),
        "library": [title_id for title_id in library if title_id in titles],
        "shelves": listed,
        "continue": [
            {"titleId": title_id, "path": path}
            for title_id in watching
            if titles[title_id]["files"] and (path := _resume(titles[title_id], own))
        ],
    }


def _shut(title: dict) -> None:
    """Leaves of a locked title only what shows that it is there."""
    title.update(
        overview=None, backdrop=False, logo=False, runtime=None, certification=None, genres=[], crew=[], cast=[], files=[]
    )


def put_on_shelf(person: str, title_id: str) -> None:
    scan_title(title_id)
    shelves.put(person, title_id)


def set_access(person: str, title_id: str | None, access: Access) -> None:
    """Locks, hides or opens a DVD on this person's own shelf, or the whole shelf for None."""
    if title_id is not None and not shelves.read().has(person, title_id):
        raise NotFound("Not on your shelf")
    shelves.set_access(person, title_id, access)


def set_together(title_id: str, together: bool) -> None:
    scan_title(title_id)
    shelves.set_together(title_id, together)


def mark_watched(person: str, title_id: str) -> None:
    """Finishes every file of a title on disk this person has not finished, at its known duration."""
    title = scan_title(title_id)
    for file in title["files"]:
        progress = get_progress(person, Path(file["path"]))
        if progress and progress["finished"]:
            continue
        duration = (progress and progress["duration"]) or (file["media"] and file["media"]["duration"]) or 1.0
        save_progress(person, Path(file["path"]), duration, duration)


def mark_unwatched(person: str, title_id: str) -> None:
    """Clears this person's progress in every file of a title on disk."""
    title = scan_title(title_id)
    with database() as db:
        db.executemany(
            "DELETE FROM progress WHERE person = ? AND path = ?", [(person, file["path"]) for file in title["files"]]
        )


def delete_title(title_id: str) -> None:
    """Deletes a title's entry under the download directory, a loose file with its sidecars.

    It stays on the shelf of everyone who had finished it, and leaves the others'.
    """
    found = _entry(title_id)
    if found is None:
        raise NotFound("Title not found")
    entry = found[0]
    title = _title(*found, _media_cache())
    snapshot = shelves.read()
    progress = _all_progress()
    finished = [
        (person, title["id"], title["kind"], title["added"], watched)
        for person in snapshot.rows
        if snapshot.has(person, title_id) and (watched := _watched_at(title, progress.get(person, {}))) is not None
    ]
    with database() as db:
        db.executemany(
            "INSERT OR REPLACE INTO watched (person, title_id, kind, added, watched) VALUES (?, ?, ?, ?, ?)", finished
        )
    if entry.is_dir() and not entry.is_symlink():
        shutil.rmtree(entry)
    else:
        entry.unlink()
        for file in title["files"]:
            for subtitle in file["subtitles"]:
                Path(subtitle["path"]).unlink(missing_ok=True)
    paths = [(file["path"],) for file in title["files"]]
    with database() as db:
        for table in ("progress", "media", "subtitle_choices"):
            db.executemany(f"DELETE FROM {table} WHERE path = ?", paths)
        db.execute("DELETE FROM together WHERE title_id = ?", (title_id,))
        db.execute(
            "DELETE FROM shelf WHERE title_id = ? AND person NOT IN (SELECT person FROM watched WHERE title_id = ?)",
            (title_id, title_id),
        )
    logger.info("Deleted %s, freeing %d bytes", title_id, sum(file["size"] for file in title["files"]))


def _match(title_id: str) -> dict | None:
    with database() as db:
        row = db.execute("SELECT * FROM matches WHERE title_id = ?", (title_id,)).fetchone()
    return dict(row) if row else None


def _year(date: str | None) -> int | None:
    date = date or ""
    return int(date[:4]) if date[:4].isdigit() else None


def _record(title: dict, result: dict | None, *, manual: bool = False) -> dict:
    result = result or {}
    name, date = _FIELDS[title["kind"]]
    return {
        "title_id": title["id"],
        "tmdb_id": result.get("id"),
        "title": result.get(name),
        "year": _year(result.get(date)),
        "overview": result.get("overview"),
        "poster_path": result.get("poster_path"),
        "backdrop_path": result.get("backdrop_path"),
        "looked_up": time.time(),
        "metadata": None,
        "manual": int(manual),
    }


def _with_details(kind: str, match: dict, details: dict) -> dict:
    match = match | {"metadata": json.dumps(tmdb.parse_details(kind, details))}
    name, date = _FIELDS[kind]
    for source, target in {
        name: "title",
        "overview": "overview",
        "poster_path": "poster_path",
        "backdrop_path": "backdrop_path",
    }.items():
        if source in details:
            match[target] = details[source]
    if date in details:
        match["year"] = _year(details[date])
    return match


def _store(match: dict) -> dict:
    with database() as db:
        db.execute(
            f"INSERT OR REPLACE INTO matches ({', '.join(_MATCH_COLUMNS)}) "
            f"VALUES ({', '.join(':' + column for column in _MATCH_COLUMNS)})",
            match,
        )
    return match


def _season_cached(tmdb_id: int, season: int) -> bool:
    with database() as db:
        return (
            db.execute(
                "SELECT 1 FROM seasons WHERE tmdb_id = ? AND season = ? AND enriched = 1", (tmdb_id, season)
            ).fetchone()
            is not None
        )


def _save_season(tmdb_id: int, season: int, episodes: list[dict]) -> None:
    with database() as db:
        db.executemany(
            "INSERT OR REPLACE INTO episodes (tmdb_id, season, episode, title, overview, air_date, runtime, still_path) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    tmdb_id,
                    season,
                    episode["episode_number"],
                    episode.get("name"),
                    episode.get("overview") or None,
                    episode.get("air_date") or None,
                    episode.get("runtime") or None,
                    episode.get("still_path"),
                )
                for episode in episodes
            ],
        )
        db.execute("INSERT OR REPLACE INTO seasons (tmdb_id, season, enriched) VALUES (?, ?, 1)", (tmdb_id, season))


def _episodes(tmdb_id: int) -> dict:
    with database() as db:
        return {
            (row["season"], row["episode"]): dict(row)
            for row in db.execute(
                "SELECT * FROM episodes WHERE tmdb_id = ?",
                (tmdb_id,),
            )
        }


async def _enrich(title: dict, client: httpx.AsyncClient) -> None:
    match = await run_in_threadpool(_match, title["id"])
    if match is None:
        try:
            result = await tmdb.best_match(client, title["kind"], title["title"], title["year"])
            match = await run_in_threadpool(_store, _record(title, result))
        except _TMDB_FAILURES as error:
            logger.warning("TMDB search failed for %s: %s", title["id"], error)
            return
    if match["tmdb_id"] is None:
        return
    if match["metadata"] is None:
        try:
            details = await tmdb.details(client, title["kind"], match["tmdb_id"])
            match = await run_in_threadpool(_store, _with_details(title["kind"], match, details))
        except _TMDB_FAILURES as error:
            logger.warning("TMDB details failed for %s: %s", title["id"], error)
    title.update(
        title=match["title"],
        year=match["year"],
        overview=match["overview"],
        tmdbId=match["tmdb_id"],
        matched="manual" if match["manual"] else "auto",
    )
    metadata = json.loads(match["metadata"]) if match["metadata"] is not None else {}
    for key in ("runtime", "certification", "genres"):
        if key in metadata:
            title[key] = metadata[key]
    for kind in ("poster", "backdrop", "logo"):
        source = metadata.get("logo_path") if kind == "logo" else match[f"{kind}_path"]
        title[kind] = await _cache_art(client, title["id"], kind, source)
    for group in ("crew", "cast"):
        for person in metadata.get(group, []):
            profile = await _cache_art(
                client, title["id"], "profile", person["profile_path"], person=person["personId"]
            )
            title[group].append(
                {key: value for key, value in person.items() if key != "profile_path"} | {"profile": profile}
            )
    if title["kind"] == "show":
        seasons = sorted({file["season"] for file in title["files"] if file["episode"] is not None})
        for season in seasons:
            if await run_in_threadpool(_season_cached, match["tmdb_id"], season):
                continue
            try:
                episodes = await tmdb.season(client, match["tmdb_id"], season)
                await run_in_threadpool(_save_season, match["tmdb_id"], season, episodes)
            except _TMDB_FAILURES as error:
                logger.warning("TMDB season failed for %s: %s", title["id"], error)
        episodes = await run_in_threadpool(_episodes, match["tmdb_id"])
        for file in title["files"]:
            episode = episodes.get((file["season"], file["episode"]))
            if episode is not None:
                span = [episode]
                if file["lastEpisode"] is not None:
                    span += [
                        episodes.get((file["season"], number))
                        for number in range(file["episode"] + 1, file["lastEpisode"] + 1)
                    ]
                names = [part["title"] for part in span if part and part["title"]]
                runtimes = [part["runtime"] if part else None for part in span]
                file.update(
                    episodeTitle=" / ".join(dict.fromkeys(names)) or None,
                    episodeOverview=episode["overview"],
                    airDate=episode["air_date"],
                    runtime=sum(runtimes) if None not in runtimes else episode["runtime"],
                )
                file["still"] = await _cache_art(
                    client, title["id"], "still", episode["still_path"], season=file["season"], episode=file["episode"]
                )


async def _cache_art(client: httpx.AsyncClient, title_id: str, kind: str, source: str | None, **identity) -> bool:
    if not source:
        return False
    try:
        await tmdb.cache_image(client, title_id, kind, source, **identity)
    except (httpx.HTTPError, OSError) as error:
        logger.warning("TMDB %s failed for %s: %s", kind, title_id, error)
    return tmdb.art_path(title_id, kind, **identity).is_file()


def _title_lock(title_id: str) -> asyncio.Lock:
    return _title_locks.setdefault(title_id, asyncio.Lock())


async def catalog(person: str) -> dict:
    """The titles this person may see, the library on disk, both shelves and what they are in the middle of."""
    view = await run_in_threadpool(_view, person)
    if config.TMDB_TOKEN and view["titles"]:
        async with tmdb.client() as client:
            for title in view["titles"]:
                async with _title_lock(title["id"]):
                    await _enrich(title, client)
    for title in view["titles"]:
        if title["lockedBy"]:
            _shut(title)
    return view


def _known(title_id: str) -> bool:
    return _entry(title_id) is not None or _gone_title(title_id) is not None


def artwork(
    title_id: str, kind: str, *, person: int | None = None, season: int | None = None, episode: int | None = None
) -> Path | None:
    if not config.TMDB_TOKEN:
        return None
    if not _known(title_id):
        return None
    found = _entry(title_id)
    match = _match(title_id)
    if not match or match["tmdb_id"] is None:
        return None
    metadata = json.loads(match["metadata"]) if match["metadata"] is not None else {}
    identity = {}
    if kind in ("poster", "backdrop"):
        source = match[f"{kind}_path"]
    elif kind == "logo":
        source = metadata.get("logo_path")
    elif kind == "profile":
        people = metadata.get("cast", []) + metadata.get("crew", [])
        source = next((member["profile_path"] for member in people if member["personId"] == person), None)
        identity = {"person": person}
    elif kind == "still":
        if not any(
            (parsed := parse_name(path.name))
            and parsed.episode is not None
            and (parsed.season, parsed.episode) == (season, episode)
            for path in (found[1] if found else [])
        ):
            return None
        record = _episodes(match["tmdb_id"]).get((season, episode))
        source = record["still_path"] if record else None
        identity = {"season": season, "episode": episode}
    else:
        return None
    path = tmdb.art_path(title_id, kind, **identity)
    return path if source and path.is_file() else None


def _candidate(kind: str, result: dict) -> dict:
    name, date = _FIELDS[kind]
    return {
        "tmdbId": result["id"],
        "title": result.get(name) or "",
        "year": _year(result.get(date)),
        "overview": result.get("overview") or None,
        "poster_path": result.get("poster_path"),
    }


def _save_candidates(title_id: str, candidates: list[dict]) -> None:
    with database() as db:
        db.execute("DELETE FROM candidates WHERE title_id = ?", (title_id,))
        db.executemany(
            "INSERT OR REPLACE INTO candidates (title_id, tmdb_id, poster_path) VALUES (?, ?, ?)",
            [(title_id, candidate["tmdbId"], candidate["poster_path"]) for candidate in candidates],
        )


async def search_candidates(title_id: str, query: str | None = None) -> list[dict]:
    """TMDB candidates for a manual match; the latest search decides which posters are served."""
    title = await run_in_threadpool(known_title, title_id)
    if not (query and query.strip()):
        match = await run_in_threadpool(_match, title_id)
        query = match["title"] if match and match["tmdb_id"] is not None and match["title"] else title["title"]
    async with tmdb.client() as client:
        try:
            results = await tmdb.search(client, title["kind"], query.strip())
            candidates = [_candidate(title["kind"], result) for result in results[:10]]
        except _TMDB_FAILURES as error:
            raise TMDBError(f"search failed: {error}") from error
        await run_in_threadpool(_save_candidates, title_id, candidates)
        posters = await asyncio.gather(
            *(
                _cache_art(client, title_id, "candidate", candidate["poster_path"], tmdb_id=candidate["tmdbId"])
                for candidate in candidates
            )
        )
    await run_in_threadpool(tmdb.prune_candidates, title_id, {candidate["tmdbId"] for candidate in candidates})
    return [
        {key: value for key, value in candidate.items() if key != "poster_path"} | {"poster": poster}
        for candidate, poster in zip(candidates, posters, strict=True)
    ]


def candidate_poster(title_id: str, tmdb_id: int) -> Path | None:
    if not config.TMDB_TOKEN or not _known(title_id):
        return None
    with database() as db:
        row = db.execute(
            "SELECT poster_path FROM candidates WHERE title_id = ? AND tmdb_id = ?", (title_id, tmdb_id)
        ).fetchone()
    path = tmdb.art_path(title_id, "candidate", tmdb_id=tmdb_id)
    return path if row and row["poster_path"] and path.is_file() else None


def _replace_match(match: dict) -> None:
    tmdb.forget_art(match["title_id"])
    _store(match)


def _drop_manual(title_id: str) -> None:
    with database() as db:
        dropped = db.execute("DELETE FROM matches WHERE title_id = ? AND manual = 1", (title_id,)).rowcount
    if dropped:
        tmdb.forget_art(title_id)


async def set_match(title_id: str, tmdb_id: int) -> None:
    """Store a manual match and refetch the title's details and artwork."""
    async with _title_lock(title_id):
        title = await run_in_threadpool(known_title, title_id)
        async with tmdb.client() as client:
            try:
                details = await tmdb.details(client, title["kind"], tmdb_id)
                record = _with_details(title["kind"], _record(title, {"id": tmdb_id}, manual=True), details)
            except httpx.HTTPStatusError as error:
                if error.response.status_code == 404:
                    raise NotFound(f"TMDB has no {title['kind']} {tmdb_id}") from error
                raise TMDBError(f"details failed: {error}") from error
            except _TMDB_FAILURES as error:
                raise TMDBError(f"details failed: {error}") from error
            await run_in_threadpool(_replace_match, record)
            await _enrich(title, client)


async def drop_match(title_id: str) -> None:
    """Drop a manual match and match automatically again."""
    async with _title_lock(title_id):
        title = await run_in_threadpool(known_title, title_id)
        await run_in_threadpool(_drop_manual, title_id)
        async with tmdb.client() as client:
            await _enrich(title, client)
