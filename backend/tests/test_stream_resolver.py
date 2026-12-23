"""What a web address plays, and what the site is asked for."""

import json

import pytest

import stream_resolver
from stream_resolver import (
    Input,
    StreamResolutionError,
    Video,
    is_direct_stream_url,
    kodi_address,
    resolve_stream,
    validate_public_url,
)


@pytest.fixture
def public(monkeypatch):
    """Every address counts as one on the internet, without asking for it."""

    async def public_url(url):
        return url

    monkeypatch.setattr(stream_resolver, "validate_public_url", public_url)


@pytest.fixture
def yt_dlp(monkeypatch, public):
    """Has yt-dlp answer with this, and gives what it was started with."""
    commands = []

    def answer(info, returncode=0, stderr=b""):
        class Process:
            async def communicate(self):
                self.returncode = returncode
                return json.dumps(info).encode(), stderr

        async def start(*command, **kwargs):
            commands.append(command)
            return Process()

        monkeypatch.setattr(stream_resolver.asyncio, "create_subprocess_exec", start)
        return commands

    monkeypatch.setattr(stream_resolver.config, "YT_DLP_PATH", "")
    return answer


def test_direct_stream_detection():
    assert is_direct_stream_url("https://cdn.example.com/live/video.m3u8?token=abc")
    assert is_direct_stream_url("https://cdn.example.com/video.mp4")
    assert not is_direct_stream_url("https://www.youtube.com/watch?v=abc")


async def test_missing_scheme_is_normalized():
    assert await validate_public_url("93.184.216.34/video.mp4") == "https://93.184.216.34/video.mp4"


@pytest.mark.parametrize(
    ("url", "words"),
    [
        ("http://127.0.0.1/video.mp4", "private network"),
        ("http://nas.local/video.mp4", "private network"),
        ("ftp://93.184.216.34/video.mp4", "Only links to web pages"),
        ("https://user:secret@93.184.216.34/video.mp4", "password"),
        ("https://www.yfsp.tv/play/1", "don't play here"),
    ],
)
async def test_links_that_do_not_play(monkeypatch, url, words):
    if "yfsp" in url:

        async def public_url(url):
            return url

        monkeypatch.setattr(stream_resolver, "validate_public_url", public_url)
    with pytest.raises(StreamResolutionError, match=words):
        await resolve_stream(url)


async def test_a_link_to_a_video_is_named_by_its_host(public):
    url = "https://www.example.com/video.mp4"
    assert await resolve_stream(url) == Video("example.com", "direct", None, 0, (Input(url),))


async def test_a_page_with_one_stream(yt_dlp):
    commands = yt_dlp(
        {
            "url": "https://media.example.com/video.mp4",
            "title": "Example video",
            "extractor_key": "Example",
            "height": 480,
            "duration": 61,
            "http_headers": {"User-Agent": "yt", "Referer": "https://example.com/", "Sec-Fetch-Mode": "navigate"},
        }
    )
    video = await resolve_stream("https://example.com/watch/123", "compatible")
    (source,) = video.inputs
    assert video == Video("Example video", "Example", "480p", 61, (source,))
    address, own = kodi_address(source).rsplit("&verifypeer=", 1)
    assert address == (
        "https://media.example.com/video.mp4"
        "|User-Agent=yt&Referer=https%3A//example.com/&Sec-Fetch-Mode=navigate"
    )
    # Kodi spoils one it knows from before.
    assert own != "false" and kodi_address(source) != kodi_address(source)
    assert kodi_address(Input("https://media.example.com/video.mp4")).startswith("https://media.example.com/video.mp4|verifypeer=")
    (command,) = commands
    assert command[-2:] == ("--", "https://example.com/watch/123")
    assert command[command.index("--js-runtimes") + 1] == "node"


async def test_a_picture_and_a_sound_keep_their_own_headers_and_cookies(yt_dlp):
    yt_dlp(
        {
            "title": "HD video",
            "extractor_key": "Example",
            "http_headers": {"User-Agent": "neither"},
            "requested_formats": [
                {
                    "url": "https://picture.example.com/video.mp4",
                    "height": 1080,
                    "http_headers": {"User-Agent": "picture"},
                    "cookies": "token=a1; Domain=.example.com; Path=/; Secure; Expires=1799999999; other=b2; Path=/",
                },
                {"url": "https://sound.example.com/audio.m4a", "http_headers": {"User-Agent": "sound"}},
            ],
        }
    )
    video = await resolve_stream("https://example.com/watch/hd", "1080p")
    assert (video.quality, video.duration) == ("1080p", 0)
    assert video.inputs == (
        Input("https://picture.example.com/video.mp4", {"User-Agent": "picture", "Cookie": "token=a1; other=b2"}),
        Input("https://sound.example.com/audio.m4a", {"User-Agent": "sound"}),
    )


async def test_a_page_without_a_video(yt_dlp, caplog):
    yt_dlp(None, returncode=1, stderr=b"ERROR: [generic] Unsupported URL")
    with pytest.raises(StreamResolutionError, match="The link gave no video"):
        await resolve_stream("https://example.com/about")
    # Its own words are for the log.
    assert "Unsupported URL" in caplog.text
    yt_dlp({"title": "A page with nothing in it"})
    with pytest.raises(StreamResolutionError, match="The link gave no video"):
        await resolve_stream("https://example.com/about")


async def test_a_quality_there_is_not(public):
    with pytest.raises(StreamResolutionError, match="There is no such quality"):
        await resolve_stream("https://example.com/watch/123", "8K")


async def test_a_site_that_takes_too_long(monkeypatch, public, tmp_path):
    slow = tmp_path / "yt-dlp"
    slow.write_text("#!/bin/sh\nexec sleep 5\n")
    slow.chmod(0o755)
    monkeypatch.setattr(stream_resolver.config, "YT_DLP_PATH", str(slow))
    monkeypatch.setattr(stream_resolver.config, "STREAM_RESOLVE_TIMEOUT", 0.05)
    with pytest.raises(StreamResolutionError, match="took too long"):
        await resolve_stream("https://example.com/watch/123")


async def test_configured_yt_dlp_path_must_exist(monkeypatch, public):
    monkeypatch.setattr(stream_resolver.config, "YT_DLP_PATH", "/missing/yt-dlp")
    with pytest.raises(StreamResolutionError, match="yt-dlp is missing"):
        await resolve_stream("https://example.com/watch/123")


# ---------- xiaozhukankan.com custom extractor ----------

_FAKE_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head><title>《一战再战》 - 剧情片 - 2025年 - 小猪看看</title></head>
<body>
<div id="awp1" data-src="https://1080p.huyall.com/play/mepryPXb/index.m3u8" data-poster="//i1.xiaozhukankan.com/5/h7/ic51.jpg" data-title="一战再战 - 正片 - 线路167"></div>
</body>
</html>"""

_FAKE_PAGE_NO_PLAYER = """<!DOCTYPE html>
<html lang="zh-CN">
<head><title>Test Page</title></head>
<body><p>No video here</p></body>
</html>"""

_FAKE_PAGE_PROTO_REL = """<!DOCTYPE html>
<html lang="zh-CN">
<head><title>Test</title></head>
<body>
<div id="awp1" data-src="//cdn.example.com/video.m3u8" data-poster="..."></div>
</body>
</html>"""


def _fake_httpx_response(html: str, status: int = 200):
    """Build a minimal fake httpx response object."""
    class FakeResponse:
        status_code = status
        text = html

        def raise_for_status(self):
            if self.status_code >= 400:
                raise __import__("httpx").HTTPStatusError(
                    "mock error",
                    request=type("FakeRequest", (), {"url": "https://cn.xiaozhukankan.com/v/test.html"})(),
                    response=type("FakeResp", (), {"status_code": status})(),
                )

    return FakeResponse()


class _FakeAsyncClient:
    """Fake httpx.AsyncClient that returns a canned response."""

    def __init__(self, html=_FAKE_PAGE, status=200, **kwargs):
        self._html = html
        self._status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def get(self, url, **kwargs):
        return _fake_httpx_response(self._html, self._status)


async def test_xiaozhukankan_extracts_m3u8_and_title(monkeypatch, public):
    monkeypatch.setattr("stream_resolver.httpx.AsyncClient", _FakeAsyncClient)

    result = await resolve_stream("https://cn.xiaozhukankan.com/v/yizhanzaizhan.html")
    stream = Input("https://1080p.huyall.com/play/mepryPXb/index.m3u8")
    assert result == Video("一战再战", "xiaozhukankan", None, 0, (stream,))


async def test_xiaozhukankan_www_domain_also_works(monkeypatch, public):
    monkeypatch.setattr("stream_resolver.httpx.AsyncClient", _FakeAsyncClient)

    result = await resolve_stream("https://www.xiaozhukankan.com/v/test.html")
    assert result.source == "xiaozhukankan"


async def test_xiaozhukankan_no_awp1_raises_error(monkeypatch, public):
    class NoPlayerClient(_FakeAsyncClient):
        def __init__(self, **kwargs):
            super().__init__(_FAKE_PAGE_NO_PLAYER, **kwargs)

    monkeypatch.setattr("stream_resolver.httpx.AsyncClient", NoPlayerClient)

    with pytest.raises(StreamResolutionError, match="The link gave no video"):
        await resolve_stream("https://cn.xiaozhukankan.com/v/missing.html")


async def test_xiaozhukankan_http_error_raises(monkeypatch, public):
    class ErrorClient(_FakeAsyncClient):
        def __init__(self, **kwargs):
            super().__init__(html="Not Found", status=404, **kwargs)

    monkeypatch.setattr("stream_resolver.httpx.AsyncClient", ErrorClient)

    with pytest.raises(StreamResolutionError, match="xiaozhukankan.com didn't answer"):
        await resolve_stream("https://cn.xiaozhukankan.com/v/missing.html")


async def test_xiaozhukankan_protocol_relative_url_is_normalised(monkeypatch, public):
    class ProtoRelClient(_FakeAsyncClient):
        def __init__(self, **kwargs):
            super().__init__(_FAKE_PAGE_PROTO_REL, **kwargs)

    monkeypatch.setattr("stream_resolver.httpx.AsyncClient", ProtoRelClient)

    result = await resolve_stream("https://cn.xiaozhukankan.com/v/test.html")
    assert result.inputs == (Input("https://cdn.example.com/video.m3u8"),)
