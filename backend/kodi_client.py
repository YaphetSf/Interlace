"""The line to Kodi: calls, and what it announces by itself, over one connection."""

import asyncio
import codecs
import contextlib
import itertools
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path

logger = logging.getLogger("interlace.kodi")

# Where Kodi listens once `services.esenabled` is on.
HOST, PORT = "127.0.0.1", 9090
# Seconds Kodi may take to answer, and between two attempts to reach it.
ANSWER = 5
AGAIN = 2
# Kodi's numbers for its players, and for the queue that each of them plays.
MUSIC, VIDEO = 0, 1


class KodiAway(ConnectionError):
    """Kodi isn't running or doesn't answer."""


class KodiRefused(RuntimeError):
    """Kodi won't do that, in its own words."""

    def __init__(self, method: str, words: str):
        super().__init__(f"{method}: {words}")
        self.method = method


def as_time(seconds: float) -> dict:
    """Seconds as Kodi writes a time."""
    rest = round(seconds * 1000)
    hours, rest = divmod(rest, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    return {"hours": hours, "minutes": minutes, "seconds": rest // 1000, "milliseconds": rest % 1000}


def as_seconds(time: dict) -> float:
    return time["hours"] * 3600 + time["minutes"] * 60 + time["seconds"] + time["milliseconds"] / 1000


def _request(number: int, method: str, params: dict) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params}).encode()


async def messages(reader: asyncio.StreamReader) -> AsyncIterator[dict]:
    """What Kodi sends: one JSON object after the other with nothing in between."""
    decoder, parse = codecs.getincrementaldecoder("utf-8")(errors="replace"), json.JSONDecoder().raw_decode
    text = ""
    while data := await reader.read(64 * 1024):
        text += decoder.decode(data)
        while text := text.lstrip():
            try:
                message, end = parse(text)
            except ValueError:
                break  # its end is still on the way
            text = text[end:]
            yield message


class Kodi:
    def __init__(self):
        # What Kodi announces, as (method, data), in order. "connected", "lost" and "subtitle", for one it was sent, are
        # this connection's own.
        self.heard: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()
        self._writer: asyncio.StreamWriter | None = None
        self._answers: dict[int, asyncio.Future] = {}
        self._numbers = itertools.count(1)
        self._task: asyncio.Task | None = None

    @property
    def away(self) -> bool:
        return self._writer is None

    def start(self) -> None:
        self.heard = asyncio.Queue()
        self._task = asyncio.create_task(self._stay_connected())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def call(self, method: str, **params):
        if self._writer is None:
            raise KodiAway("Kodi isn't running")
        number = next(self._numbers)
        answer = self._answers[number] = asyncio.get_running_loop().create_future()
        self._writer.write(_request(number, method, params))
        try:
            async with asyncio.timeout(ANSWER):
                message = await answer
        except TimeoutError:
            # It is back once it answers on a new connection.
            if self._writer:
                self._writer.close()
            raise KodiAway(f"Kodi doesn't answer {method}") from None
        finally:
            del self._answers[number]
        if error := message.get("error"):
            raise KodiRefused(method, error.get("message"))
        return message.get("result")

    async def playing_file(self) -> str | None:
        for player in await self.call("Player.GetActivePlayers"):
            if player["type"] in ("video", "audio"):
                item = await self.call("Player.GetItem", playerid=player["playerid"], properties=["file"])
                return item["item"].get("file") or None
        return None

    async def add_subtitle(self, video_path: str, subtitle_path: str) -> bool:
        """Loads and shows a subtitle file, unless something else plays by now."""
        if await self.playing_file() != video_path:
            return False
        await self.load_subtitle(VIDEO, subtitle_path)
        self.heard.put_nowait(("subtitle", {"path": subtitle_path}))
        return True

    async def load_subtitle(self, player: int, path: str) -> None:
        """Loads and shows a subtitle file."""
        await self.look_for(path)
        await self.call("Player.AddSubtitle", playerid=player, subtitle=path)

    async def look_for(self, *files: str) -> None:
        """Has Kodi list the folders of these files again. It listed one when it last played something there, and takes
        what came since for missing. It lists them to find music, and refuses since there is none."""
        folders = {str(Path(file).parent) for file in files}
        with contextlib.suppress(KodiRefused):
            await self.call("Playlist.Add", playlistid=MUSIC, item=[{"directory": folder} for folder in folders])

    async def _stay_connected(self) -> None:
        while True:
            with contextlib.suppress(OSError):
                await self._connect()
            await asyncio.sleep(AGAIN)

    async def _connect(self) -> None:
        """One connection, for as long as Kodi answers on it."""
        reader, writer = await asyncio.open_connection(HOST, PORT)
        try:
            incoming = messages(reader)
            # A frozen Kodi takes a connection too, and says nothing.
            writer.write(_request(0, "JSONRPC.Ping", {}))
            async with asyncio.timeout(ANSWER):
                if not await anext(incoming, None):
                    return
            logger.info("Kodi is there")
            self._writer = writer
            self.heard.put_nowait(("connected", {}))
            async for message in incoming:
                self._take(message)
        finally:
            writer.close()
            if self._writer:
                logger.info("Kodi went away")
                self._writer = None
                for answer in self._answers.values():
                    if not answer.done():
                        answer.set_exception(KodiAway("Kodi went away"))
                self.heard.put_nowait(("lost", {}))

    def _take(self, message: dict) -> None:
        if method := message.get("method"):
            self.heard.put_nowait((method, (message.get("params") or {}).get("data") or {}))
        elif (answer := self._answers.get(message.get("id"))) and not answer.done():
            answer.set_result(message)
