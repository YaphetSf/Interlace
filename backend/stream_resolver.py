"""What a web address plays: the video's name, and what Kodi or ffmpeg has to ask the site for."""

import asyncio
import ipaddress
import json
import logging
import re
import secrets
import shutil
import socket
import sys
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx

import config

logger = logging.getLogger("interlace.stream")

DIRECT_STREAM_EXTENSIONS = {
    ".aac",
    ".flac",
    ".m3u8",
    ".m4a",
    ".m4v",
    ".mkv",
    ".mp3",
    ".mp4",
    ".mpeg",
    ".mpd",
    ".ogg",
    ".ogv",
    ".opus",
    ".ts",
    ".webm",
}

FORMATS = {
    "compatible": "best[acodec!=none][vcodec!=none]/best",
    "720p": "bestvideo[height<=720][vcodec^=avc1]+bestaudio[ext=m4a]/best[height<=720]",
    "1080p": "bestvideo[height<=1080][vcodec^=avc1]+bestaudio[ext=m4a]/best[height<=1080]",
}


class StreamResolutionError(RuntimeError):
    """The link plays nothing, in a sentence for a person."""


@dataclass(frozen=True)
class Input:
    """An address with the headers it is asked for with."""

    url: str
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Video:
    title: str
    # The site it comes from.
    source: str
    # None when the link does not say.
    quality: str | None
    # In seconds, 0 when it is not known.
    duration: float
    # One that Kodi plays as it is, or the picture and the sound apart.
    inputs: tuple[Input, ...]


def _is_public_ip(value: str) -> bool:
    ip = ipaddress.ip_address(value)
    return ip.is_global


async def validate_public_url(url: str) -> str:
    value = url.strip()
    if "://" not in value and "." in value.split("/", 1)[0]:
        value = f"https://{value}"
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise StreamResolutionError("Only links to web pages and videos play")
    if parsed.username or parsed.password:
        raise StreamResolutionError("A link with a password in it doesn't play")

    hostname = parsed.hostname.rstrip(".").lower()
    if hostname == "localhost" or hostname.endswith(".local"):
        raise StreamResolutionError("A link into a private network doesn't play")

    try:
        if not _is_public_ip(hostname):
            raise StreamResolutionError("A link into a private network doesn't play")
    except ValueError:
        loop = asyncio.get_running_loop()
        try:
            addresses = await loop.getaddrinfo(hostname, parsed.port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise StreamResolutionError(f"{hostname} can't be found") from exc
        if not addresses or any(not _is_public_ip(item[4][0]) for item in addresses):
            raise StreamResolutionError("A link into a private network doesn't play") from None

    return parsed.geturl()


def is_direct_stream_url(url: str) -> bool:
    return Path(urlparse(url).path).suffix.lower() in DIRECT_STREAM_EXTENSIONS


def kodi_address(source: Input) -> str:
    """The address as Kodi takes it, with the headers behind it. It is another one each time: one it has played before
    Kodi takes from its database, which drops what follows a ? or adds a slash."""
    # An option that Kodi keeps to itself, and only looks at for "false".
    options = source.headers | {"verifypeer": secrets.token_urlsafe(6)}
    return f"{source.url}|" + "&".join(f"{quote(key)}={quote(value)}" for key, value in options.items())


def _host(url: str) -> str:
    return urlparse(url).hostname.removeprefix("www.")


XIAOZHUKANKAN_DOMAINS = {
    "cn.xiaozhukankan.com",
    "xiaozhukankan.com",
    "www.xiaozhukankan.com",
}

_AWP1_SRC_RE = re.compile(r'<div\s+id="awp1"[^>]*data-src="([^"]+)"')
_TITLE_RE = re.compile(r"<title>([^<]+)</title>")


async def _extract_xiaozhukankan(url: str) -> Video:
    """Fetch a xiaozhukankan.com page and extract the embedded stream URL."""
    try:
        async with httpx.AsyncClient(
            timeout=config.STREAM_RESOLVE_TIMEOUT,
            follow_redirects=True,
        ) as client:
            parsed = urlparse(url)
            response = await client.get(
                url,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/141.0.0.0 Safari/537.36"
                    ),
                    "Accept": (
                        "text/html,application/xhtml+xml,application/xml;"
                        "q=0.9,*/*;q=0.8"
                    ),
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                    # The site returns 403 without a same-origin Referer.
                    "Referer": f"{parsed.scheme}://{parsed.hostname}/",
                },
            )
            response.raise_for_status()
            html = response.text
    except httpx.HTTPError as exc:
        logger.warning("%s: %r", url, exc)
        raise StreamResolutionError("xiaozhukankan.com didn't answer") from exc

    match = _AWP1_SRC_RE.search(html)
    if not match:
        raise StreamResolutionError("The link gave no video")

    # Normalise protocol-relative URLs (//host/path) to https
    stream_url = match.group(1).strip()
    if stream_url.startswith("//"):
        stream_url = f"https:{stream_url}"
    validated_url = await validate_public_url(stream_url)

    title_match = _TITLE_RE.search(html)
    title = ""
    if title_match:
        title = title_match.group(1).strip()
        # Remove the site suffix: " - 小猪看看" or just "小猪看看"
        if " - 小猪看看" in title:
            title = title[: title.rindex(" - 小猪看看")]
        elif "小猪看看" in title:
            title = title.replace("小猪看看", "").strip()
        # Extract movie name from 《TITLE》 brackets
        if title.startswith("《") and "》" in title:
            end = title.index("》")
            title = title[1:end]
        title = title.strip()

    return Video(title or _host(url), "xiaozhukankan", None, 0, (Input(validated_url),))


YFSP_DOMAINS = {
    "www.yfsp.tv",
    "yfsp.tv",
    "www.iyf.tv",
    "iyf.tv",
}


async def resolve_stream(url: str, quality: str = "1080p") -> Video:
    source_url = await validate_public_url(url)
    if is_direct_stream_url(source_url):
        return Video(_host(source_url), "direct", None, 0, (Input(source_url),))

    if urlparse(source_url).hostname in XIAOZHUKANKAN_DOMAINS:
        return await _extract_xiaozhukankan(source_url)

    if urlparse(source_url).hostname in YFSP_DOMAINS:
        # It loads its videos through API calls that need a session.
        raise StreamResolutionError("yfsp.tv and iyf.tv don't play here, cn.xiaozhukankan.com has the same")

    if quality not in FORMATS:
        raise StreamResolutionError("There is no such quality")
    info = await _ask_yt_dlp(source_url, FORMATS[quality])

    # The picture and the sound apart, each with headers and cookies of its own.
    formats = info.get("requested_formats") or [info]
    try:
        inputs = [Input(await validate_public_url(item["url"]), _headers(item)) for item in formats]
    except (KeyError, TypeError, AttributeError) as exc:
        raise StreamResolutionError("The link gave no video") from exc
    height = formats[0].get("height")
    return Video(
        title=str(info.get("title") or _host(source_url)),
        source=str(info.get("extractor_key") or info.get("extractor") or "yt-dlp"),
        quality=f"{height}p" if height else None,
        duration=float(info.get("duration") or 0),
        inputs=tuple(inputs),
    )


def _headers(item: dict) -> dict[str, str]:
    """What yt-dlp itself would ask for this one with; it keeps the cookies apart, as they were set."""
    headers = {key: str(value) for key, value in (item.get("http_headers") or {}).items()}
    if cookies := SimpleCookie(item.get("cookies")):
        headers["Cookie"] = "; ".join(f"{cookie.key}={cookie.value}" for cookie in cookies.values())
    return headers


async def _ask_yt_dlp(url: str, format_selector: str) -> dict:
    command = [sys.executable, "-m", "yt_dlp"]
    if config.YT_DLP_PATH:
        if (executable := shutil.which(config.YT_DLP_PATH)) is None:
            logger.error("There is no yt-dlp at %s", config.YT_DLP_PATH)
            raise StreamResolutionError("yt-dlp is missing on the server")
        command = [executable]
    command += [
        "--dump-single-json",
        "--no-playlist",
        "--no-warnings",
        # YouTube hands its formats to whoever runs its scripts.
        "--js-runtimes",
        "node",
        "--format",
        format_selector,
        "--referer",
        f"{urlparse(url).scheme}://{urlparse(url).netloc}/",
    ]
    if config.STREAM_COOKIES_FILE:
        command += ["--cookies", config.STREAM_COOKIES_FILE]
    if config.STREAM_IMPERSONATE:
        command += ["--impersonate", config.STREAM_IMPERSONATE]
        # Also enable impersonation for the generic extractor (e.g. sites behind Cloudflare)
        command += ["--extractor-args", "generic:impersonate"]
    process = await asyncio.create_subprocess_exec(
        *command, "--", url, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        async with asyncio.timeout(config.STREAM_RESOLVE_TIMEOUT):
            stdout, stderr = await process.communicate()
    except TimeoutError:
        raise StreamResolutionError("The site took too long to answer") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()
    if process.returncode != 0:
        logger.warning("yt-dlp: %s", stderr.decode(errors="replace").strip())
        raise StreamResolutionError("The link gave no video")
    info = json.loads(stdout)
    if not isinstance(info, dict):
        raise StreamResolutionError("The link gave no video")
    return info
