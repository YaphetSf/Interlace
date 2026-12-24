"""Library titles and their cached metadata, with everyone's bookmarks in them.

A catalog is read from the disk, from the names of the files aria2 is still to bring, and from the database. What
those lack, `keep_up` gets in the background.
"""

import asyncio
import json
import logging
import math
import re
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import get_args
from weakref import WeakValueDictionary

import httpx
from starlette.concurrency import run_in_threadpool

import auth
import bookmarks
import chinese
import config
import events
import frames
import media
import tmdb
from store import database

logger = logging.getLogger("interlace.library")
# How much has arrived of each file aria2 is writing or is still to write, and how large it will be where aria2 knows,
# both by path. Not all of them are on the disk yet. downloads.py keeps them.
arriving: dict[str, float] = {}
sizes: dict[str, int] = {}
# Fetching and manual matching of one title never interleave, and no picture is fetched twice at a time.
_title_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
_picture_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()
_awake: asyncio.Event | None = None
# Whoever goes over the titles meanwhile waits, so that no file is read twice at a time.
_probing = asyncio.Lock()
# The files there were when the background last went over the titles.
_seen: set[tuple[str, int | None]] = set()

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
# Releases number the subtitles they bring, as in 2_English.srt.
_NUMBERED = re.compile(r"(\d+)[ ._-]+(?=.)")
_DAY = 86400


class NotFound(LookupError):
    """The title, or the TMDB entry a manual match names, does not exist."""


class TMDBError(RuntimeError):
    """TMDB could not answer a matching request."""


def wake() -> None:
    """Has the background go over the titles now. To be called on the event loop."""
    if _awake is not None:
        _awake.set()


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


def title_of(file: str | None) -> str | None:
    """The title a file Kodi names belongs to; None for a stream or a file outside the library."""
    if not file or not file.startswith("/"):
        return None
    path = Path(file).resolve()
    return bookmarks.title_id(path) if config.DOWNLOAD_DIR.resolve() in path.parents else None


def _visible_file(path: Path, root: Path) -> bool:
    return root in path.resolve().parents and not any(part.startswith(".") for part in path.relative_to(root).parts)


def _is_video(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXT and not _SAMPLE.search(path.stem)


def is_title(name: str) -> bool:
    """Whether a file of this name in the downloads folder would be a title."""
    return Path(name).name == name and "\0" not in name and _is_video(Path(name)) and parse_name(name) is not None


def _coming(root: Path) -> dict[str, list[Path]]:
    """The videos aria2 is still to bring, by their title."""
    videos: dict[str, list[Path]] = {}
    for name, share in arriving.items():
        path = Path(name)
        if share < 1 and _is_video(path) and _visible_file(path, root):
            videos.setdefault(bookmarks.title_id(path), []).append(path)
    return videos


def _videos(entry: Path, coming: list[Path]) -> list[Path]:
    """The videos of an entry: those on the disk, and of those that are coming the others."""
    root = entry.parent
    if entry.name.startswith(".") or root not in entry.resolve().parents or parse_name(entry.name) is None:
        return []
    paths = entry.rglob("*") if entry.is_dir() else [entry]
    videos = [path for path in paths if _is_video(path) and _visible_file(path, root) and path.is_file()]
    if coming:
        here = {path.resolve() for path in videos}
        videos += [path for path in coming if path not in here]
    return videos


def _entry(title_id: str) -> tuple[Path, list[Path]] | None:
    """The entry a title id names and its videos, or None when the id names no title."""
    if not title_id or "\0" in title_id or Path(title_id).name != title_id:
        return None
    entry = config.DOWNLOAD_DIR.resolve() / title_id
    videos = _videos(entry, _coming(entry.parent).get(title_id, []))
    return (entry, videos) if videos else None


def _control_file(path: Path) -> Path:
    """Where aria2 keeps what is missing of a file or folder; it takes this away with the last piece."""
    return path.with_name(path.name + ".aria2")


def _top(path: Path) -> Path:
    """The entry of the title a file is in."""
    return config.DOWNLOAD_DIR.resolve() / bookmarks.title_id(path)


def begun(path: Path) -> bool:
    """Whether aria2 has a download of this file, or of the title it is in, that has begun and not ended."""
    return _control_file(path).exists() or _control_file(_top(path)).exists()


def under_way(path: Path) -> bool:
    """Whether aria2 has a download of the title this file is in, be it one that waits for its turn."""
    top = str(_top(path))
    return begun(path) or any(name == top or name.startswith(f"{top}/") for name in arriving)


def arrived(path: Path) -> float | None:
    """How much of a file has arrived; None once it is whole. What aria2 does not name, because it is away or was told
    to forget it, has only its control file to tell."""
    share = arriving.get(str(path))
    if share is None:
        share = 0.0 if begun(path) else 1.0
    return share if share < 1 else None


def sidecars(video: Path, videos: Iterable[Path]) -> list[dict]:
    """A video's subtitle files: those named after it, beside it or in a Subs folder there, and all that lie in a
    folder of its name in there, or in Subs itself when no other video is beside it. `videos` are its title's, of which
    some may not be on the disk yet."""
    root = config.DOWNLOAD_DIR.resolve()
    named = beside = sorted(video.parent.iterdir()) if video.parent.is_dir() else []
    stems = [path.stem for path in {*beside, *videos} if path.parent == video.parent and _is_video(path)]
    others: list[Path] = []
    for folder in beside:
        if folder.name.lower() in ("subs", "subtitles") and folder.is_dir():
            inside, own = sorted(folder.iterdir()), folder / video.stem
            named = named + inside
            alone = video.parent != root and len(stems) == 1
            others += (inside if alone else []) + (sorted(own.iterdir()) if own.is_dir() else [])

    def is_subtitle(path: Path) -> bool:
        return path.suffix.lower() in SUBTITLE_SUFFIXES and path.is_file() and _visible_file(path, root)

    def namesake(path: Path) -> str | None:
        """What E10's subtitle is named after is E10, though E1 begins its name as well."""
        return max((stem for stem in stems if path.name.startswith(stem)), key=len, default=None)

    def number(path: Path) -> int:
        return int(match[1]) if (match := _NUMBERED.match(path.stem)) else 0

    labels = {
        path: path.stem[len(video.stem) :].lstrip(".-_ ")
        for path in named
        # In a season's folder most are not, and the name tells without a look at the disk.
        if path.name.startswith(video.stem) and is_subtitle(path) and namesake(path) == video.stem
    }
    for path in sorted(others, key=number):
        if path not in labels and is_subtitle(path):
            label = first = _NUMBERED.sub("", path.stem, count=1)
            count = 1
            while label in labels.values():
                count += 1
                label = f"{first} {count}"
            labels[path] = label
    return [{"path": str(path.resolve()), "name": path.name, "label": label} for path, label in labels.items()]


def _numbers(name: str) -> dict:
    """Which episode a video's name says it is."""
    parsed = parse_name(name)
    if parsed is None or parsed.episode is None:
        return {"season": None, "episode": None, "lastEpisode": None}
    return {"season": parsed.season, "episode": parsed.episode, "lastEpisode": parsed.last_episode}


def _file(path: Path, videos: list[Path], media_cache: dict) -> dict:
    name, subtitles = path.name, sidecars(path, videos)
    path = path.resolve()
    share = arrived(path)
    size = 0 if share is None else sizes.get(str(path), 0)
    # One that is still to come may not be on the disk yet, nor its size be known.
    if not size and (share is None or path.exists()):
        stat = path.stat()
        size = stat.st_size
    probed = media_cache.get(str(path)) if share is None else None
    current = probed and (probed["size"], probed["mtime_ns"]) == (stat.st_size, stat.st_mtime_ns)
    return {
        "path": str(path),
        "name": name,
        "size": size,
        "download": share,
        # Neither the film nor an episode; settled once all files of the title are known.
        "extra": False,
        **_numbers(name),
        "episodeTitle": None,
        "episodeOverview": None,
        "airDate": None,
        "runtime": None,
        "still": False,
        "strip": share is None and frames.strip(path).is_file(),
        "media": json.loads(probed["metadata"]) if current and probed["metadata"] else None,
        # Settled last, as it goes by all the rest.
        "chinese": None,
        "subtitles": subtitles,
        "progress": {},
    }


def _media_cache() -> dict[str, dict]:
    with database() as db:
        return {row["path"]: dict(row) for row in db.execute("SELECT * FROM media")}


def parse_entry(title_id: str, videos: Iterable[str]) -> ParsedName | None:
    """What an entry's name says. It is no season's when its videos are of several."""
    parsed = parse_name(title_id)
    seasons = {video.season for name in videos if (video := parse_name(name)) and video.episode is not None}
    return replace(parsed, season=None) if parsed and not seasons <= {parsed.season, 0} else parsed


def in_order(files: Mapping[Path, int]) -> list[Path]:
    """Those of a download's files, each given with its size, that the catalog has as videos, and in its order."""
    root = config.DOWNLOAD_DIR.resolve()
    videos = [
        {"path": str(path), "name": path.name, "size": size, "media": None, **_numbers(path.name)}
        for path, size in files.items()
        if _is_video(path) and _visible_file(path, root) and parse_name(bookmarks.title_id(path))
    ]
    _settle(videos)
    return [Path(video["path"]) for video in videos]


def heading(videos: Sequence[Path]) -> dict | None:
    """What the catalog calls the title these videos are; None when there are none."""
    if not videos:
        return None
    title_id = bookmarks.title_id(videos[0])
    parsed = parse_entry(title_id, [path.name for path in videos])
    match = _match(title_id)
    return {"titleId": title_id, "title": match and match["title"] or parsed.title, "season": parsed.season}


def _base(title_id: str, kind: str, added: int, files: list[dict]) -> dict:
    parsed = parse_entry(title_id, [file["name"] for file in files])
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


def _settle(files: list[dict]) -> str:
    """Tells the extras of a title from the rest and puts its files in order. Gives what kind of title they make."""
    kind = "show" if any(file["episode"] is not None for file in files) else "movie"
    probed = all(file["media"] for file in files)
    lengths = [file["media"]["duration"] if probed else file["size"] for file in files]
    for file, length in zip(files, lengths, strict=True):
        # Half as long as the longest is what tells the second part of a film from a featurette.
        file["extra"] = file["episode"] is None if kind == "show" else length < max(lengths) / 2
    files.sort(
        key=lambda file: (
            file["extra"],
            # Specials come after the seasons.
            file["season"] == 0,
            file["season"] or 0,
            file["episode"] or 0,
            file["name"],
            file["path"],
        )
    )
    return kind


def _title(entry: Path, videos: list[Path], media_cache: dict, records: dict) -> dict | None:
    """None when its files go while they are being read."""
    try:
        files = [_file(path, videos, media_cache) for path in videos]
        # 0 as long as none of them is on the disk.
        added = int(max((path.stat().st_mtime for path in videos if path.exists()), default=0))
    except FileNotFoundError:
        return None
    kind = _settle(files)
    for file in files:
        if file["download"] is None and not file["extra"]:
            file["chinese"] = chinese.of(file, records)
    return _base(entry.name, kind, added, files)


def scan() -> list[dict]:
    """The titles there are, with all that aria2 is still to bring: those arriving, then the newest first."""
    root = config.DOWNLOAD_DIR.resolve()
    media_cache, records, coming = _media_cache(), chinese.records(), _coming(root)
    titles = [
        title
        for name in {entry.name for entry in root.iterdir()} | coming.keys()
        if (videos := _videos(root / name, coming.get(name, [])))
        and (title := _title(root / name, videos, media_cache, records))
    ]

    def newest_first(title: dict) -> tuple[float, str]:
        # A file still arriving is written to all the time, so its date would have two of them change places.
        unfinished = any(file["download"] is not None for file in title["files"])
        return -math.inf if unfinished else -title["added"], title["id"]

    return sorted(titles, key=newest_first)


def scan_title(title_id: str) -> dict:
    found = _entry(title_id)
    title = _title(*found, _media_cache(), chinese.records()) if found else None
    if title is None:
        raise NotFound("Title not found")
    return title


def _gone(row: sqlite3.Row) -> dict:
    """A title someone finished whose files are gone."""
    return _base(row["title_id"], row["kind"], int(row["added"]), [])


def known_title(title_id: str) -> dict:
    """The title with its files, else among the watched whose files are gone."""
    if _entry(title_id) is None:
        with database() as db:
            if row := db.execute("SELECT * FROM watched WHERE title_id = ?", (title_id,)).fetchone():
                return _gone(row)
    return scan_title(title_id)


def _episode_numbers(file: dict) -> range:
    first = file["episode"]
    return range(0) if first is None else range(first, (file["lastEpisode"] or first) + 1)


def _dress(title: dict, match: sqlite3.Row, episodes: dict) -> None:
    """Puts what TMDB said into a title, and which of its pictures are here."""
    metadata = json.loads(match["metadata"] or "{}")
    title.update(
        title=match["title"],
        year=match["year"],
        overview=match["overview"],
        tmdbId=match["tmdb_id"],
        matched="manual" if match["manual"] else "auto",
        poster=tmdb.art("poster", match["poster_path"]) is not None,
        backdrop=tmdb.art("backdrop", match["backdrop_path"]) is not None,
        logo=tmdb.art("logo", metadata.get("logo_path")) is not None,
        **{key: metadata[key] for key in ("runtime", "certification", "genres") if key in metadata},
    )
    if not title["files"]:
        # What it was matched as tells more than the name of files that are gone.
        title["season"] = metadata.get("season", title["season"])
    for group in ("crew", "cast"):
        title[group] = [
            {key: value for key, value in person.items() if key != "profile_path"}
            | {"profile": tmdb.art("profile", person["profile_path"]) is not None}
            for person in metadata.get(group, [])
        ]
    for file in title["files"]:
        span = [episodes.get((match["tmdb_id"], file["season"], number)) for number in _episode_numbers(file)]
        if not span or span[0] is None:
            continue
        names = [part["title"] for part in span if part and part["title"]]
        runtimes = [part["runtime"] if part else None for part in span]
        file.update(
            episodeTitle=" / ".join(dict.fromkeys(names)) or None,
            episodeOverview=span[0]["overview"],
            airDate=span[0]["air_date"],
            runtime=sum(runtimes) if None not in runtimes else span[0]["runtime"],
            still=tmdb.art("still", span[0]["still_path"]) is not None,
        )


def _view(viewer: str) -> dict:
    """The titles there are, then those somebody watched before their files went, each with what TMDB said about it and
    how far everyone is; and the space there is."""
    people = auth.registry.people()
    records = bookmarks.read()
    titles = {title["id"]: title for title in scan()}
    for person in people:
        for title_id, row in records.gone.get(person, {}).items():
            titles.setdefault(title_id, _gone(row))
    with database() as db:
        matches = {row["title_id"]: row for row in db.execute("SELECT * FROM matches WHERE tmdb_id IS NOT NULL")}
        episodes = {
            (row["tmdb_id"], row["season"], row["episode"]): row for row in db.execute("SELECT * FROM episodes")
        }
    for title in titles.values():
        if match := matches.get(title["id"]):
            _dress(title, match, episodes)
        title["people"] = [bookmarks.standing(person, title, records) for person in people]
        title["company"] = {
            screen: bookmarks.company(viewer, title["id"], screen, records) if viewer in people else []
            for screen in get_args(bookmarks.Screen)
        }
        title["screen"] = bookmarks.screen(viewer, title["id"], records)
        for file in title["files"]:
            for person in people:
                if mark := records.progress.get(person, {}).get(file["path"]):
                    file["progress"][person] = {key: value for key, value in mark.items() if key != "order"}
    disk = shutil.disk_usage(config.DOWNLOAD_DIR)
    return {"disk": {"free": disk.free, "total": disk.total}, "titles": list(titles.values())}


def _files_of(titles: list[dict]) -> set[tuple[str, int | None]]:
    """The files of these titles, with a size once they are whole."""
    return {
        (file["path"], file["size"] if file["download"] is None else None)
        for title in titles
        for file in title["files"]
    }


async def catalog(person: str) -> dict:
    """Every title with everyone's bookmarks in it, and who this person last watched it with."""
    # Read before the titles are, so that a change in between makes this an old catalog.
    revision = events.revision
    view = await run_in_threadpool(_view, person)
    # Files also come and go without aria2 or an upload.
    if _files_of(view["titles"]) != _seen:
        wake()
    return {"revision": revision} | view


def want(person: str, title_id: str) -> None:
    scan_title(title_id)
    bookmarks.want(person, title_id)


def remove_bookmark(person: str, title_id: str) -> None:
    bookmarks.remove(person, title_id, [file["path"] for file in known_title(title_id)["files"]])


def _finish(person: str, title_id: str, files: list[dict]) -> None:
    """Finishes these files where this person has not, each at its known duration."""
    marks = bookmarks.read().progress.get(person, {})
    durations = {}
    for file in files:
        mark = marks.get(file["path"])
        if not mark or not mark["finished"]:
            known = (mark and mark["duration"]) or (file["media"] and file["media"]["duration"])
            durations[file["path"]] = known or 1.0
    bookmarks.finish(person, title_id, durations)


def mark_watched(person: str, title_id: str) -> None:
    """Finishes every file of a title."""
    _finish(person, title_id, scan_title(title_id)["files"])


def mark_unwatched(person: str, title_id: str) -> None:
    """Puts this person back at the start of a title."""
    bookmarks.clear(person, [file["path"] for file in scan_title(title_id)["files"]])


def go_on(person: str, video: Path) -> None:
    """Has this person go on from a file: everything before it in its title is watched, it and what follows is not."""
    title_id = bookmarks.title_id(video)
    files = [file for file in scan_title(title_id)["files"] if not file["extra"]]
    paths = [file["path"] for file in files]
    if str(video) not in paths:
        raise NotFound("That file is no part of the title")
    index = paths.index(str(video))
    bookmarks.clear(person, paths[index:])
    _finish(person, title_id, files[:index])


def _remove(path: Path) -> None:
    """Deletes a file, and the folders below the download directory it leaves empty."""
    path.unlink(missing_ok=True)
    root = config.DOWNLOAD_DIR.resolve()
    # Ends at the first folder that still holds something.
    with suppress(OSError):
        for folder in path.parents:
            if root not in folder.parents:
                break
            folder.rmdir()


def _delete(title: dict, files: list[dict]) -> None:
    """Deletes files of a title with their subtitles and everyone's records of them. Without a video left the title
    goes with all that is in its folder, and stays in the catalog for everyone who had finished it. Of files that have
    not come yet there are only records."""
    entry = config.DOWNLOAD_DIR.resolve() / title["id"]
    paths = [file["path"] for file in files]
    kept = [file for file in title["files"] if file not in files]
    here = [file for file in files if Path(file["path"]).exists()]
    freed = sum(Path(file["path"]).stat().st_size for file in here)
    records = bookmarks.read()
    if kept:
        for file in here:
            _remove(Path(file["path"]))
    elif here and entry.is_dir() and not entry.is_symlink():
        shutil.rmtree(entry)
    elif here:
        entry.unlink()
    used = {subtitle["path"] for file in kept for subtitle in file["subtitles"]}
    for path in {subtitle["path"] for file in here for subtitle in file["subtitles"]} - used:
        _remove(Path(path))
    if kept:
        bookmarks.forget(paths)
    else:
        _control_file(entry).unlink(missing_ok=True)
        bookmarks.delete_title(title, records)
    chinese.forget(paths)
    with database() as db:
        db.executemany("DELETE FROM media WHERE path = ?", [(path,) for path in paths])
    names = ", ".join(file["name"] for file in files) if kept else title["id"]
    logger.info("Deleted %s, freeing %d bytes", names, freed)


def delete_title(title_id: str) -> None:
    """Deletes what there is of a title. All of it may have gone with its download already."""
    with suppress(NotFound):
        title = scan_title(title_id)
        _delete(title, title["files"])


def delete_file(video: Path) -> None:
    """Deletes a file of a title, unless it has gone with its download already."""
    if not video.exists():
        return
    title = scan_title(bookmarks.title_id(video))
    files = [file for file in title["files"] if file["path"] == str(video)]
    if not files:
        raise NotFound("Video not found")
    _delete(title, files)


def delete_subtitle(path: Path) -> None:
    """Deletes a subtitle file, and that anybody chose it."""
    videos = [
        file["path"]
        for title in scan()
        for file in title["files"]
        if any(subtitle["path"] == str(path) for subtitle in file["subtitles"])
    ]
    _remove(path)
    chinese.refuse(path)
    bookmarks.forget_subtitle(path.name, videos)
    logger.info("Deleted %s", path.name)


def delete_download(files: Iterable[Path]) -> None:
    """Deletes the files of a download, and everyone's records of its videos, which they may have before those come."""
    root = config.DOWNLOAD_DIR.resolve()
    files = {path for path in files if root in path.parents}
    for title_id in {bookmarks.title_id(path) for path in files}:
        with suppress(NotFound):
            title = scan_title(title_id)
            if videos := [file for file in title["files"] if Path(file["path"]) in files]:
                _delete(title, videos)
        _control_file(root / title_id).unlink(missing_ok=True)
    for path in files:
        _control_file(path).unlink(missing_ok=True)
        _remove(path)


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


def _season(title: dict) -> int | None:
    """The season a title is, None for a film and for a show with several."""
    return title["season"] if title["kind"] == "show" else None


def _with_details(title: dict, match: dict, details: dict) -> dict:
    metadata = tmdb.parse_details(title["kind"], details) | {"season": _season(title)}
    match = match | {"metadata": json.dumps(metadata)}
    name, date = _FIELDS[title["kind"]]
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


def _store(match: dict) -> None:
    with database() as db:
        db.execute(
            f"INSERT OR REPLACE INTO matches ({', '.join(_MATCH_COLUMNS)}) "
            f"VALUES ({', '.join(':' + column for column in _MATCH_COLUMNS)})",
            match,
        )


def _save_season(tmdb_id: int, season: int, details: dict) -> bool:
    """Keeps what TMDB said about a season's episodes, and says whether any of it is new."""
    rows = {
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
        for episode in details.get("episodes", [])
    }
    columns = "tmdb_id, season, episode, title, overview, air_date, runtime, still_path"
    with database() as db:
        known = db.execute(f"SELECT {columns} FROM episodes WHERE tmdb_id = ? AND season = ?", (tmdb_id, season))
        new = rows - {tuple(row) for row in known}
        db.executemany(f"INSERT OR REPLACE INTO episodes ({columns}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", new)
        db.execute(
            "INSERT OR REPLACE INTO seasons (tmdb_id, season, fetched) VALUES (?, ?, ?)", (tmdb_id, season, time.time())
        )
    return bool(new)


def _episodes(tmdb_id: int) -> dict:
    with database() as db:
        return {
            (row["season"], row["episode"]): dict(row)
            for row in db.execute(
                "SELECT * FROM episodes WHERE tmdb_id = ?",
                (tmdb_id,),
            )
        }


def _due_seasons(tmdb_id: int, files: list[dict]) -> set[int]:
    """The seasons to ask TMDB about: those it never was, and once a day one with an episode it has nothing about,
    or something missing that may still come."""
    now = time.time()
    with database() as db:
        fetched = dict(db.execute("SELECT season, fetched FROM seasons WHERE tmdb_id = ?", (tmdb_id,)).fetchall())
    episodes = _episodes(tmdb_id)
    month_ago = time.strftime("%Y-%m-%d", time.gmtime(now - 30 * _DAY))

    def lacking(season: int, number: int) -> bool:
        episode = episodes.get((season, number))
        if episode is None:
            return True
        complete = all(episode[key] for key in ("title", "overview", "runtime", "still_path"))
        return not complete and (episode["air_date"] or month_ago) >= month_ago

    return {
        file["season"]
        for file in files
        if file["episode"] is not None
        and (
            (asked := fetched.get(file["season"])) is None
            or asked < now - _DAY
            and any(lacking(file["season"], number) for number in _episode_numbers(file))
        )
    }


def _missing_art(title: dict, match: dict) -> set[tuple[str, str]]:
    """The pictures of a title that are not here yet, each by its kind and TMDB's name for it."""
    metadata = json.loads(match["metadata"] or "{}")
    episodes = _episodes(match["tmdb_id"])
    pictures = {
        ("poster", match["poster_path"]),
        ("backdrop", match["backdrop_path"]),
        ("logo", metadata.get("logo_path")),
        *(("profile", person["profile_path"]) for group in ("crew", "cast") for person in metadata.get(group, [])),
        *(
            ("still", episode["still_path"])
            for file in title["files"]
            if (episode := episodes.get((file["season"], file["episode"])))
        ),
    }
    return {(kind, source) for kind, source in pictures if source and tmdb.art(kind, source) is None}


async def _fetch_art(client: httpx.AsyncClient, pictures: Iterable[tuple[str, str]]) -> bool:
    """Gets pictures, eight at a time, and says whether any came."""
    limit = asyncio.Semaphore(8)

    async def fetch(kind: str, source: str) -> bool:
        async with limit, _picture_locks.setdefault((kind, source), asyncio.Lock()):
            # Whoever else has got it meanwhile tells of it.
            if tmdb.art(kind, source) is not None:
                return False
            try:
                await tmdb.fetch_art(client, kind, source)
            except (httpx.HTTPError, OSError) as error:
                logger.warning("TMDB %s %s failed: %s", kind, source, error)
                return False
        return True

    return any(await asyncio.gather(*(fetch(*picture) for picture in pictures)))


async def _ask(title: dict, match: dict | None, client: httpx.AsyncClient) -> tuple[dict, bool]:
    """Asks TMDB for what a title still lacks of its entry, details and seasons. Gives its match as it is now, and
    whether any of it is new."""
    new = False
    if match is None or match["tmdb_id"] is None and match["looked_up"] < time.time() - 7 * _DAY:
        result = await tmdb.best_match(client, title["kind"], title["title"], title["year"])
        match, new = _record(title, result), result is not None
        await run_in_threadpool(_store, match)
    if match["tmdb_id"] is None:
        return match, new
    season = _season(title)
    due = await run_in_threadpool(_due_seasons, match["tmdb_id"], title["files"])
    metadata = json.loads(match["metadata"] or "{}")
    details = None
    # Files that are gone no longer say which season they were.
    if "season" not in metadata or season in due or title["files"] and metadata["season"] != season:
        details = await tmdb.details(client, title["kind"], match["tmdb_id"])
        due |= {season} - {None}
    for number in due:
        answer = await tmdb.season(client, match["tmdb_id"], number)
        new = await run_in_threadpool(_save_season, match["tmdb_id"], number, answer) or new
        if number == season:
            details = tmdb.as_season(details, answer)
    if details is not None:
        detailed = _with_details(title, match, details)
        new = new or detailed != match
        match = detailed
        await run_in_threadpool(_store, match)
    return match, new


async def _fetch(title: dict, client: httpx.AsyncClient) -> tuple[bool, set[tuple[str, str]]]:
    """Gets what TMDB has not said of a title yet, and its cover, backdrop and logo. Gives whether it gained anything,
    and the faces and stills it still lacks."""
    before = await run_in_threadpool(_match, title["id"])
    try:
        match, new = await _ask(title, before, client)
    except _TMDB_FAILURES as error:
        logger.warning("TMDB failed for %s: %r", title["id"], error)
        # What it said until then is kept.
        match = await run_in_threadpool(_match, title["id"])
        new = match != before
    if match is None or match["tmdb_id"] is None:
        return new, set()
    missing = await run_in_threadpool(_missing_art, title, match)
    own = {(kind, source) for kind, source in missing if kind in ("poster", "backdrop", "logo")}
    return await _fetch_art(client, own) or new, missing - own


async def _fetch_whole(title: dict, client: httpx.AsyncClient) -> None:
    """Gets a title all it lacks in one go, for somebody who waits for it."""
    _, missing = await _fetch(title, client)
    await _fetch_art(client, missing)


def _title_lock(title_id: str) -> asyncio.Lock:
    return _title_locks.setdefault(title_id, asyncio.Lock())


async def _fetch_all(titles: list[dict]) -> None:
    """Gets what TMDB has not said or shown of the titles yet, four at a time. The faces and stills of one keep no other
    from its name and cover."""
    if not config.TMDB_TOKEN:
        return
    names, pictures = asyncio.Semaphore(4), asyncio.Semaphore(1)

    async def fetch(title: dict) -> None:
        try:
            async with names, _title_lock(title["id"]):
                new, missing = await _fetch(title, client)
            # Told at once when there is a cover to show, else together with the rest.
            if new and await run_in_threadpool(artwork, title["id"], "poster"):
                events.changed("catalog")
                new = False
            if missing:
                async with pictures:
                    new = await _fetch_art(client, missing) or new
            if new:
                events.changed("catalog")
        except Exception:
            logger.exception("Looking up %s failed", title["id"])

    async with tmdb.client() as client, asyncio.TaskGroup() as tasks:
        # One that an earlier round is still at would only keep the others waiting.
        for title in sorted(titles, key=lambda title: _title_lock(title["id"]).locked()):
            tasks.create_task(fetch(title))


def _probe(file: dict) -> bool:
    """Keeps what ffprobe says about a whole file, also that it can read nothing there, and says whether it told
    anything."""
    path = Path(file["path"])
    try:
        stat = path.stat()
        key = (str(path), stat.st_size, stat.st_mtime_ns)
        with database() as db:
            if db.execute("SELECT 1 FROM media WHERE path = ? AND size = ? AND mtime_ns = ?", key).fetchone():
                return False
        try:
            metadata = media.probe(path, config.MEDIA_PROBE_TIMEOUT)
        except (ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
            logger.warning("Media probe failed for %s: %s", path, error)
            metadata = None
        # A file replaced meanwhile is asked about again.
        stat = path.stat()
        if key != (str(path), stat.st_size, stat.st_mtime_ns):
            return False
    except OSError as error:
        logger.warning("Media probe failed for %s: %s", path, error)
        return False
    with database() as db:
        db.execute(
            "INSERT OR REPLACE INTO media VALUES (?, ?, ?, ?)", (*key, json.dumps(metadata) if metadata else None)
        )
    return metadata is not None


async def _probe_all(titles: list[dict]) -> None:
    limit = asyncio.Semaphore(config.MEDIA_PROBE_CONCURRENCY)

    async def probe(file: dict) -> bool:
        async with limit:
            return await run_in_threadpool(_probe, file)

    async with _probing:
        for title in titles:
            files = [file for file in title["files"] if file["media"] is None and file["download"] is None]
            if any(await asyncio.gather(*map(probe, files))):
                events.changed("catalog")


def _known_titles() -> list[dict]:
    titles = {title["id"]: title for title in scan()}
    with database() as db:
        for row in db.execute("SELECT * FROM watched"):
            titles.setdefault(row["title_id"], _gone(row))
    return list(titles.values())


async def catch_up() -> None:
    """Goes over the titles once and gets what TMDB and ffprobe have not said about them."""
    global _seen
    titles = await run_in_threadpool(_known_titles)
    _seen = _files_of(titles)
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(_probe_all(titles))
        tasks.create_task(_fetch_all(titles))


async def keep_up() -> None:
    """Catches up at the start, when woken, and every hour for what failed or may be news by then. No round waits for
    the one before it, which may be reading a large file when a new title comes."""
    global _awake, _probing
    _awake, _probing = asyncio.Event(), asyncio.Lock()

    async def go_over() -> None:
        try:
            await catch_up()
        except Exception:
            logger.exception("Going over the titles failed")

    async with asyncio.TaskGroup() as rounds:
        while True:
            _awake.clear()
            rounds.create_task(go_over())
            with suppress(TimeoutError):
                await asyncio.wait_for(_awake.wait(), 3600)


def artwork(
    title_id: str, kind: str, *, person: int | None = None, season: int | None = None, episode: int | None = None
) -> Path | None:
    """A title's picture, as the database names it: a title page asks for dozens at a time, so the disk is not read
    for them."""
    match = _match(title_id)
    if match is None or match["tmdb_id"] is None:
        return None
    metadata = json.loads(match["metadata"] or "{}")
    if kind == "still":
        source = _episodes(match["tmdb_id"]).get((season, episode), {}).get("still_path")
    elif kind == "profile":
        people = metadata.get("cast", []) + metadata.get("crew", [])
        source = next((member["profile_path"] for member in people if member["personId"] == person), None)
    elif kind == "logo":
        source = metadata.get("logo_path")
    else:
        source = match[f"{kind}_path"]
    return tmdb.art(kind, source)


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
            raise TMDBError(f"search failed: {error!r}") from error
        await run_in_threadpool(_save_candidates, title_id, candidates)
        sources = {candidate["poster_path"] for candidate in candidates} - {None}
        await _fetch_art(client, [("candidate", source) for source in sources if not tmdb.art("candidate", source)])
    return [
        {key: value for key, value in candidate.items() if key != "poster_path"}
        | {"poster": tmdb.art("candidate", candidate["poster_path"]) is not None}
        for candidate in candidates
    ]


def candidate_poster(title_id: str, tmdb_id: int) -> Path | None:
    with database() as db:
        row = db.execute(
            "SELECT poster_path FROM candidates WHERE title_id = ? AND tmdb_id = ?", (title_id, tmdb_id)
        ).fetchone()
    return tmdb.art("candidate", row["poster_path"]) if row else None


async def set_match(title_id: str, tmdb_id: int) -> None:
    """Stores a manual match with TMDB's details and pictures."""
    async with _title_lock(title_id):
        title = await run_in_threadpool(known_title, title_id)
        async with tmdb.client() as client:
            try:
                await _ask(title, _record(title, {"id": tmdb_id}, manual=True), client)
            except httpx.HTTPStatusError as error:
                if error.response.status_code == 404:
                    raise NotFound(f"TMDB has no {title['kind']} {tmdb_id}") from error
                raise TMDBError(f"details failed: {error!r}") from error
            except _TMDB_FAILURES as error:
                raise TMDBError(f"details failed: {error!r}") from error
            await _fetch_whole(title, client)


def _drop_manual(title_id: str) -> None:
    with database() as db:
        db.execute("DELETE FROM matches WHERE title_id = ? AND manual = 1", (title_id,))


async def drop_match(title_id: str) -> None:
    """Drops a manual match and matches automatically again."""
    async with _title_lock(title_id):
        title = await run_in_threadpool(known_title, title_id)
        await run_in_threadpool(_drop_manual, title_id)
        async with tmdb.client() as client:
            await _fetch_whole(title, client)
