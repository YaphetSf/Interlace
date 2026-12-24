"""Tells the phones that follow the server that something they show has changed."""

import asyncio
import contextlib
import threading
import time
from collections.abc import AsyncIterator

# What a phone follows, in the order it first gets it.
PARTS = ("player", "downloads", "subtitles", "catalog")

# Counts the catalog's changes. It starts at the clock, so a restart never gives a number twice.
revision = int(time.time() * 1000)

_lock = threading.Lock()


class _Listener:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.names = dict.fromkeys(PARTS)
        self.wake = asyncio.Event()
        self.wake.set()

    def add(self, name: str) -> None:
        self.names[name] = None
        self.wake.set()


_listeners: set[_Listener] = set()


def changed(name: str) -> None:
    """Called by whoever changed that part, from any thread."""
    global revision
    with _lock:
        if name == "catalog":
            revision += 1
        listeners = tuple(_listeners)
    for listener in listeners:
        # A listener whose loop has closed is on its way out.
        with contextlib.suppress(RuntimeError):
            listener.loop.call_soon_threadsafe(listener.add, name)


async def listen() -> AsyncIterator[str]:
    """The name of every part at once, then of each that changes; twice before it is read counts once."""
    listener = _Listener()
    with _lock:
        _listeners.add(listener)
    try:
        while True:
            await listener.wake.wait()
            listener.wake.clear()
            names, listener.names = listener.names, {}
            for name in names:
                yield name
    finally:
        with _lock:
            _listeners.discard(listener)
