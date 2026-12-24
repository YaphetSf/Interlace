"""Has Claude translate a film's dialogue, through Incandenza's hub."""

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable, Mapping

import httpx

import config

logger = logging.getLogger("interlace.translator")

# Seconds the hub may be silent: it says something every 15 at least.
SILENCE = 60
# Seconds until it is asked for the rest of what broke off. It may need some to notice, and does one at a time.
AGAIN = 10
# The longest it is taken at its word that it has nothing to give, in seconds.
_DAY = 86400
# Until when it has nothing to give, in Unix seconds.
_used_up = 0.0


class Away(RuntimeError):
    """The translator does not answer now, or has no more to give for a while."""

    def __init__(self, words: str, until: float | None = None):
        super().__init__(words)
        # Until when, in Unix seconds, if it said so.
        self.until = until
        # What it had translated by then, by number, and the model that was at work, if it came to that.
        self.lines: dict[int, str] = {}
        self.by: str | None = None


async def translate(
    film: dict, language: str | None, lines: list[str], given: Mapping[int, str], hear: Callable[[float], None]
) -> tuple[dict[int, str], str]:
    """The Chinese of those of the `lines` that are not among the `given`, by number, and the model's name. `film` says
    what is being translated, `hear` gets how far it is, 0 to 1."""
    global _used_up
    if time.time() < _used_up:
        raise Away("Claude's allowance is used up", _used_up)
    wanted = {number for number in range(len(lines)) if number not in given}
    chinese: dict[int, str] = {}
    by: str | None = None

    def take(news: dict) -> None:
        nonlocal by
        match news:
            case {"model": str(model)}:
                by = model
            case {"lines": dict(new)}:
                for number, text in new.items():
                    if number.isdecimal() and int(number) in wanted and isinstance(text, str) and text.strip():
                        chinese[int(number)] = text.strip()
                hear(len(chinese) / len(wanted))

    again = False
    while True:
        before = len(chinese)
        there = {str(number): text for number, text in sorted({**given, **chinese}.items())}
        try:
            await _ask({"film": film, "language": language, "lines": lines, "given": there}, take)
            away = Away("It left lines out")
        except Away as error:
            away = error
        if len(chinese) == len(wanted):
            return chinese, by or "Claude"
        if away.until:
            _used_up = away.until = min(away.until, time.time() + _DAY)
        if again or away.until or len(chinese) == before:
            away.lines, away.by = chinese, by
            raise away
        logger.info("It broke off after %d of %d lines: %s", len(chinese), len(wanted), away)
        await asyncio.sleep(AGAIN)
        again = True


async def _ask(body: dict, take: Callable[[dict], None]) -> None:
    """Hands on what the hub says, piece by piece, until it says that it is done."""
    if not (config.HUB_URL and config.HUB_KEY):
        raise Away("HUB_URL and HUB_KEY are not set")
    address, key = f"{config.HUB_URL}/api/translation", {"Authorization": f"Bearer {config.HUB_KEY}"}
    try:
        async with (
            httpx.AsyncClient(timeout=httpx.Timeout(10, read=SILENCE)) as client,
            client.stream("POST", address, json=body, headers=key) as answer,
        ):
            if answer.status_code != 200:
                await answer.aread()
                raise Away(_refusal(answer))
            rest = b""
            async for data in answer.aiter_bytes():
                *whole, rest = (rest + data).split(b"\n")
                for line in whole:
                    match json.loads(line):
                        case {"error": words, **more}:
                            raise Away(str(words), more.get("until"))
                        case {"done": True}:
                            return
                        case dict() as news:
                            take(news)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as error:
        raise Away(repr(error)) from error
    raise Away("It broke off")


def _refusal(answer: httpx.Response) -> str:
    with contextlib.suppress(ValueError):
        match answer.json():
            case {"error": str(words)} | {"detail": str(words)}:
                return words
    return f"HTTP {answer.status_code}"
