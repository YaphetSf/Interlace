"""Pictures out of the videos: a single moment of one, and the strip a place in it is looked for on."""

import asyncio
import hashlib
import json
import logging
import subprocess
from collections.abc import Callable
from pathlib import Path

from starlette.concurrency import run_in_threadpool

import config
import events
from media import probe
from store import database

logger = logging.getLogger("interlace.frames")

# A strip's pictures: how many beside and below each other, and the pixels of each.
COLUMNS, ROWS = 10, 6
WIDTH, HEIGHT = 320, 180
# Seconds one picture may take, and between two looks for a video without a strip.
LIMIT = 20
AGAIN = 60
# How many single pictures are kept.
KEPT = 200

_BLACK = b"\x10" * (WIDTH * HEIGHT) + b"\x80" * (WIDTH * HEIGHT // 2)
# One at a time: a 4K picture takes ffmpeg 320 MB.
_one = asyncio.Lock()


async def frame(video: Path, at: float) -> Path | None:
    """That moment of a video, 1280 pixels wide. None where it has no picture."""
    path = _path("frames", video, f"-{at:.1f}")
    if path.exists():
        return path
    async with _one:
        try:
            hdr = await run_in_threadpool(_hdr, video)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            logger.warning("%s can't be read: %s", video, error)
            return None
        # Frames no other frame builds on are passed over on the way there: half the work, and at most two off.
        picture = await _ffmpeg(
            "-threads", "2", "-skip_frame", "noref", "-ss", f"{at:.3f}",
            *_first_picture(video, "scale=1280:-2:reset_sar=1", hdr), "-q:v", "3", "-f", "mjpeg",
        )  # fmt: skip
        if not picture:
            return None
        _write(path, picture)
        for old in sorted(path.parent.iterdir(), key=lambda kept: kept.stat().st_mtime, reverse=True)[KEPT:]:
            old.unlink()
        return path


def strip(video: Path) -> Path:
    """Where the strip of a video is once it has been made: 60 pictures, each from the middle of its 60th."""
    return _path("strips", video)


async def keep_up(scan: Callable[[], list[dict]], busy: Callable[[], bool]) -> None:
    """Makes the strips that are missing, one after the other and only while nobody watches anything. `scan` gives the
    titles on disk."""
    seen, tried = None, set()
    while True:
        await asyncio.sleep(AGAIN)
        # What is new on the disk is news of the catalog.
        if busy() or events.revision == seen:
            continue
        try:
            revision = events.revision
            titles = await run_in_threadpool(scan)
            # What is still arriving may not be on the disk yet.
            files = [file for title in titles for file in title["files"] if file.get("download") is None]
            strips = {strip(Path(file["path"])): file for file in files}
            _drop_others(set(strips))
            for path, file in strips.items():
                if path in tried or path.exists() or file["media"] is None:
                    continue
                picture = await _make(Path(file["path"]), file["media"], busy)
                if picture is None:
                    break
                if picture:
                    _write(path, picture)
                    events.changed("catalog")
                else:
                    tried.add(path)
            else:
                seen = revision
        except Exception:
            logger.exception("Making the strips failed")


async def _make(video: Path, media: dict, busy: Callable[[], bool]) -> bytes | None:
    """The strip of a video, empty when it has no pictures. None when somebody begins to watch meanwhile."""
    count = COLUMNS * ROWS
    size = f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease:reset_sar=1:out_range=tv,pad={WIDTH}:{HEIGHT}:-1:-1"
    pictures: list[bytes] = []
    for index in range(count):
        if busy():
            return None
        at = media["duration"] * (index + 0.5) / count
        # The keyframe before it will do, which takes a fraction of the time.
        async with _one:
            picture = await _ffmpeg(
                "-threads", "1", "-noaccurate_seek", "-ss", f"{at:.3f}",
                *_first_picture(video, size, media["video"]["hdr"]), "-fps_mode", "passthrough", "-f", "rawvideo",
            )  # fmt: skip
        # A damaged spot shows what was before it.
        pictures.append(picture or (pictures[-1] if pictures else _BLACK))
    if set(pictures) == {_BLACK}:
        return b""
    return await _ffmpeg(
        "-f", "rawvideo", "-pixel_format", "yuv420p", "-video_size", f"{WIDTH}x{HEIGHT}", "-i", "pipe:0",
        "-vf", f"tile={COLUMNS}x{ROWS}", "-frames:v", "1", "-q:v", "4", "-f", "mjpeg",
        given=b"".join(pictures),
    )  # fmt: skip


def _path(folder: str, video: Path, end: str = "") -> Path:
    stat = video.stat()
    name = hashlib.sha1(f"{video}:{stat.st_size}:{stat.st_mtime_ns}".encode()).hexdigest()
    return config.DATA_DIR / folder / f"{name}{end}.jpg"


def _write(path: Path, picture: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    unfinished = path.with_suffix(".tmp")
    unfinished.write_bytes(picture)
    unfinished.replace(path)


def _drop_others(wanted: set[Path]) -> None:
    """Deletes the strips of videos that are gone."""
    folder = config.DATA_DIR / "strips"
    if folder.is_dir():
        for path in set(folder.iterdir()) - wanted:
            path.unlink()


def _hdr(video: Path) -> str | None:
    with database() as db:
        row = db.execute("SELECT metadata FROM media WHERE path = ?", (str(video),)).fetchone()
    # The catalog has not got to a file that has just arrived.
    metadata = json.loads(row["metadata"] or "null") if row else probe(video, config.MEDIA_PROBE_TIMEOUT)
    return metadata["video"]["hdr"] if metadata else None


def _first_picture(video: Path, size: str, hdr: str | None) -> list[str]:
    filters = [size]
    if hdr:
        # Down to what a JPEG can show, with HDR's white at 203 nits as its white.
        light = "arib-std-b67" if hdr == "hlg" else "smpte2084"
        filters += [
            f"zscale=tin={light}:pin=bt2020:min=bt2020nc:rin=tv:t=linear:npl=203,format=gbrpf32le",
            "tonemap=mobius:desat=0,zscale=p=bt709:t=bt709:m=bt709:r=tv",
        ]
    # V leaves out covers, which are video streams as well.
    return ["-i", str(video), "-map", "0:V:0", "-frames:v", "1", "-vf", ",".join([*filters, "format=yuv420p"])]


async def _ffmpeg(*arguments: str, given: bytes | None = None) -> bytes:
    """What ffmpeg makes, nothing when it can't. It gives way to whatever else the machine does."""
    process = await asyncio.create_subprocess_exec(
        "nice", "-n", "19", "ffmpeg", "-v", "error", *arguments, "pipe:1",
        stdin=asyncio.subprocess.DEVNULL if given is None else asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    try:
        async with asyncio.timeout(LIMIT):
            made, words = await process.communicate(given)
    except TimeoutError:
        made, words = b"", b"it took too long"
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()
    if process.returncode:
        logger.warning("ffmpeg made no picture: %s", words.decode(errors="replace").strip())
        return b""
    return made
