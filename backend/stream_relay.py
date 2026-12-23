"""Web videos whose picture and sound are two streams, joined by ffmpeg for Kodi."""

import asyncio
import logging
import re
import secrets
from collections import deque
from collections.abc import AsyncIterator

import config
from stream_resolver import Input, Video

logger = logging.getLogger("interlace.relay")

# Seconds the site has to send the first bytes.
FIRST = 8
_CHUNK = 64 * 1024
# How much of the beginning is kept, since Kodi asks for a stream twice and drops the first answer.
_KEPT = 32 * 1024 * 1024
# With the video's own time, by which a picture and a sound that were sought apart still fit.
_FFMPEG = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-copyts", "-start_at_zero"]
# Source CDNs drop idle connections (long pauses) and hiccup on flaky
# networks; without these ffmpeg hits EOF mid-stream and playback dies.
_RECONNECT = [
    "-reconnect", "1",
    "-reconnect_streamed", "1",
    "-reconnect_on_network_error", "1",
    "-reconnect_delay_max", "30",
]


class StreamRelayError(RuntimeError):
    """The site doesn't hand the video over, in a sentence for a person."""


def _input_arguments(source: Input, start: float) -> list[str]:
    arguments = []
    if source.headers:
        lines = (f"{key}: {value}".replace("\r", "").replace("\n", "") for key, value in source.headers.items())
        arguments += ["-headers", "".join(f"{line}\r\n" for line in lines)]
    arguments += _RECONNECT
    if start > 0:
        arguments += ["-ss", f"{start:.3f}"]
    return [
        *arguments,
        "-readrate", str(config.STREAM_RELAY_READ_RATE),
        "-readrate_initial_burst", str(config.STREAM_RELAY_INITIAL_BUFFER),
        "-i", source.url,
    ]


def _command(video: Video, second: float, start: float) -> list[str]:
    """The picture is sought at `second` and is known to begin at `start`, so the sound is sought there."""
    picture, sound = video.inputs
    # Kodi only pauses what it knows the length of.
    length = ["-metadata:s:v:0", f"DURATION={video.duration - start:.3f}"] if video.duration else []
    return [
        *_FFMPEG, *_input_arguments(picture, second), *_input_arguments(sound, start),
        "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", *length, "-f", "matroska", "pipe:1",
    ]


class Relay:
    """The video from `start` seconds on, out of one run of ffmpeg. It can't be sought in: a jump takes another one."""

    def __init__(self, video: Video, start: float = 0):
        self.video = video
        # The second asked for, and once it is open the one the picture really begins at.
        self.start = start
        self.token = secrets.token_urlsafe(24)
        self._process: asyncio.subprocess.Process | None = None
        # The last of what ffmpeg says.
        self._words: deque[str] = deque(maxlen=20)
        self._listening: asyncio.Task | None = None
        # The chunks read so far, those of the beginning, and how many bytes they are.
        self._count = 0
        self._beginning: list[bytes] = []
        self._size = 0
        self._reading = asyncio.Lock()
        self._reader: object | None = None

    @property
    def url(self) -> str:
        return f"{config.STREAM_RELAY_BASE_URL.rstrip('/')}/api/stream/relay/{self.token}"

    async def open(self) -> None:
        """Starts ffmpeg and waits for the first bytes: until they are here the site may still refuse."""
        second = self.start
        try:
            async with asyncio.timeout(FIRST):
                if second:
                    await self._find_start()
                await self._run(_command(self.video, second, self.start))
                await self._read_on()
        except TimeoutError:
            pass
        except BaseException:
            await self.close()
            raise
        if not self._count:
            await self.close()
            logger.warning("ffmpeg got nothing in %d s: %s", FIRST, " | ".join(self._words))
            raise StreamRelayError("The site refused the video")
        relays[self.token] = self

    async def _find_start(self) -> None:
        """A picture begins at a keyframe, mostly seconds before the one asked for. A sound begins anywhere, and would
        be missing until then."""
        picture = _input_arguments(self.video.inputs[0], self.start)
        await self._run([*_FFMPEG, *picture, "-map", "0:v:0", "-c", "copy", "-frames:v", "1", "-f", "framecrc", "pipe:1"])
        first = (await self._process.stdout.read()).decode()
        await self._listening
        await self._process.wait()
        # "#tb 0: 1/16000" gives the unit, "0, 1600000, 1600368, 640, ..." the packet's times, of which the second is
        # when it is shown.
        if found := re.search(r"^#tb 0: (\d+)/(\d+)$.*^0, *-?\d+, *(\d+),", first, re.MULTILINE | re.DOTALL):
            self.start = int(found[3]) * int(found[1]) / int(found[2])

    async def _run(self, command: list[str]) -> None:
        self._process = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        self._listening = asyncio.create_task(self._listen())

    async def close(self) -> None:
        relays.pop(self.token, None)
        if self._process:
            if self._process.returncode is None:
                self._process.kill()
            # What Kodi left has to go too: asyncio takes a process for ended once its pipes are.
            async with self._reading:
                while await self._process.stdout.read(_CHUNK):
                    pass
            await self._listening
            await self._process.wait()

    async def read(self) -> AsyncIterator[bytes]:
        """The stream from its beginning, for whoever asked last."""
        self._reader = reader = object()
        sent = 0
        while self._reader is reader:
            async with self._reading:
                if sent < len(self._beginning):
                    chunk = self._beginning[sent]
                elif sent < self._count:
                    return  # asked too late: the beginning is gone
                elif not (chunk := await self._read_on()):
                    return
            sent += 1
            yield chunk

    async def _read_on(self) -> bytes:
        chunk = await self._process.stdout.read(_CHUNK)
        if chunk:
            self._count += 1
            self._size += len(chunk)
            if self._size <= _KEPT:
                self._beginning.append(chunk)
            else:
                self._beginning.clear()
        elif self._count:
            await self._listening
            if await self._process.wait() and self.token in relays:
                logger.warning("ffmpeg gave up: %s", " | ".join(self._words))
        return chunk

    async def _listen(self) -> None:
        async for line in self._process.stderr:
            self._words.append(line.decode(errors="replace").strip())


# Those Kodi can ask for, by token.
relays: dict[str, Relay] = {}
