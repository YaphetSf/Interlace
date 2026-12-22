"""Keeps the progress of whoever pressed Play on TV, as the device player does for itself."""

import asyncio
import logging
from pathlib import Path

from starlette.concurrency import run_in_threadpool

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

    def follow(self, person: str, video: Path) -> None:
        """Follows Kodi through `video` and the files of its title it goes on to, until it stops or plays
        something else. A new Play takes over."""
        if self._task:
            self._task.cancel()
        self._task = asyncio.create_task(self._follow(person, library.title_of(str(video))))

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _follow(self, person: str, title_id: str) -> None:
        current = saved = None
        waited = 0
        while waited < OPENING:
            await asyncio.sleep(PLAYING if current else STARTING)
            try:
                playing = await self._kodi.now_playing()
                file, position, duration = playing.get("file"), playing.get("time", 0), playing.get("totaltime", 0)
                if library.title_of(file) != title_id or duration <= 0:
                    if current:
                        return
                    waited += STARTING
                    continue
                if file != current:
                    current = file
                    await self._resume(person, file, position, duration)
                elif position != saved:
                    # Paused, it stays where it was.
                    await run_in_threadpool(library.save_progress, person, Path(file), position, duration)
                    saved = position
            except Exception as error:
                # Kodi out of reach for one look; the next one may find it.
                logger.warning("TV progress for %s: %s", title_id, error)
                waited += PLAYING if current else STARTING

    async def _resume(self, person: str, file: str, position: float, duration: float) -> None:
        saved = await run_in_threadpool(library.get_progress, person, Path(file))
        if saved and not saved["finished"] and saved["position"] > position:
            await self._kodi.seek(saved["position"] / duration * 100)
