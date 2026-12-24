"""What aria2 is fetching: the list the phones show, and what the catalog can count on before it is here."""

import asyncio
import hashlib
import logging
import re
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote, urlsplit

import httpx
from starlette.concurrency import run_in_threadpool

import config
import events
import library
from aria2_client import Aria2, Aria2Away, Aria2Refused

logger = logging.getLogger("interlace.downloads")
aria2 = Aria2()
# The unfinished downloads, as last read.
listed: list[dict] = []
# Held while the list is read and while a download is ended, so that nobody reads back in what is being deleted.
_reading = asyncio.Lock()
_awake: asyncio.Event | None = None
# Its other two, complete and removed, are over.
_STATUS = {"active": "downloading", "waiting": "waiting", "paused": "paused", "error": "failed"}
# What aria2 says of these is for whoever runs it. Of the others a person gets its words.
_ERRORS = {
    "3": "There is nothing behind that link",
    "9": "The disk is full",
    "12": "It is already being downloaded",
    "13": "It is already here",
}
_LENGTH = re.compile(rb"(\d+):")
# What aria2 puts before the name a magnet link gives, while it asks others what the link stands for.
_LOOKUP = "[METADATA]"


class Refused(ValueError):
    """What was asked for cannot be done, in a sentence for whoever asked."""


class _File(NamedTuple):
    # In bytes, 0 as long as its server has not said.
    size: int
    # How much of it has arrived, 0 to 1.
    share: float


def _is_unfinished(download: dict) -> bool:
    # One that only seeds has all it came for.
    whole = download["completedLength"] == download["totalLength"] != "0" and not _is_lookup(download)
    return download["status"] == "error" or download["status"] in _STATUS and not whole


def _is_lookup(download: dict) -> bool:
    """Whether this only asks others what a magnet link stands for."""
    return download["files"][0]["path"].startswith(_LOOKUP)


def _link_name(download: dict) -> str:
    """What a link calls the thing it stands for, while nobody has answered for it."""
    file = download["files"][0]
    if _is_lookup(download):
        name = file["path"].removeprefix(_LOOKUP)
        # A link that gives no name has its hash there.
        return "Magnet link" if name in ("", download["infoHash"]) else name.replace("+", " ")
    link = urlsplit(file["uris"][0]["uri"] if file["uris"] else "")
    return unquote(link.path).rstrip("/").rsplit("/", 1)[-1] or link.hostname or download["gid"]


def _files(download: dict) -> dict[Path, _File]:
    """What a download brings. A link has no files until its server has answered."""
    return {
        Path(file["path"]).resolve(): _File(size := int(file["length"]), int(file["completedLength"]) / max(size, 1))
        for file in download["files"]
        if file["path"] and not _is_lookup(download)
    }


def _item(download: dict) -> dict:
    total, completed = int(download["totalLength"]), int(download["completedLength"])
    # A paused one keeps the speed it had for a while.
    speed = int(download["downloadSpeed"]) if download["status"] == "active" else 0
    status = _STATUS[download["status"]]
    if _is_lookup(download):
        # What comes meanwhile is only the list of its files.
        total = completed = speed = 0
        status = "waiting" if status == "downloading" else status
    files = _files(download)
    videos = library.in_order({path: file.size for path, file in files.items()})
    first = next(iter(files), None)
    name = download.get("bittorrent", {}).get("info", {}).get("name") or (first.name if first else _link_name(download))
    return {
        "gid": download["gid"],
        "name": name,
        **(library.heading(videos) or {"titleId": None, "title": name, "season": None}),
        "status": status,
        "total": total,
        "completed": completed,
        "progress": round(completed / total * 100, 1) if total else 0,
        "speed": speed,
        "left": (total - completed) // speed if speed and total else None,
        "files": [{"path": str(path), "size": files[path].size, "share": files[path].share} for path in videos],
        "is_torrent": "bittorrent" in download,
        "error": _ERRORS.get(download.get("errorCode"), download.get("errorMessage")) or None,
    }


def _own(download: dict) -> dict[Path, _File]:
    """The files a download writes or is still to write. aria2 also names those it never will: a torrent's that were
    here before it, and what one that has failed had not begun."""

    def is_own(path: Path) -> bool:
        return library.begun(path) if path.exists() else download["status"] != "error"

    # One at work has found none here before it.
    return {path: file for path, file in _files(download).items() if download["status"] == "active" or is_own(path)}


def _read(downloads: list[dict]) -> tuple[list[dict], dict[str, _File]]:
    files: dict[str, _File] = {}
    for download in downloads:
        for path, file in _own(download).items():
            # Of the same torrent added twice the one at work counts.
            files[str(path)] = max(file, files.get(str(path), file))
    return [_item(download) for download in downloads if _is_unfinished(download)], files


def _missing(arriving: dict[str, float]) -> set[str]:
    return {path for path, share in arriving.items() if share < 1}


async def _take(downloads: list[dict], changed: bool = False) -> None:
    """Has the phones and the catalog go by these downloads. `changed` when the catalog is another in any case."""
    global listed
    listed, files = await run_in_threadpool(_read, downloads)
    before = library.arriving
    # The sizes come first: whoever finds a file that is arriving looks for its size next.
    library.sizes = {path: file.size for path, file in files.items() if file.size}
    library.arriving = {path: file.share for path, file in files.items()}
    if changed or _missing(before) != _missing(library.arriving):
        events.changed("catalog")
        library.wake()


async def refresh() -> bool:
    """Reads aria2's list, and says whether aria2 is at work."""
    async with _reading:
        downloads = [download for download in await aria2.downloads() if download["status"] in _STATUS]
        await _take(downloads)
    return any(download["status"] in ("active", "waiting") and _is_unfinished(download) for download in downloads)


async def watch() -> None:
    """Reads the list every 2 s while aria2 is at work, else every 30 s and when woken, and tells whoever shows it."""
    global _awake
    _awake = asyncio.Event()
    told: list[dict] | None = []
    away = False
    while True:
        _awake.clear()
        busy = False
        try:
            busy = await refresh()
            away = False
            # Not in refresh: a phone that is told may ask for the list, and that is no news.
            if listed != told:
                told = listed
                events.changed("downloads")
        except (Aria2Away, Aria2Refused) as error:
            if not away:
                logger.warning("aria2 gives no list: %s", error)
            # Whoever comes meanwhile goes without a list, so it is news once aria2 is back.
            told, away = None, True
        except Exception:
            logger.exception("Reading the downloads failed")
        with suppress(TimeoutError):
            await asyncio.wait_for(_awake.wait(), 2 if busy else 30)


def _wake() -> None:
    if _awake is not None:
        _awake.set()


async def _ask(request, otherwise: str):
    """What aria2 answers. Why it refuses is for the log; whoever asked gets a sentence."""
    try:
        answer = await request
    except Aria2Refused as error:
        logger.warning("aria2 refused: %s", error)
        if "is not found" in str(error):
            raise library.NotFound("That download is gone") from error
        raise Refused(otherwise) from error
    _wake()
    return answer


async def _is_page(uri: str) -> bool:
    """Whether a web page is behind a link, which aria2 would fetch like any file. It is one only when its server says
    so; of a server that doesn't answer aria2 will find out why."""
    if not uri.lower().startswith(("http://", "https://")):
        return False
    try:
        async with httpx.AsyncClient(follow_redirects=True) as client, client.stream("GET", uri) as answer:
            kind, use = (answer.headers.get(name, "").lower() for name in ("content-type", "content-disposition"))
    except httpx.HTTPError, httpx.InvalidURL:
        return False
    # Many a script says of every file it hands out that it is a page.
    return answer.is_success and kind.startswith("text/html") and not use.startswith("attachment")


async def add(uri: str) -> str:
    if await _is_page(uri):
        raise Refused("That is a web page, not a file")
    return await _ask(aria2.add_uri(uri), "That isn't a link to download")


async def add_torrent(torrent: bytes) -> str:
    # aria2 leaves what it is given in the downloads folder, also when it refuses it.
    if info_hash(torrent) is None:
        raise Refused("That isn't a torrent file")
    return await _ask(aria2.add_torrent(torrent), "That isn't a torrent file")


async def pause(gid: str) -> None:
    await _ask(aria2.pause(gid), "It can't be paused now")


async def resume(gid: str) -> None:
    await _ask(aria2.unpause(gid), "It can't go on now")


async def remove(gid: str) -> None:
    """Ends a download and deletes what had arrived of it; a finished one only leaves aria2's list."""
    async with _reading:
        others = {download["gid"]: download for download in await aria2.downloads()}
        if gid not in others:
            raise library.NotFound("That download is gone")
        gids, ended = [gid], []
        while gids:
            if download := others.pop(gids.pop(), None):
                await _end(download)
                ended.append(download)
                # A magnet link may have been found out since the phone saw it.
                gids += download.get("followedBy", [])
        await _delete([download for download in ended if _is_unfinished(download)], list(others.values()))
    _wake()


async def drop(title_id: str) -> None:
    """Ends the downloads of a title that is about to be deleted, and deletes what they brought of it."""
    top = config.DOWNLOAD_DIR.resolve() / title_id
    # One whose files were here before it writes nothing now, but would once they are gone.
    if not library.under_way(top) and all(item["titleId"] != title_id for item in listed):
        return
    async with _reading:
        ended, others = [], []
        for download in await aria2.downloads():
            of_it = any(path == top or top in path.parents for path in _files(download))
            (ended if of_it and download["status"] in _STATUS else others).append(download)
        for download in ended:
            await _end(download)
        # Whoever deletes the title meets the same trouble again, and can say so.
        with suppress(OSError):
            await _delete(ended, others)
    _wake()


async def _end(download: dict) -> None:
    gid = download["gid"]
    # It refuses what it has let go of by itself.
    with suppress(Aria2Refused):
        if download["status"] in ("active", "waiting", "paused"):
            await aria2.force_remove(gid)
            # One at work first writes down how far it was, then closes its files. The others are gone at once.
            with suppress(TimeoutError):
                async with asyncio.timeout(3):
                    while await aria2.status(gid) == "active":
                        await asyncio.sleep(0.05)
        await aria2.forget(gid)


async def _delete(downloads: list[dict], others: list[dict]) -> None:
    """Deletes what downloads that have ended brought. The others are all there is then."""
    others = [other for other in others if other["status"] in _STATUS]
    try:
        await run_in_threadpool(_delete_files, downloads, others)
    finally:
        await _take(others, changed=bool(downloads))


def _delete_files(downloads: list[dict], others: list[dict]) -> None:
    for download in downloads:
        if not any(other.get("infoHash") == download.get("infoHash") for other in others):
            _delete_torrent(download)
    needed = {path for other in others for path in _files(other)}
    library.delete_download({path for download in downloads for path in _own(download)} - needed)


def _delete_torrent(download: dict) -> None:
    """Deletes the torrent file aria2 keeps of a download. Its name does not say which that is."""
    if "infoHash" in download:
        for path in config.DOWNLOAD_DIR.glob("*.torrent"):
            if info_hash(path.read_bytes()) == download["infoHash"]:
                path.unlink()


def info_hash(torrent: bytes) -> str | None:
    """The hash a torrent goes by, None when this is no torrent."""

    def after(at: int) -> int:
        """Where the value that begins here ends."""
        match torrent[at : at + 1]:
            case b"i":
                return torrent.index(b"e", at) + 1
            case b"l" | b"d":
                at += 1
                while torrent[at : at + 1] != b"e":
                    at = after(at)
                return at + 1
        if (length := _LENGTH.match(torrent, at)) is None:
            raise ValueError("No value begins here")
        return length.end() + int(length[1])

    try:
        at = 1 if torrent[:1] == b"d" else len(torrent)
        while torrent[at : at + 1] != b"e":
            value = after(at)
            if torrent[at:value] == b"4:info":
                return hashlib.sha1(torrent[value : after(value)]).hexdigest()
            at = after(value)
    except ValueError, RecursionError:
        pass
    return None
