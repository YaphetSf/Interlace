import asyncio
import codecs
import hashlib
import logging
import secrets
import shutil
import tempfile
import time
from contextlib import asynccontextmanager
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

import psutil
from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

import config
import library as catalog_library
import shelves
from aria2_client import Aria2
from auth import Device, require_device
from kodi_client import Kodi
from library import SUBTITLE_SUFFIXES as _SUBTITLE_SUFFIXES
from library import VIDEO_EXT
from shelves import Access
from stream_relay import StreamRelayError, register_relay, relay_playback_url, relay_stream
from stream_resolver import StreamResolutionError, resolve_stream
from tv_progress import TVProgress

# (timestamp, bytes_recv, bytes_sent) for network speed delta
_net_snapshot: tuple[float, int, int] | None = None

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("interlace")

_SUBTITLE_ENCODINGS = ("utf-8-sig", "gb18030", "big5", "cp1252", "latin-1")
_STREAM_SUBTITLE_TTL = 24 * 3600


def _stream_subtitle_path(name: str) -> Path:
    directory = config.UPLOAD_TMP_DIR / "subtitles"
    directory.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - _STREAM_SUBTITLE_TTL
    for old in directory.iterdir():
        if old.stat().st_mtime < cutoff:
            old.unlink(missing_ok=True)
    return directory / f"{secrets.token_hex(4)}.{name}"


def _decode_subtitle_to_utf8(raw: bytes) -> str:
    for bom, encoding in (
        (codecs.BOM_UTF32_LE, "utf-32"),
        (codecs.BOM_UTF32_BE, "utf-32"),
        (codecs.BOM_UTF16_LE, "utf-16"),
        (codecs.BOM_UTF16_BE, "utf-16"),
    ):
        if raw.startswith(bom):
            return raw.decode(encoding)

    sample = raw[:512]
    if len(sample) >= 16:
        even = sample[::2].count(0) / len(sample[::2])
        odd = sample[1::2].count(0) / len(sample[1::2])
        if odd > 0.3 and even < 0.05:
            return raw.decode("utf-16-le")
        if even > 0.3 and odd < 0.05:
            return raw.decode("utf-16-be")

    for encoding in _SUBTITLE_ENCODINGS:
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "\x00" in text:
            raise UnicodeError("Subtitle contains NUL characters")
        return text
    return raw.decode("utf-8", errors="replace")


def configure_upload_temp_dir():
    upload_tmp_dir = config.UPLOAD_TMP_DIR.resolve()
    upload_tmp_dir.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(upload_tmp_dir)
    logger.info("using upload temp dir %s", upload_tmp_dir)


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_upload_temp_dir()
    logger.info("starting interlace, version=%s", config.INTERLACE_VERSION)
    yield
    logger.info("shutting down interlace")
    await run_in_threadpool(catalog_library.close_media_probes)
    await tv_progress.close()
    await aria2.close()
    await kodi.close()


app = FastAPI(title="Interlace API", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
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


aria2 = Aria2()
kodi = Kodi()
tv_progress = TVProgress(kodi)


def _person(device: Annotated[Device, Depends(require_device)]) -> str:
    return device.name


# Whose request it is: the name of the device key.
Person = Annotated[str, Depends(_person)]


@app.exception_handler(catalog_library.NotFound)
async def not_found(request: Request, error: catalog_library.NotFound):
    return JSONResponse({"detail": str(error)}, 404)


@app.exception_handler(catalog_library.Locked)
async def locked(request: Request, error: catalog_library.Locked):
    return JSONResponse({"detail": str(error)}, 403)


@app.exception_handler(catalog_library.TMDBError)
async def tmdb_failed(request: Request, error: catalog_library.TMDBError):
    logger.warning("TMDB matching failed: %s", error)
    return JSONResponse({"detail": f"tmdb: {error}"}, 502)


def library_path(path: str, *, allow_root: bool = False) -> Path:
    resolved = Path(path).resolve()
    root = config.DOWNLOAD_DIR.resolve()
    if root not in resolved.parents and not (allow_root and resolved == root):
        raise HTTPException(403, "Access denied: Path outside download directory.")
    return resolved


def open_path(person: str, path: str) -> Path:
    """A path in the library this person may open."""
    target = library_path(path)
    catalog_library.require_path_open(person, target)
    return target


def open_video(person: str, path: str) -> Path:
    target = open_path(person, path)
    if target.suffix.lower() not in VIDEO_EXT or not target.is_file():
        raise HTTPException(404, "Video not found")
    return target


class UriIn(BaseModel):
    uri: str


class PlayIn(BaseModel):
    path: str


class StreamIn(BaseModel):
    url: str
    quality: str = "1080p"


class DeleteIn(BaseModel):
    path: str


class ProgressIn(BaseModel):
    path: str
    position: float = Field(ge=0, allow_inf_nan=False)
    duration: float = Field(ge=0, allow_inf_nan=False)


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


class AccessIn(BaseModel):
    """`id` names one DVD on the caller's shelf, none the whole shelf."""

    id: str | None = None
    access: Access


class SeekIn(BaseModel):
    percentage: float


class SkipIn(BaseModel):
    seconds: int


class IndexIn(BaseModel):
    index: int


class SubIn(BaseModel):
    value: str | int


class VolIn(BaseModel):
    level: int


class MuteIn(BaseModel):
    muted: bool


class DelayIn(BaseModel):
    direction: str  # "minus" | "plus"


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
async def list_downloads(person: Person):
    try:
        downloads = await aria2.all_downloads()
    except Exception as e:
        logger.error("aria2 list_downloads failed: %s", e)
        raise HTTPException(502, f"aria2: {e}")
    snapshot = await run_in_threadpool(shelves.read)
    # aria2 saves a download under its name, which makes it the title's id; a magnet's metadata has it too.
    return [item for item in downloads if not snapshot.hides(person, item["name"].removeprefix("[METADATA]"))]


@api.post("/api/downloads")
async def add_download(body: UriIn):
    try:
        return {"gid": await aria2.add_uri(body.uri.strip())}
    except Exception as e:
        logger.error("aria2 add_uri failed: %s", e)
        raise HTTPException(502, f"aria2: {e}")


@api.post("/api/downloads/torrent")
async def add_torrent(file: UploadFile = File(...)):
    try:
        return {"gid": await aria2.add_torrent(await file.read())}
    except Exception as e:
        logger.error("aria2 add_torrent failed: %s", e)
        raise HTTPException(502, f"aria2: {e}")


@api.post("/api/upload")
def upload_file(person: Person, path: str = Form(""), file: UploadFile = File(...)):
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
        catalog_library.require_path_open(person, target_path)

        target_path.parent.mkdir(parents=True, exist_ok=True)
        with target_path.open("wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
        return {"ok": True, "filename": str(target_path.relative_to(root))}
    except (HTTPException, catalog_library.NotFound, catalog_library.Locked):
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@api.post("/api/upload/subtitle")
async def upload_subtitle(person: Person, file: UploadFile = File(...), video_path: str | None = Form(None)):
    try:
        root = config.DOWNLOAD_DIR.resolve()
        if video_path is None:
            try:
                kodi_file = await kodi.playing_file()
            except Exception as e:
                raise HTTPException(502, f"kodi: {e}")
            if kodi_file is None:
                raise HTTPException(status_code=409, detail="Nothing is playing.")
            video_p = Path(kodi_file).resolve() if kodi_file.startswith("/") else None
            if video_p is not None and (root not in video_p.parents or not video_p.exists()):
                video_p = None
            if video_p is not None:
                open_path(person, str(video_p))
        else:
            video_p = open_path(person, video_path)
            if not video_p.exists():
                raise HTTPException(status_code=404, detail="Video file not found.")
            kodi_file = str(video_p)

        name = Path(file.filename or "").name
        sub_ext = Path(name).suffix.lower()
        if sub_ext not in _SUBTITLE_SUFFIXES:
            raise HTTPException(status_code=400, detail="Invalid subtitle format. Only .srt, .ass, .ssa, and .vtt are allowed.")

        # A library video keeps its subtitle beside it so Kodi loads it on every play.
        target_sub_path = video_p.with_suffix(sub_ext) if video_p is not None else _stream_subtitle_path(name)
        try:
            text = _decode_subtitle_to_utf8(await file.read())
        except UnicodeError as e:
            raise HTTPException(status_code=400, detail=f"Invalid subtitle encoding: {e}")
        with target_sub_path.open("wb") as buffer:
            await run_in_threadpool(buffer.write, text.encode("utf-8"))

        try:
            activated = await kodi.add_subtitle(kodi_file, str(target_sub_path))
        except Exception as e:
            logger.warning("subtitle saved but Kodi could not load %s: %s", target_sub_path, e)
            activated = False

        return {"ok": True, "filename": target_sub_path.name, "activated": activated}
    except (HTTPException, catalog_library.NotFound, catalog_library.Locked):
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@api.post("/api/downloads/{gid}/pause")
async def pause_dl(gid: str):
    try:
        await aria2.pause(gid)
    except Exception as e:
        logger.error("aria2 pause gid=%s failed: %s", gid, e)
        raise HTTPException(502, f"aria2: {e}")
    return {"ok": True}


@api.post("/api/downloads/{gid}/resume")
async def resume_dl(gid: str):
    try:
        await aria2.unpause(gid)
    except Exception as e:
        logger.error("aria2 resume gid=%s failed: %s", gid, e)
        raise HTTPException(502, f"aria2: {e}")
    return {"ok": True}


@api.delete("/api/downloads/{gid}")
async def remove_dl(gid: str):
    try:
        await aria2.remove(gid)
    except Exception as e:
        logger.error("aria2 remove gid=%s failed: %s", gid, e)
        raise HTTPException(502, f"aria2: {e}")
    return {"ok": True}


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
async def thumbnail(path: str, person: Person):
    """Serve a lazily-generated thumbnail for a video file."""
    video_path = open_path(person, path)
    if not video_path.is_file():
        raise HTTPException(status_code=404, detail="Video not found")
    result = await _generate_thumbnail(video_path)
    if result is None:
        raise HTTPException(status_code=404, detail="Thumbnail could not be generated")
    return FileResponse(result, media_type="image/jpeg")


# ---------- library ----------
@api.get("/api/library")
async def library(person: Person, path: str = ""):
    root = config.DOWNLOAD_DIR.resolve()
    target_dir = library_path(str(root / path.strip("/")), allow_root=True)
    if target_dir != root:
        open_path(person, str(target_dir))
    snapshot = shelves.read()

    items = []
    if target_dir.exists() and target_dir.is_dir():
        for p in sorted(target_dir.iterdir()):
            if target_dir == root and snapshot.bar(person, p.name):
                continue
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
async def delete_library_item(body: DeleteIn, person: Person):
    target_path = open_path(person, body.path)
    try:
        if not target_path.exists():
            raise HTTPException(status_code=404, detail="Path not found.")

        if target_path.is_dir():
            # Recursively remove the whole folder and everything inside it.
            shutil.rmtree(target_path)
        else:
            target_path.unlink()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return await catalog_library.catalog(person)


# ---------- catalog and shelves ----------
# Everything here that changes the catalog answers with it.
@api.get("/api/catalog")
async def catalog(person: Person):
    return await catalog_library.catalog(person)


@api.get("/api/art")
def art(
    id: str,
    kind: Literal["poster", "backdrop", "logo", "profile", "still"],
    viewer: Person,
    person: int | None = None,
    season: int | None = None,
    episode: int | None = None,
):
    bar = shelves.read().bar(viewer, id)
    # A locked DVD shows its cover.
    if bar and not (bar.access == "locked" and kind == "poster"):
        catalog_library.require_open(viewer, id)
    path = catalog_library.artwork(id, kind, person=person, season=season, episode=episode)
    if path is None:
        raise HTTPException(404, "Art not found")
    return FileResponse(path, media_type="image/png" if kind == "logo" else "image/jpeg")


def tmdb_configured():
    if not config.TMDB_TOKEN:
        raise HTTPException(503, "TMDB_TOKEN is not set")


@api.get("/api/catalog/search", dependencies=[Depends(tmdb_configured)])
async def catalog_search(id: str, person: Person, query: str | None = None):
    catalog_library.require_open(person, id)
    return await catalog_library.search_candidates(id, query)


@api.get("/api/catalog/poster")
def catalog_poster(id: str, person: Person, tmdb_id: int = Query(alias="tmdbId")):
    catalog_library.require_open(person, id)
    path = catalog_library.candidate_poster(id, tmdb_id)
    if path is None:
        raise HTTPException(404, "Poster not found")
    return FileResponse(path, media_type="image/jpeg")


@api.post("/api/catalog/match", dependencies=[Depends(tmdb_configured)])
async def catalog_match(body: MatchIn, person: Person):
    catalog_library.require_open(person, body.id)
    await catalog_library.set_match(body.id, body.tmdb_id)
    return await catalog_library.catalog(person)


@api.delete("/api/catalog/match", dependencies=[Depends(tmdb_configured)])
async def catalog_unmatch(body: TitleIn, person: Person):
    catalog_library.require_open(person, body.id)
    await catalog_library.drop_match(body.id)
    return await catalog_library.catalog(person)


async def changed(person: str, title_id: str, change, *args) -> dict:
    """Runs a change to a title this person may open, and answers with their catalog after it."""
    catalog_library.require_open(person, title_id)
    await run_in_threadpool(change, *args)
    return await catalog_library.catalog(person)


@api.post("/api/catalog/watched")
async def catalog_watched(body: TitleIn, person: Person):
    return await changed(person, body.id, catalog_library.mark_watched, person, body.id)


@api.delete("/api/catalog/watched")
async def catalog_unwatched(body: TitleIn, person: Person):
    return await changed(person, body.id, catalog_library.mark_unwatched, person, body.id)


@api.delete("/api/catalog/title")
async def catalog_delete(body: TitleIn, person: Person):
    try:
        return await changed(person, body.id, catalog_library.delete_title, body.id)
    except catalog_library.Locked:
        raise
    except OSError as e:
        raise HTTPException(500, str(e))


@api.post("/api/shelf")
async def shelf_put(body: TitleIn, person: Person):
    return await changed(person, body.id, catalog_library.put_on_shelf, person, body.id)


@api.delete("/api/shelf")
async def shelf_take(body: TitleIn, person: Person):
    return await changed(person, body.id, shelves.take, person, body.id)


@api.post("/api/shelf/access")
async def shelf_access(body: AccessIn, person: Person):
    await run_in_threadpool(catalog_library.set_access, person, body.id, body.access)
    return await catalog_library.catalog(person)


@api.post("/api/shelf/together")
async def shelf_together(body: TitleIn, person: Person):
    return await changed(person, body.id, catalog_library.set_together, body.id, True)


@api.delete("/api/shelf/together")
async def shelf_apart(body: TitleIn, person: Person):
    return await changed(person, body.id, catalog_library.set_together, body.id, False)


# ---------- on-device playback ----------
@api.api_route("/api/file", methods=["GET", "HEAD"])
def library_file(path: str, person: Person):
    target = open_path(person, path)
    suffix = target.suffix.lower()
    if suffix not in VIDEO_EXT | _SUBTITLE_SUFFIXES:
        raise HTTPException(403, "Access denied: Unsupported file extension.")
    if not target.is_file():
        raise HTTPException(404, "File not found")
    media_type = {
        ".mkv": "video/x-matroska",
        ".srt": "application/x-subrip",
        ".ass": "text/x-ssa",
        ".ssa": "text/x-ssa",
        ".vtt": "text/vtt",
    }.get(suffix)
    return FileResponse(target, media_type=media_type)


@api.get("/api/progress")
def get_progress(path: str, person: Person):
    record = catalog_library.get_progress(person, open_video(person, path))
    if record is None:
        raise HTTPException(404, "Progress not found")
    return record


@api.post("/api/progress")
def save_progress(body: ProgressIn, person: Person):
    return catalog_library.save_progress(person, open_video(person, body.path), body.position, body.duration)


@api.delete("/api/progress")
def delete_progress(body: DeleteIn, person: Person):
    catalog_library.delete_progress(person, open_video(person, body.path))
    return {"ok": True}


@api.get("/api/subtitle-choice")
def get_subtitle_choice(path: str, person: Person):
    return catalog_library.subtitle_choice(person, open_video(person, path))


@api.post("/api/subtitle-choice")
def save_subtitle_choice(body: SubtitleChoiceIn, person: Person):
    choice = body.subtitle.model_dump(exclude_none=True)
    return catalog_library.save_subtitle_choice(person, open_video(person, body.path), choice)


# ---------- playback ----------
@api.post("/api/play")
async def play(body: PlayIn, person: Person):
    """Plays a video on the TV, from where this person is in it, and keeps their progress from there."""
    video = open_video(person, body.path)
    logger.info("play requested: path=%r", body.path)
    try:
        await kodi.play_file(str(video))
        tv_progress.follow(person, video)
        return {"ok": True}
    except Exception as e:
        logger.error("kodi play_file failed for path=%r: %s", body.path, e)
        raise HTTPException(502, f"kodi: {e}")


@api.post("/api/stream")
async def stream(body: StreamIn):
    logger.info("stream requested: url=%r", body.url)
    try:
        resolved = await resolve_stream(body.url, body.quality)
        if resolved["mode"] == "relay":
            token = register_relay(resolved)
            playback_url = relay_playback_url(token)
        else:
            playback_url = resolved["url"]
        await kodi.play_stream(playback_url)
        return {
            "ok": True,
            "title": resolved["title"],
            "source": resolved["source"],
            "quality": resolved["quality"],
        }
    except StreamResolutionError as e:
        logger.warning("stream resolution failed for url=%r: %s", body.url, e)
        raise HTTPException(400, str(e))
    except Exception as e:
        logger.error("kodi play_stream failed for url=%r: %s", body.url, e)
        raise HTTPException(502, f"kodi: {e}")


@app.get("/api/stream/relay/{token}", dependencies=[Depends(loopback_only)])
async def stream_relay(token: str):
    async def content():
        try:
            async for chunk in relay_stream(token):
                yield chunk
        except StreamRelayError as e:
            logger.warning("stream relay failed: %s", e)

    return StreamingResponse(content(), media_type="video/x-matroska")


@app.head("/api/stream/relay/{token}", dependencies=[Depends(loopback_only)])
async def stream_relay_head(token: str):
    return Response(media_type="video/x-matroska")


@api.get("/api/player")
async def player(person: Person):
    try:
        playing = await kodi.now_playing()
    except Exception as e:
        logger.error("kodi now_playing failed: %s", e)
        raise HTTPException(502, f"kodi: {e}")
    title_id = catalog_library.title_of(playing.get("file"))
    # The controls stay everyone's; what plays is named only to those who may open it.
    if title_id and (await run_in_threadpool(shelves.read)).bar(person, title_id):
        playing |= {"title": "", "file": ""}
    return playing


@api.post("/api/player/playpause")
async def pp():
    try:
        await kodi.play_pause()
    except Exception as e:
        raise HTTPException(502, f"kodi: {e}")
    return {"ok": True}


@api.post("/api/player/stop")
async def stop():
    try:
        await kodi.stop()
    except Exception as e:
        raise HTTPException(502, f"kodi: {e}")
    return {"ok": True}


@api.post("/api/player/seek")
async def seek(body: SeekIn):
    try:
        await kodi.seek(body.percentage)
    except Exception as e:
        raise HTTPException(502, f"kodi: {e}")
    return {"ok": True}


@api.post("/api/player/skip")
async def skip(body: SkipIn):
    try:
        await kodi.skip(body.seconds)
    except Exception as e:
        raise HTTPException(502, f"kodi: {e}")
    return {"ok": True}


@api.post("/api/player/audio")
async def audio(body: IndexIn):
    try:
        await kodi.set_audio(body.index)
    except Exception as e:
        raise HTTPException(502, f"kodi: {e}")
    return {"ok": True}


@api.post("/api/player/video")
async def video(body: IndexIn):
    try:
        await kodi.set_video(body.index)
    except Exception as e:
        raise HTTPException(502, f"kodi: {e}")
    return {"ok": True}


@api.post("/api/player/subtitle")
async def subtitle(body: SubIn):
    try:
        await kodi.set_subtitle(body.value)
    except Exception as e:
        raise HTTPException(502, f"kodi: {e}")
    return {"ok": True}


@api.post("/api/player/volume")
async def volume(body: VolIn):
    try:
        await kodi.set_volume(body.level)
    except Exception as e:
        raise HTTPException(502, f"kodi: {e}")
    return {"ok": True}


@api.post("/api/player/mute")
async def mute(body: MuteIn):
    try:
        await kodi.set_mute(body.muted)
    except Exception as e:
        raise HTTPException(502, f"kodi: {e}")
    return {"ok": True}


@api.post("/api/player/subtitle-delay")
async def subtitle_delay(body: DelayIn):
    try:
        action = "subtitledelayminus" if body.direction == "minus" else "subtitledelayplus"
        await kodi.exec_action(action)
    except Exception as e:
        raise HTTPException(502, f"kodi: {e}")
    return {"ok": True}


@api.post("/api/player/audio-delay")
async def audio_delay(body: DelayIn):
    try:
        action = "audiodelayminus" if body.direction == "minus" else "audiodelayplus"
        await kodi.exec_action(action)
    except Exception as e:
        raise HTTPException(502, f"kodi: {e}")
    return {"ok": True}


app.include_router(api)
