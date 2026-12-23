"""Joining a picture and a sound, with an ffmpeg that does as it is told."""

import asyncio
import json
import shutil
import subprocess

import pytest

import stream_relay
from stream_relay import Relay, StreamRelayError, relays
from stream_resolver import Input, Video

from .fake_kodi import until

VIDEO = Video(
    "A video",
    "Example",
    "1080p",
    600,
    (
        Input("https://picture.example/v", {"User-Agent": "yt", "Cookie": "a=1"}),
        Input("https://sound.example/a", {"User-Agent": "yt", "Referer": "https://example/\r\nX-Evil: 1"}),
    ),
)


@pytest.fixture
def ffmpeg(monkeypatch, tmp_path):
    """Gives ffmpeg a body, a shell script."""

    def write(body):
        path = tmp_path / "ffmpeg"
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setattr(stream_relay, "FIRST", 0.5)
    return write


def test_each_stream_is_asked_for_with_its_own_headers():
    command = stream_relay._command(VIDEO, 0, 0)
    headers = [command[index + 1] for index, word in enumerate(command) if word == "-headers"]
    assert headers == [
        "User-Agent: yt\r\nCookie: a=1\r\n",
        # What a site says cannot add a header of its own.
        "User-Agent: yt\r\nReferer: https://example/X-Evil: 1\r\n",
    ]
    assert [command[index + 1] for index, word in enumerate(command) if word == "-i"] == [
        "https://picture.example/v",
        "https://sound.example/a",
    ]
    # Both reconnect after a pause, and are read a little faster than they play.
    for word in ("-reconnect", "-reconnect_streamed", "-readrate", "-readrate_initial_burst"):
        assert command.count(word) == 2
    assert "-ss" not in command


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="there is no ffmpeg")
async def test_a_jump_begins_with_picture_and_sound(tmp_path, monkeypatch):
    # Which only an address knows.
    monkeypatch.setattr(stream_relay, "_RECONNECT", [])
    picture, sound = str(tmp_path / "picture.mp4"), str(tmp_path / "sound.m4a")
    # A keyframe every 4 s, and frames out of order: ffmpeg looks for a second a little before it then.
    encoding = ["-c:v", "libx264", "-preset", "veryfast", "-bf", "2", "-g", "40", "-keyint_min", "40"]
    for made in (["testsrc=s=320x180:r=10:d=12", *encoding, picture], ["sine=d=12", "-c:a", "aac", sound]):
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", *made], check=True)
    relay = Relay(Video("A video", "Example", "180p", 12, (Input(picture), Input(sound))), 7.5)
    await relay.open()
    assert relay.start == 4
    stream = b"".join([chunk async for chunk in relay.read()])
    await relay.close()
    asked = ["ffprobe", "-v", "error", "-show_entries", "packet=codec_type,pts_time:format=duration", "-of", "json", "-"]
    told = json.loads(subprocess.run(asked, input=stream, capture_output=True, check=True).stdout)
    for kind in ("video", "audio"):
        begins = min(float(packet["pts_time"]) for packet in told["packets"] if packet["codec_type"] == kind)
        assert begins == pytest.approx(4, abs=0.05)
    # Without its length Kodi can't pause it.
    assert float(told["format"]["duration"]) == 8


async def test_a_jump_without_a_keyframe_begins_where_it_was_asked(ffmpeg):
    ffmpeg('case "$*" in *framecrc*) ;; *) echo "$@" ;; esac')
    relay = Relay(VIDEO, 90.5)
    await relay.open()
    assert relay.start == 90.5
    command = b"".join([chunk async for chunk in relay.read()]).decode()
    assert command.count("-ss 90.500") == 2
    await relay.close()


async def test_it_is_there_once_the_first_bytes_are(ffmpeg):
    ffmpeg("printf first; sleep 0.1; printf second")
    relay = Relay(VIDEO)
    assert relays == {}
    await relay.open()
    assert relays == {relay.token: relay} and relay.url.endswith(f"/api/stream/relay/{relay.token}")
    assert b"".join([chunk async for chunk in relay.read()]) == b"firstsecond"
    await relay.close()
    assert relays == {}


async def test_kodi_asks_twice_and_gets_the_beginning_both_times(ffmpeg, caplog):
    ffmpeg("printf first; sleep 0.1; printf second; exec sleep 5")
    relay = Relay(VIDEO)
    await relay.open()
    first, second = relay.read(), relay.read()
    assert await anext(first) == b"first"
    assert await anext(second) == b"first" and await anext(second) == b"second"
    # Whoever asked before is let go.
    assert [chunk async for chunk in first] == []
    process = relay._process
    waiting = asyncio.create_task(anext(second, None))
    await asyncio.sleep(0.02)
    await relay.close()
    # It didn't give up: it was let go.
    assert await waiting is None and process.returncode is not None and caplog.text == ""


async def test_one_that_kodi_has_long_left_ends(ffmpeg):
    ffmpeg("exec cat /dev/zero")
    relay = Relay(VIDEO)
    await relay.open()
    await asyncio.sleep(0.1)
    async with asyncio.timeout(2):
        await relay.close()
    assert relay._process.returncode is not None


async def test_an_ffmpeg_that_gives_up_says_why(ffmpeg, caplog):
    ffmpeg("printf first; echo 'Connection timed out' >&2; exit 1")
    relay = Relay(VIDEO)
    await relay.open()
    assert [chunk async for chunk in relay.read()] == [b"first"]
    assert "ffmpeg gave up: Connection timed out" in caplog.text
    await relay.close()


@pytest.mark.parametrize("body", ["echo 'Server returned 403 Forbidden' >&2; exit 1", "exec sleep 5"])
async def test_a_site_that_refuses_leaves_no_relay(ffmpeg, caplog, body):
    ffmpeg(body)
    relay = Relay(VIDEO)
    with pytest.raises(StreamRelayError, match="The site refused the video"):
        await relay.open()
    assert relays == {} and relay._process.returncode is not None
    assert "ffmpeg got nothing" in caplog.text and ("403" in caplog.text) == ("403" in body)


async def test_calling_it_off_ends_ffmpeg(ffmpeg):
    ffmpeg("exec sleep 5")
    relay = Relay(VIDEO)
    opening = asyncio.create_task(relay.open())
    await until(lambda: relay._process)
    opening.cancel()
    with pytest.raises(asyncio.CancelledError):
        await opening
    assert relays == {} and relay._process.returncode is not None
