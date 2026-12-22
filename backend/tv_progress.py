"""Keeps the bookmarks of whoever is watching the TV, as the device player does for itself."""

import asyncio
import logging
import uuid
from collections.abc import Sequence
from pathlib import Path

from starlette.concurrency import run_in_threadpool

import bookmarks
import library
from kodi_client import Kodi

logger = logging.getLogger("interlace.tv")

# Seconds between looks at Kodi: until it has the file, then while it plays.
STARTING = 1
PLAYING = 10
# How long Kodi may take to open a file before nobody is watching.
OPENING = 30


class TVProgress:
    def __init__(self, kodi: Kodi):
        self._kodi = kodi
        self._task: asyncio.Task | None = None
        self._title_id: str | None = None
        self._people: list[str] = []

    def follow(self, people: Sequence[str], video: Path, position: float | None = None) -> None:
        """Follows Kodi through `video`, from `position` or where these people are in it, and the files of its
        title it goes on to, until it stops or plays something else. A new Play takes over."""
        if self._task:
            self._task.cancel()
        self._title_id, self._people = library.title_of(str(video)), list(people)
        self._task = asyncio.create_task(self._follow(self._title_id, str(video), position))

    def watching(self, file: str | None) -> list[str]:
        """Whose bookmarks move while Kodi plays `file`; nobody's when it was not started here."""
        followed = self._task is not None and not self._task.done() and library.title_of(file) == self._title_id
        return list(self._people) if followed else []

    def change(self, people: Sequence[str]) -> bool:
        """Who is watching from now on; false when nothing is followed."""
        if self._task is None or self._task.done():
            return False
        self._people = list(people)
        return True

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _follow(self, title_id: str, video: str, start: float | None) -> None:
        current = saved = None
        sitting = ""
        waited = 0
        while waited < OPENING:
            await asyncio.sleep(PLAYING if current else STARTING)
            try:
                playing = await self._kodi.now_playing()
                file, position, duration = playing.get("file"), playing.get("time", 0), playing.get("totaltime", 0)
                # Until Kodi has `video`, it may still be in another file of the same title.
                here = library.title_of(file) == title_id if current else file == video
                if current and not here:
                    return
                if not here or duration <= 0:
                    waited += STARTING
                    continue
                waited = 0
                if file != current:
                    if current or start is None:
                        start = await run_in_threadpool(bookmarks.place, self._people, Path(file))
                    current, sitting = file, str(uuid.uuid4())
                    if start > position:
                        await self._kodi.seek(start / duration * 100)
                elif position != saved:
                    # Paused, it stays where it was.
                    await run_in_threadpool(
                        bookmarks.save_progress, self._people, Path(file), position, duration, sitting, "tv"
                    )
                    saved = position
            except Exception as error:
                # Kodi out of reach for one look; the next one may find it.
                logger.warning("TV progress for %s: %s", title_id, error)
                waited += PLAYING if current else STARTING
