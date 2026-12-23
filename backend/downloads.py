"""What aria2 is fetching: the list the phones show, and how much of every file has arrived."""

import asyncio
import hashlib
import logging
import re
from contextlib import suppress
from pathlib import Path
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


def _files(download: dict) -> dict[Path, float]:
    """How much of each file has arrived. A link has none until its server has answered."""
    return {
        Path(file["path"]).resolve(): int(file["completedLength"]) / max(int(file["length"]), 1)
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
    files = list(_files(download))
    name = download.get("bittorrent", {}).get("info", {}).get("name") or (files[0].name if files else _link_name(download))
    return {
        "gid": download["gid"],
        "name": name,
        **(library.heading(files) or {"titleId": None, "title": name, "season": None}),
        "status": status,
        "total": total,
        "completed": completed,
        "progress": round(completed / total * 100, 1) if total else 0,
        "speed": speed,
        "left": (total - completed) // speed if speed and total else None,
        "is_torrent": "bittorrent" in download,
        "error": _ERRORS.get(download.get("errorCode"), download.get("errorMessage")) or None,
    }


def _arriving(downloads: list[dict]) -> dict[str, float]:
    fractions: dict[str, float] = {}
    for download in downloads:
        for path, fraction in _files(download).items():
            # It also names files it never touched: a torrent's that has not begun, or that it refused because they
            # were here. Of the same torrent added twice the one at work counts.
            if download["status"] == "active" or library.under_way(path):
                fractions[str(path)] = max(fraction, fractions.get(str(path), 0))
    return fractions


def _missing(arriving: dict[str, float]) -> set[str]:
    return {path for path, fraction in arriving.items() if fraction < 1}


def _read(downloads: list[dict]) -> tuple[list[dict], dict[str, float]]:
    return [_item(download) for download in downloads if _is_unfinished(download)], _arriving(downloads)


async def refresh() -> bool:
    """Reads aria2's list, and says whether aria2 is at work."""
    global listed
    async with _reading:
        downloads = [download for download in await aria2.downloads() if download["status"] in _STATUS]
        listed, arriving = await run_in_threadpool(_read, downloads)
        before, library.arriving = library.arriving, arriving
        if _missing(before) != _missing(arriving):
            events.changed("catalog")
            library.wake()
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
    except (httpx.HTTPError, httpx.InvalidURL):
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
    downloads = await aria2.downloads()
    download = next((download for download in downloads if download["gid"] == gid), None)
    if download is None:
        raise library.NotFound("That download is gone")
    await _end(download)
    if _is_unfinished(download):
        others = [other for other in downloads if other is not download and other["status"] in _STATUS]
        await run_in_threadpool(_delete, download, others)
        events.changed("catalog")
    # A magnet link may have been found out since the phone saw it.
    for follower in download.get("followedBy", []):
        await remove(follower)
    _wake()


async def drop(title_id: str) -> None:
    """Ends the downloads that have the files of a title open, which is about to be deleted."""
    if not library.under_way(config.DOWNLOAD_DIR.resolve() / title_id):
        return
    for download in await aria2.downloads():
        titles = {library.title_of(str(path)) for path in _files(download)}
        if download["status"] in _STATUS and title_id in titles:
            await _end(download)
            await run_in_threadpool(_delete_torrent, download)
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


def _delete(download: dict, others: list[dict]) -> None:
    library.delete_download(set(_files(download)) - {path for other in others for path in _files(other)})
    if not any(other.get("infoHash") == download.get("infoHash") for other in others):
        _delete_torrent(download)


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
    except (ValueError, RecursionError):
        pass
    return None
