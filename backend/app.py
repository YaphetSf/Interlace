import asyncio
import errno
import hashlib
import logging
import math
import os
import secrets
import shutil
import tempfile
import time
import unicodedata
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

import psutil
from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import ClientDisconnect

import auth
import bookmarks
import config
import downloads
import events
import frames
import library as catalog_library
import subtitles
from aria2_client import Aria2Away
from auth import Device, require_device
from kodi_client import Kodi, KodiAway, KodiRefused
from library import SUBTITLE_SUFFIXES as _SUBTITLE_SUFFIXES
from library import VIDEO_EXT
from stream_relay import StreamRelayError, relays
from stream_resolver import StreamResolutionError
from tv import TV, NotNow

# (timestamp, bytes_recv, bytes_sent) for network speed delta
_net_snapshot: tuple[float, int, int] | None = None

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
# It would write a line for every look at aria2.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("interlace")

# Seconds an upload may stand still. A phone that has gone out of reach never says so.
UPLOAD_IDLE = 300


def configure_upload_temp_dir():
    upload_tmp_dir = config.UPLOAD_TMP_DIR.resolve()
    upload_tmp_dir.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(upload_tmp_dir)
    logger.info("using upload temp dir %s", upload_tmp_dir)


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_upload_temp_dir()
    for part in config.DOWNLOAD_DIR.glob(".upload-*.part"):
        part.unlink()
    logger.info("starting interlace, version=%s", config.INTERLACE_VERSION)
    kodi.start()
    tv.start()
    background = [
        asyncio.create_task(catalog_library.keep_up()),
        asyncio.create_task(downloads.watch()),
        asyncio.create_task(frames.keep_up(catalog_library.scan, somebody_watches)),
    ]
    yield
    logger.info("shutting down interlace")
    for task in background:
        task.cancel()
    await asyncio.gather(*background, return_exceptions=True)
    await tv.close()
    await downloads.aria2.close()
    await kodi.close()


app = FastAPI(title="Interlace API", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
# It leaves ranges, films, pictures and event streams alone.
app.add_middleware(GZipMiddleware, minimum_size=1024)
api = APIRouter(dependencies=[Depends(require_device)])


def peer_address(request: Request):
    try:
        peer = ip_address(request.client.host) if request.client else None
    except ValueError:
        return None
    if isinstance(peer, IPv6Address) and peer.ipv4_mapped is not None:
        peer = peer.ipv4_mapped
    return peer


def loopback_only(request: Request):
    peer = peer_address(request)
    if peer is None or not peer.is_loopback:
        raise HTTPException(status_code=403, detail="Stream relay requires a loopback peer")


kodi = Kodi()
tv = TV(kodi)


def _person(device: Annotated[Device, Depends(require_device)]) -> str:
    return device.name


# Whose request it is: the name of the device key.
Person = Annotated[str, Depends(_person)]


@app.exception_handler(catalog_library.NotFound)
async def not_found(request: Request, error: catalog_library.NotFound):
    return JSONResponse({"detail": str(error)}, 404)


@app.exception_handler(catalog_library.TMDBError)
async def tmdb_failed(request: Request, error: catalog_library.TMDBError):
    logger.warning("TMDB matching failed: %s", error)
    return JSONResponse({"detail": "TMDB didn't answer"}, 502)


@app.exception_handler(Aria2Away)
async def aria2_away(request: Request, error: Aria2Away):
    logger.warning("aria2 does not answer: %s", error)
    return JSONResponse({"detail": "aria2 isn't running"}, 503)


@app.exception_handler(downloads.Refused)
async def refused(request: Request, error: downloads.Refused):
    return JSONResponse({"detail": str(error)}, 400)


@app.exception_handler(KodiAway)
async def kodi_away(request: Request, error: KodiAway):
    return JSONResponse({"detail": "Kodi isn't running"}, 503)


@app.exception_handler(KodiRefused)
async def kodi_refused(request: Request, error: KodiRefused):
    logger.warning("Kodi refused %s", error)
    did_not = "start it" if error.method == "Player.Open" else "do that"
    return JSONResponse({"detail": f"The TV did not {did_not}"}, 502)


@app.exception_handler(NotNow)
async def not_now(request: Request, error: NotNow):
    return JSONResponse({"detail": str(error)}, 409)


@app.exception_handler(StreamResolutionError)
async def no_video(request: Request, error: StreamResolutionError):
    return JSONResponse({"detail": str(error)}, 400)


@app.exception_handler(StreamRelayError)
async def no_stream(request: Request, error: StreamRelayError):
    return JSONResponse({"detail": str(error)}, 502)


def library_path(path: str, *, allow_root: bool = False) -> Path:
    resolved = Path(path).resolve()
    root = config.DOWNLOAD_DIR.resolve()
    if root not in resolved.parents and not (allow_root and resolved == root):
        raise HTTPException(403, "Access denied: Path outside download directory.")
    return resolved


def library_video(path: str) -> Path:
    target = library_path(path)
    if target.suffix.lower() not in VIDEO_EXT or not target.is_file():
        raise HTTPException(404, "Video not found")
    return target


def whole_video(path: str) -> Path:
    target = library_video(path)
    if catalog_library.arrived(target) is not None:
        raise HTTPException(409, "Still downloading")
    return target


def viewers(people: list[str], person: str) -> list[str]:
    """Who is watching: those named, or whoever asks."""
    if unknown := set(people) - set(auth.registry.people()) - {person}:
        raise HTTPException(422, f"Nobody here is {', '.join(sorted(unknown))}")
    return list(dict.fromkeys(people)) or [person]


class UriIn(BaseModel):
    uri: str


class PlayIn(BaseModel):
    """`people` are who is watching, the last to watch the title on the TV when none are named; `position` is
    where to start, where they are in the file when it is not given."""

    path: str
    people: list[str] = []
    position: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class StreamIn(BaseModel):
    url: str
    quality: str = "1080p"


class PathIn(BaseModel):
    path: str


class ProgressIn(BaseModel):
    path: str
    position: float = Field(ge=0, allow_inf_nan=False)
    duration: float = Field(ge=0, allow_inf_nan=False)
    people: list[str] = []
    # One opening of the file, named by the player.
    sitting: str = Field(min_length=1, max_length=64)


class PeopleIn(BaseModel):
    people: list[str] = Field(min_length=1)


class SubtitleOff(BaseModel):
    kind: Literal["off"]


class SubtitleSidecar(BaseModel):
    kind: Literal["sidecar"]
    label: str
    name: str | None = None


class SubtitleStream(BaseModel):
    kind: Literal["stream"]
    index: int = Field(ge=0)
    language: str | None = None


class SubtitleChoiceIn(BaseModel):
    path: str
    subtitle: Annotated[SubtitleOff | SubtitleSidecar | SubtitleStream, Field(discriminator="kind")]


class MatchIn(BaseModel):
    id: str
    tmdb_id: int = Field(alias="tmdbId", gt=0)


class TitleIn(BaseModel):
    id: str


class PausedIn(BaseModel):
    paused: bool


class LastIn(BaseModel):
    last: bool


class SeekIn(BaseModel):
    percentage: float = Field(ge=0, allow_inf_nan=False)


class SkipIn(BaseModel):
    seconds: int


class IndexIn(BaseModel):
    index: int


class SubIn(BaseModel):
    value: int | Literal["off", "on", "next", "previous"]


class VolIn(BaseModel):
    level: int


class MuteIn(BaseModel):
    muted: bool


class DelayIn(BaseModel):
    """`steps` are Kodi's, 25 ms each."""

    direction: Literal["minus", "plus"]
    steps: int = Field(default=1, ge=1, le=400)


@api.get("/api/health")
async def health():
    return {"ok": True}


@api.get("/api/version")
async def version():
    return {
        "service": "interlace",
        "version": config.INTERLACE_VERSION,
    }


@api.get("/api/capabilities")
async def capabilities():
    return {
        "service": "interlace",
        "api": {
            "basePath": "/api",
        },
        "auth": "device-key",
        "lan": True,
        "connectionModes": [
            "lan",
            "private_network",
        ],
        "features": {
            "downloads": {
                "addUri": True,
                "addTorrent": True,
                "uploadFile": True,
                "pauseResumeRemove": True,
            },
            "library": {
                "scanDownloadDir": True,
                "playLocalFile": True,
            },
            "catalog": {
                "titles": True,
                "art": bool(config.TMDB_TOKEN),
                "progress": True,
                "fileStreaming": True,
            },
            "playback": {
                "streamUrl": True,
                "websiteUrlResolution": True,
                "streamQualities": ["compatible", "720p", "1080p"],
                "playPauseStop": True,
                "seek": True,
                "volume": True,
                "mute": True,
                "audioStreams": True,
                "videoStreams": True,
                "subtitles": True,
                "audioDelay": True,
                "subtitleDelay": True,
            },
            "discovery": {
                "bonjour": False,
                "manualBaseUrl": True,
            },
        },
    }


@api.get("/api/status")
async def status(request: Request):
    return {
        "ok": True,
        "service": "interlace",
        "version": config.INTERLACE_VERSION,
        "api": {
            "basePath": "/api",
            "requestBaseUrl": str(request.base_url).rstrip("/"),
        },
        "server": {
            "downloadDirConfigured": bool(config.DOWNLOAD_DIR),
            "downloadDirExists": config.DOWNLOAD_DIR.exists(),
        },
        "auth": {
            "required": True,
            "pairing": False,
            "scheme": "device-key",
        },
    }


# ---------- system stats ----------
@api.get("/api/system")
async def system_stats():
    global _net_snapshot

    cpu_percent = psutil.cpu_percent(interval=None)

    # CPU temperature — try psutil first, then ARM thermal sysfs fallback
    cpu_temp = None
    try:
        temps = psutil.sensors_temperatures()
        if temps:
            for entries in temps.values():
                for entry in entries:
                    if entry.current and entry.current > 0:
                        cpu_temp = round(entry.current, 1)
                        break
                if cpu_temp is not None:
                    break
    except Exception:
        pass

    if cpu_temp is None:
        for i in range(10):
            try:
                raw = Path(f"/sys/class/thermal/thermal_zone{i}/temp").read_text().strip()
                val = int(raw)
                cpu_temp = round(val / 1000.0 if val > 1000 else float(val), 1)
                break
            except Exception:
                continue

    mem = psutil.virtual_memory()

    net = psutil.net_io_counters()
    now = time.monotonic()
    download_speed = 0
    upload_speed = 0
    if _net_snapshot is not None:
        last_time, last_recv, last_sent = _net_snapshot
        dt = now - last_time
        if dt > 0.1:
            download_speed = max(0, int((net.bytes_recv - last_recv) / dt))
            upload_speed = max(0, int((net.bytes_sent - last_sent) / dt))
    _net_snapshot = (now, net.bytes_recv, net.bytes_sent)

    uptime = int(time.time() - psutil.boot_time())

    return {
        "cpu": {
            "percent": cpu_percent,
            "temp": cpu_temp,
        },
        "memory": {
            "total": mem.total,
            "used": mem.used,
            "free": mem.available,
            "percent": round(mem.percent, 1),
        },
        "network": {
            "download_speed": download_speed,
            "upload_speed": upload_speed,
        },
        "uptime": uptime,
    }


# ---------- downloads ----------
@api.get("/api/downloads")
async def list_downloads():
    await downloads.refresh()
    return downloads.listed


@api.post("/api/downloads")
async def add_download(body: UriIn):
    return {"gid": await downloads.add(body.uri.strip())}


@api.post("/api/downloads/torrent")
async def add_torrent(file: UploadFile = File(...)):
    return {"gid": await downloads.add_torrent(await file.read())}


@api.post("/api/downloads/{gid}/pause")
async def pause_dl(gid: str):
    await downloads.pause(gid)
    return {"ok": True}


@api.post("/api/downloads/{gid}/resume")
async def resume_dl(gid: str):
    await downloads.resume(gid)
    return {"ok": True}


@api.delete("/api/downloads/{gid}")
async def remove_dl(gid: str):
    await downloads.remove(gid)
    return {"ok": True}


# ---------- uploads ----------
@api.post("/api/upload")
def upload_file(path: str = Form(""), file: UploadFile = File(...)):
    try:
        root = config.DOWNLOAD_DIR.resolve()
        target_dir = root
        if path:
            target_dir = (root / path.strip("/")).resolve()
            # Security: Prevent directory traversal
            if root not in target_dir.parents and root != target_dir:
                raise HTTPException(status_code=403, detail="Access denied: Upload path outside download directory.")
                
        # Resolve full path inside target directory, preserving directory structure if file.filename has relative path parts
        safe_rel_path = Path(file.filename)
        # Prevent any relative directory traversal in the filename itself
        clean_parts = [part for part in safe_rel_path.parts if part not in ("..", ".", "/")]
        if not clean_parts:
            raise HTTPException(status_code=400, detail="Invalid file name.")
            
        target_path = (target_dir / Path(*clean_parts)).resolve()
        # Security check on final resolved target path
        if root not in target_path.parents:
            raise HTTPException(status_code=403, detail="Access denied: File destination outside download directory.")

        target_path.parent.mkdir(parents=True, exist_ok=True)
        with target_path.open("wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
        events.changed("catalog")
        return {"ok": True, "filename": str(target_path.relative_to(root))}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def sent_name(name: str) -> str:
    """The name of a file from a phone. Apple writes an accent as a character of its own, the rest of the world and
    TMDB with its letter."""
    return unicodedata.normalize("NFC", name)


@api.put("/api/upload")
async def upload_film(name: str, request: Request):
    """Takes a video as the body of the request. The catalog sees it once it is whole."""
    name = sent_name(name)
    if not catalog_library.is_title(name):
        raise HTTPException(422, "Only videos can be uploaded")
    if len(name.encode()) > 255:
        raise HTTPException(422, "That name is too long")
    taken = HTTPException(409, f"{name} is already there")
    full = HTTPException(507, "The disk is full")
    if (config.DOWNLOAD_DIR / name).exists():
        raise taken
    if int(request.headers.get("content-length", 0)) > shutil.disk_usage(config.DOWNLOAD_DIR).free:
        raise full
    part = config.DOWNLOAD_DIR / f".upload-{secrets.token_hex(8)}.part"
    try:
        with part.open("xb") as file:
            async with asyncio.timeout(UPLOAD_IDLE) as idle:
                async for chunk in request.stream():
                    idle.reschedule(asyncio.get_running_loop().time() + UPLOAD_IDLE)
                    await run_in_threadpool(file.write, chunk)
        # Unlike a rename it never replaces a film that came meanwhile.
        os.link(part, config.DOWNLOAD_DIR / name)
    except (ClientDisconnect, TimeoutError) as error:
        logger.warning("upload of %r broke off", name)
        raise HTTPException(400, "The upload broke off") from error
    except FileExistsError as error:
        raise taken from error
    except OSError as error:
        if error.errno == errno.ENOSPC:
            raise full from error
        raise
    finally:
        part.unlink(missing_ok=True)
    events.changed("catalog")
    catalog_library.wake()
    return {"ok": True, "filename": name}


@api.post("/api/upload/subtitle")
async def upload_subtitle(file: UploadFile = File(...), video_path: str | None = Form(None)):
    """Keeps a subtitle for a video of the library, or for what is playing, and shows it when that is on the TV."""
    name = sent_name(Path(file.filename or "").name)
    if Path(name).suffix.lower() not in _SUBTITLE_SUFFIXES:
        raise HTTPException(400, "Only .srt, .ass, .ssa and .vtt files are subtitles")
    if video_path is not None:
        video = library_video(video_path)
        playing = str(video)
    else:
        try:
            playing = await kodi.playing_file()
        except Exception as error:
            logger.warning("Kodi does not say what is playing: %s", error)
            raise HTTPException(503, "Kodi isn't running") from error
        if playing is None:
            raise HTTPException(409, "Nothing is playing")
        # A stream has no folder where its subtitle could lie.
        video = Path(playing) if catalog_library.title_of(playing) and Path(playing).is_file() else None
    try:
        path, label = await run_in_threadpool(subtitles.save, name, await file.read(), video)
    except UnicodeError as error:
        logger.warning("subtitle %r is no text: %s", name, error)
        raise HTTPException(400, "There is no text in that file") from error
    if video is not None:
        events.changed("catalog")
    try:
        activated = await kodi.add_subtitle(playing, str(path))
    except Exception as error:
        logger.warning("Kodi could not load the subtitle %s: %s", path, error)
        activated = False
    return {"ok": True, "filename": path.name, "path": str(path), "label": label, "activated": activated}


# ---------- thumbnails ----------

def _thumbnail_cache_path(video_path: Path) -> Path:
    """Return a stable cache path for a video file."""
    h = hashlib.md5(str(video_path).encode()).hexdigest()
    return config.THUMBNAIL_CACHE_DIR / f"{h}.jpg"


async def _generate_thumbnail(video_path: Path) -> Path | None:
    """Extract a frame at 15s from video_path, save as jpg. Returns cache path or None."""
    cache_path = _thumbnail_cache_path(video_path)
    if cache_path.exists():
        return cache_path
    config.THUMBNAIL_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-ss", "15", "-i", str(video_path),
            "-vframes", "1", "-q:v", "5",
            str(cache_path), "-y",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
        if proc.returncode == 0 and cache_path.exists():
            return cache_path
    except Exception:
        pass
    return None


@api.get("/api/thumbnail")
async def thumbnail(path: str):
    """Serve a lazily-generated thumbnail for a video file."""
    video_path = library_path(path)
    if not video_path.is_file():
        raise HTTPException(status_code=404, detail="Video not found")
    result = await _generate_thumbnail(video_path)
    if result is None:
        raise HTTPException(status_code=404, detail="Thumbnail could not be generated")
    return FileResponse(result, media_type="image/jpeg")


# ---------- library ----------
@api.get("/api/library")
async def library(path: str = ""):
    root = config.DOWNLOAD_DIR.resolve()
    target_dir = library_path(str(root / path.strip("/")), allow_root=True)

    items = []
    if target_dir.exists() and target_dir.is_dir():
        for p in sorted(target_dir.iterdir()):
            if p.is_dir():
                # Check recursively if the directory contains at least one video file
                def has_videos(d: Path) -> bool:
                    try:
                        for child in d.rglob("*"):
                            if child.is_file() and child.suffix.lower() in VIDEO_EXT and not child.with_name(child.name + ".aria2").exists():
                                return True
                    except Exception:
                        pass
                    return False
                
                if has_videos(p):
                    items.append(
                        {
                            "name": p.name,
                            "type": "directory",
                            "path": str(p),
                            "rel": str(p.relative_to(root)),
                        }
                    )
            elif p.is_file():
                if p.suffix.lower() not in VIDEO_EXT:
                    continue
                if p.with_name(p.name + ".aria2").exists():
                    continue  # still downloading
                items.append(
                    {
                        "name": p.name,
                        "type": "file",
                        "path": str(p),
                        "rel": str(p.relative_to(root)),
                        "size": p.stat().st_size,
                        "thumbnail": f"/api/thumbnail?path={quote(str(p))}",
                    }
                )
    # Calculate disk usage using shutil
    total, used, free = shutil.disk_usage(root) if root.exists() else (0, 0, 0)
    percent = round((used / total) * 100, 1) if total > 0 else 0.0
    return {
        "items": items,
        "disk": {
            "total": total,
            "used": used,
            "free": free,
            "percent": percent
        }
    }


@api.delete("/api/library")
async def delete_library_item(body: PathIn, person: Person):
    target_path = library_path(body.path)
    try:
        if not target_path.exists():
            raise HTTPException(status_code=404, detail="Path not found.")

        await tv.leave(target_path)
        if target_path.is_dir():
            # Recursively remove the whole folder and everything inside it.
            shutil.rmtree(target_path)
        else:
            target_path.unlink()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    events.changed("catalog")
    return await catalog_library.catalog(person)


# ---------- catalog ----------
# Everything here that changes the catalog answers with it.
@api.get("/api/catalog")
async def catalog(person: Person):
    return await catalog_library.catalog(person)


@api.get("/api/art")
def art(
    id: str,
    kind: Literal["poster", "backdrop", "logo", "profile", "still"],
    person: int | None = None,
    season: int | None = None,
    episode: int | None = None,
):
    path = catalog_library.artwork(id, kind, person=person, season=season, episode=episode)
    if path is None:
        raise HTTPException(404, "Art not found")
    return FileResponse(path, media_type="image/png" if kind == "logo" else "image/jpeg")


def tmdb_configured():
    if not config.TMDB_TOKEN:
        raise HTTPException(503, "TMDB isn't set up")


@api.get("/api/catalog/search", dependencies=[Depends(tmdb_configured)])
async def catalog_search(id: str, query: str | None = None):
    return await catalog_library.search_candidates(id, query)


@api.get("/api/catalog/poster")
def catalog_poster(id: str, tmdb_id: int = Query(alias="tmdbId")):
    path = catalog_library.candidate_poster(id, tmdb_id)
    if path is None:
        raise HTTPException(404, "Poster not found")
    return FileResponse(path, media_type="image/jpeg")


@api.post("/api/catalog/match", dependencies=[Depends(tmdb_configured)])
async def catalog_match(body: MatchIn, person: Person):
    await catalog_library.set_match(body.id, body.tmdb_id)
    events.changed("catalog")
    return await catalog_library.catalog(person)


@api.delete("/api/catalog/match", dependencies=[Depends(tmdb_configured)])
async def catalog_unmatch(body: TitleIn, person: Person):
    await catalog_library.drop_match(body.id)
    events.changed("catalog")
    return await catalog_library.catalog(person)


async def changed(person: str, change, *args) -> dict:
    """Runs a change and answers with the catalog after it."""
    await run_in_threadpool(change, *args)
    events.changed("catalog")
    return await catalog_library.catalog(person)


@api.post("/api/catalog/watched")
async def catalog_watched(body: TitleIn, person: Person):
    return await changed(person, catalog_library.mark_watched, person, body.id)


@api.delete("/api/catalog/watched")
async def catalog_unwatched(body: TitleIn, person: Person):
    return await changed(person, catalog_library.mark_unwatched, person, body.id)


@api.post("/api/catalog/place")
async def catalog_place(body: PathIn, person: Person):
    return await changed(person, catalog_library.go_on, person, library_video(body.path))


@api.delete("/api/catalog/title")
async def catalog_delete(body: TitleIn, person: Person):
    title = await run_in_threadpool(catalog_library.scan_title, body.id)
    await tv.leave(config.DOWNLOAD_DIR.resolve() / title["id"])
    await downloads.drop(title["id"])
    return await deleted(person, catalog_library.delete_title, body.id)


@api.delete("/api/catalog/file")
async def catalog_delete_file(body: PathIn, person: Person):
    video = library_video(body.path)
    title = await run_in_threadpool(catalog_library.scan_title, bookmarks.title_id(video))
    if len(title["files"]) > 1 and catalog_library.under_way(video):
        # aria2 would only write it anew.
        raise HTTPException(409, "Still downloading")
    await tv.leave(video)
    await downloads.drop(title["id"])
    return await deleted(person, catalog_library.delete_file, video)


async def deleted(person: str, delete, what) -> dict:
    try:
        return await changed(person, delete, what)
    except OSError as error:
        logger.warning("Deleting %s failed: %s", what, error)
        raise HTTPException(500, "The files could not be deleted") from error


@api.post("/api/bookmark")
async def bookmark(body: TitleIn, person: Person):
    """Makes a title the caller's before they have played it: they want to watch it."""
    return await changed(person, catalog_library.want, person, body.id)


@api.delete("/api/bookmark")
async def remove_bookmark(body: TitleIn, person: Person):
    return await changed(person, catalog_library.remove_bookmark, person, body.id)


# ---------- on-device playback ----------
class Streamed(FileResponse):
    """A file for a player, which reads it over hours."""

    # When one was last read from.
    last = -math.inf

    async def __call__(self, scope, receive, send):
        async def note(message):
            Streamed.last = time.monotonic()
            await send(message)

        await super().__call__(scope, receive, note)


def somebody_watches() -> bool:
    """Whether the TV has something on, or a phone read a video within the last minute."""
    return tv.busy or time.monotonic() - Streamed.last < 60


@api.api_route("/api/file", methods=["GET", "HEAD"])
def library_file(path: str):
    target = library_path(path)
    suffix = target.suffix.lower()
    if suffix not in VIDEO_EXT | _SUBTITLE_SUFFIXES:
        raise HTTPException(403, "Access denied: Unsupported file extension.")
    if not target.is_file():
        raise HTTPException(404, "File not found")
    media_type = {
        ".mkv": "video/x-matroska",
        # Linux takes the first for a translation file, and knows nothing of the second.
        ".ts": "video/mp2t",
        ".m2ts": "video/mp2t",
        ".srt": "application/x-subrip",
        ".ass": "text/x-ssa",
        ".ssa": "text/x-ssa",
        ".vtt": "text/vtt",
    }.get(suffix)
    return Streamed(target, media_type=media_type)


@api.get("/api/frame")
async def frame(path: str, at: Annotated[float, Query(ge=0, allow_inf_nan=False)]):
    """That second of a video as a picture, 1280 pixels wide."""
    picture = await frames.frame(library_video(path), at)
    if picture is None:
        raise HTTPException(404, "There is no picture at that second")
    return FileResponse(picture, media_type="image/jpeg")


@api.get("/api/strip")
def strip(path: str):
    """60 pictures of 320 x 180 spread over a video, ten across and six down."""
    picture = frames.strip(library_video(path))
    if not picture.is_file():
        raise HTTPException(404, "It has not been made yet")
    return FileResponse(picture, media_type="image/jpeg")


@api.get("/api/progress")
def get_progress(path: str):
    """Everyone's bookmark in a file, by person."""
    return bookmarks.progress(library_video(path))


# Whether the catalogs of the phones are about to hear where one of them is.
_progress_told: asyncio.TimerHandle | None = None


def _tell_progress() -> None:
    global _progress_told
    _progress_told = None
    events.changed("catalog")


@api.post("/api/progress")
async def save_progress(body: ProgressIn, person: Person):
    """A phone's player calls this every few seconds; whoever follows the catalog hears of it once a minute."""
    global _progress_told
    video, people = library_video(body.path), viewers(body.people, person)
    await run_in_threadpool(bookmarks.save_progress, people, video, body.position, body.duration, body.sitting)
    if _progress_told is None:
        _progress_told = asyncio.get_running_loop().call_later(60, _tell_progress)
    return {"ok": True}


@api.get("/api/subtitle-choice")
def get_subtitle_choice(path: str, person: Person):
    return bookmarks.subtitle_choice(person, library_video(path))


@api.post("/api/subtitle-choice")
def save_subtitle_choice(body: SubtitleChoiceIn, person: Person):
    choice = body.subtitle.model_dump(exclude_none=True)
    return bookmarks.save_subtitle_choice(person, library_video(body.path), choice)


# ---------- playback ----------
@api.post("/api/play")
async def play(body: PlayIn, person: Person):
    """Plays a video on the TV and keeps the bookmarks of whoever is watching."""
    video = whole_video(body.path)
    people = (
        viewers(body.people, person)
        if body.people
        else await run_in_threadpool(bookmarks.company, person, bookmarks.title_id(video), "tv")
    )
    logger.info("play requested: path=%r", body.path)
    await tv.play(people, video, body.position)
    return {"ok": True}


@api.post("/api/stream")
async def stream(body: StreamIn):
    logger.info("stream requested: url=%r", body.url)
    video = await tv.stream(body.url, body.quality)
    return {"ok": True, "title": video.title, "source": video.source, "quality": video.quality or "source"}


@app.get("/api/stream/relay/{token}", dependencies=[Depends(loopback_only)])
async def stream_relay(token: str):
    if (relay := relays.get(token)) is None:
        raise HTTPException(404, "That stream is over")
    return StreamingResponse(relay.read(), media_type="video/x-matroska")


@app.head("/api/stream/relay/{token}", dependencies=[Depends(loopback_only)])
async def stream_relay_head(token: str):
    return Response(media_type="video/x-matroska")


@api.get("/api/events", response_class=EventSourceResponse)
async def follow(request: Request) -> AsyncIterator[ServerSentEvent]:
    """The player, the downloads and the catalog's revision: each at once, and again whenever it changes."""
    async for name in events.listen():
        try:
            require_device(request)
        except HTTPException as refusal:
            # The key is gone, or no longer granted the TV. A registry that cannot be read says neither.
            if refusal.status_code != 503:
                return
        if name == "player":
            data = tv.state()
        elif name == "catalog":
            data = {"revision": events.revision}
        else:
            try:
                data = await list_downloads()
            except Exception:
                continue  # aria2 is away
        yield ServerSentEvent(event=name, data=data)


@api.get("/api/player")
async def player():
    return tv.state()


@api.post("/api/player/people")
async def player_people(body: PeopleIn, person: Person):
    """Who is watching the TV from now on."""
    await tv.watch(viewers(body.people, person))
    return {"ok": True}


@api.post("/api/player/last")
async def player_last(body: LastIn):
    """Whether the TV stops after this file."""
    await tv.stop_after_this(body.last)
    return {"ok": True}


@api.post("/api/player/paused")
async def paused(body: PausedIn):
    await tv.pause(body.paused)
    return {"ok": True}


@api.post("/api/player/playpause")
async def pp():
    await tv.pause(tv.state().get("speed") != 0)
    return {"ok": True}


@api.post("/api/player/stop")
async def stop():
    """Also calls off what is on its way to the TV."""
    await tv.stop()
    return {"ok": True}


@api.post("/api/player/seek")
async def seek(body: SeekIn):
    await tv.seek(body.percentage)
    return {"ok": True}


@api.post("/api/player/skip")
async def skip(body: SkipIn):
    await tv.skip(body.seconds)
    return {"ok": True}


@api.post("/api/player/audio")
async def audio(body: IndexIn):
    await tv.audio(body.index)
    return {"ok": True}


@api.post("/api/player/video")
async def video(body: IndexIn):
    await tv.picture(body.index)
    return {"ok": True}


@api.post("/api/player/subtitle")
async def subtitle(body: SubIn):
    await tv.subtitle(body.value)
    return {"ok": True}


@api.post("/api/player/volume")
async def volume(body: VolIn):
    await tv.volume(body.level)
    return {"ok": True}


@api.post("/api/player/mute")
async def mute(body: MuteIn):
    await tv.mute(body.muted)
    return {"ok": True}


@api.post("/api/player/subtitle-delay")
async def subtitle_delay(body: DelayIn):
    await tv.delay(f"subtitledelay{body.direction}", body.steps)
    return {"ok": True}


@api.post("/api/player/audio-delay")
async def audio_delay(body: DelayIn):
    await tv.delay(f"audiodelay{body.direction}", body.steps)
    return {"ok": True}


app.include_router(api)
