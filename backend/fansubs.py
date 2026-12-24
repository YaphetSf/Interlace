"""Chinese subtitles other people have made, from Xunlei's subtitle library, and which of them fits a film."""

import asyncio
import logging
import pickle
import re
import sys
import zlib
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from functools import partial
from itertools import accumulate
from operator import sub
from pathlib import Path
from statistics import fmean, median, pstdev
from urllib.parse import quote, urlsplit

import httpx

from cues import Cue, by_language, in_two, is_bilingual, is_english, read, spoken, together
from dialogue import Dialogue

logger = logging.getLogger("interlace.fansubs")

_LIBRARY = "https://api-shoulei-ssl.xunlei.com/oracle/subtitle"
_OPENSUBTITLES = "https://rest.opensubtitles.org/search"
# What OpenSubtitles asks for of everyone who has no name with it.
_NOBODY = {"User-Agent": "TemporaryUserAgent", "X-User-Agent": "TemporaryUserAgent"}
# Where the two keep their files. An address elsewhere is not followed.
_HOSTS = {"subtitle.v.geilijiasu.com", "dl.opensubtitles.org"}
_KINDS = {"srt", "ass", "ssa", "vtt"}
_LARGEST = 2_000_000

# How many lines a subtitle of a film has. What has more, as one with a cue for every syllable of its songs, takes too long
# to compare.
_LINES = range(100, 5000)
# A film runs at 24 pictures a second or just under, and at 25 on European television.
_RATES = (1.0, 25 / 23.976, 23.976 / 25)
# Two lines that begin this close to each other, in seconds, are the same one.
_NEAR = 0.25

# How the best known ones sign, by the name their viewers call them.
_MAKERS = {
    "人人影视": r"人人影视|YYeTs|ZiMuZu",
    "FIX字幕侠": r"字幕侠|zimuxia",
    "深影字幕组": r"深影|ShinY|sybbs",
    "伊甸园": r"伊甸园|\bYDY\b",
    "衣柜军团": r"衣柜",
    "破烂熊": r"破烂熊|ragbear",
    "远鉴字幕组": r"远鉴",
    "天天美剧": r"天天美剧|TTMJ|ttmeiju",
    "擦枪字幕组": r"擦枪|Xgun",
    "风软": r"风软|1000fr|\bFRM\b",
    "圣城家园": r"圣城|cnscg|\bSCG\b",
    "TLF": r"TLF(?:中文)?字幕",
}
# Any other one has it in its name. The words that lead up to a name are no part of it: "字幕由星空字幕组".
_MAKER = re.compile(r"(?:关注|感谢|加入)?([A-Za-z0-9]{2,20}|[^\W\da-zA-Z_由于自是的]{2,6})字幕组")

# What nobody says in a film: who made the subtitle, where it is from and what it may be used for.
_CREDIT = re.compile(
    r"字[幕慕](?:[组組侠俠社站网網库庫]|制作|翻译|由|交流)|(?:本|双语|中英)字幕|人人(?:影视|视频)|Fan\W?Sub|SubTeam|"
    r"https?:|\bwww\.|[QＱ]\s?[QＱ]?\s?群|\bQ{1,2}\s?[:：]?\s?\d{5}|公众号|二维码|扫码|扫描.{0,4}下载|"
    r"新浪微博|仅供.{0,4}(?:学习|交流|试看)|(?:禁止|严禁|请勿|不得|勿)用?于?.{0,4}商|"
    r"^[^\w\n]*+(?:翻[译譯]|[译譯]者|听[译譯]|校[对對]|时间[轴軸]|后期|压制|特效|美工|协调|统\s*筹|顾问|[总總]?[监監][制製]?|策划|"
    r"[编編]\s*剧|导\s*演|主\s*演|制\s*片|片\s*名|[剧劇]\s*名|出\s*品)\s*[:：&]|"
    r"^[^\w\n]*+(?:校[对對]|时间[轴軸]|听[译譯]|压制|统\s*筹)(?:\s|$)|"
    r"^[^\w\n]*+(?:翻[译譯]|[总總][监監]|[监監]制|后期|顾问)\s(?!.*[你我他她您请了吗呢吧来去])",
    re.MULTILINE | re.IGNORECASE,
)
# What may also be said, and counts only where the film says nothing or this is not the line for it.
_LIKELY = re.compile(
    r"翻[译譯]|[译譯]制|原创|论坛|下载|微博|微信|出品|观赏|字\s*幕|[总總][监監]|深影|ShinY|"
    r"\w@\w|[\w-]\.(?:com|net|org|cn|tv|cc|vip|fm|me)\b",
    re.IGNORECASE,
)
_LYRIC = re.compile(r"[#*♪]")
# What television shows around an episode: what happened before, and what comes next.
_AROUND = re.compile(r"前情(?:提要|回顾)|预告")


class Away(RuntimeError):
    """The library does not answer now."""


@dataclass(frozen=True)
class Film:
    title: str
    year: int | None
    season: int | None
    episode: int | None
    # The name of its file.
    name: str


@dataclass(frozen=True)
class Fansub:
    # On the film's own time, with the film's words under the Chinese if it has them itself.
    cues: list[Cue]
    # Who made it; None when it does not say.
    by: str | None


async def find(film: Film, dialogue: Dialogue, hear: Callable[[float], None]) -> Fansub | None:
    """The one that fits the film best, None when none does. `hear` gets how far it is, 0 to 1."""
    if not dialogue.times and not dialogue.sound:
        # Nothing tells what belongs to it.
        return None
    async with httpx.AsyncClient(timeout=15) as client:
        found = await _search(client, film, dialogue, _best_fansub, hear)
    return Fansub(*found) if found else None


async def words(film: Film, dialogue: Dialogue) -> list[Cue] | None:
    """What is said in the film, as text in the language it is spoken in, on the film's own time. For a film that has no
    such text itself; None when nobody else has it either."""
    if not dialogue.times and not dialogue.sound:
        return None
    # Most films that do not say what they are in are in English.
    dialogue = replace(dialogue, language=dialogue.language or "eng")
    async with httpx.AsyncClient(timeout=15) as client:
        if dialogue.language == "eng" and (found := await _search(client, film, dialogue, _best_words, lambda _: None)):
            return found
        files = await _opensubtitles(client, film, dialogue.language)
    return await _aside(_best_words, files, dialogue, lambda _: None) if files else None


# ---------- asking ----------
async def _search(
    client: httpx.AsyncClient, film: Film, dialogue: Dialogue, judge: Callable, hear: Callable[[float], None]
):
    """The first that `judge` finds among the library's files, which are asked for by one name of the film at a time."""

    def hear_part(start: float, size: float) -> Callable[[float], None]:
        return lambda done: hear(start + size * done)

    seen: set[str] = set()
    for turn, name in enumerate(_names(film)):
        rows = await _rows(client, name)
        files = [file for gcid, file in rows.items() if gcid not in seen]
        seen |= rows.keys()
        if files:
            # Nobody knows how many names it takes, so each has half of what is left, a part to fetch and one to judge.
            start, size = 1 - 0.5**turn, 0.5 ** (turn + 2)
            files = await _files(client, files, hear_part(start, size))
            if found := await _aside(judge, files, dialogue, hear_part(start + size, size)):
                return found
    return None


def _names(film: Film) -> list[str]:
    """What to ask for, one after the other. Some files are only found by the name of the release, and some episodes
    carry the number of the one before or after."""
    release = Path(film.name).stem
    if film.episode is None:
        return [f"{film.title} {film.year}" if film.year else film.title, release]
    season = 1 if film.season is None else film.season
    around = [number for number in (film.episode - 1, film.episode + 1) if number > 0]
    this, *others = (f"{film.title} S{season:02}E{number:02}" for number in (film.episode, *around))
    return [this, release, *others]


async def _rows(client: httpx.AsyncClient, name: str) -> dict[str, tuple[str, str]]:
    """What the library has under a name: what each file is called and its address, by its hash. Now and then it says for
    no reason that there is nothing."""
    for attempt in range(3):
        try:
            answer = await client.get(_LIBRARY, params={"name": name})
            answer.raise_for_status()
            rows = {
                row["gcid"]: (row["name"], row["url"])
                for row in answer.json()["data"] or []
                if row["ext"].lower() in _KINDS
            }
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            if attempt == 2:
                raise Away("The subtitle library did not answer") from error
        else:
            if rows:
                return rows
    return {}


async def _files(
    client: httpx.AsyncClient, wanted: list[tuple[str, str]], hear: Callable[[float], None]
) -> list[tuple[str, bytes]]:
    """Those files, by name and address, that can be had."""
    turns = asyncio.Semaphore(6)
    came: list[bytes | None] = []

    async def fetch(name: str, url: str) -> tuple[str, bytes | None]:
        async with turns:
            raw = await _file(client, url)
        came.append(raw)
        hear(len(came) / len(wanted))
        return name, raw

    files = await asyncio.gather(*(fetch(name, url) for name, url in wanted))
    if came and all(raw is None for raw in came):
        raise Away("None of the subtitle files came")
    return [(name, raw) for name, raw in files if raw]


async def _file(client: httpx.AsyncClient, url: str) -> bytes | None:
    """What is at an address, nothing when that is no subtitle; None when it does not answer."""
    address = urlsplit(url)
    if address.scheme != "https" or address.hostname not in _HOSTS:
        return b""
    raw = bytearray()
    try:
        async with asyncio.timeout(60), client.stream("GET", url, headers=_NOBODY) as answer:
            if answer.is_client_error:
                return b""
            answer.raise_for_status()
            async for piece in answer.aiter_bytes():
                raw += piece
                if len(raw) > _LARGEST:
                    return b""
    except httpx.HTTPError, httpx.InvalidURL, TimeoutError:
        return None
    return bytes(raw)


async def _opensubtitles(client: httpx.AsyncClient, film: Film, language: str) -> list[tuple[str, bytes]]:
    """The files people use most of those that OpenSubtitles has for a film in a language."""
    asked = {"query": film.title.lower(), "sublanguageid": language}
    if film.episode is not None:
        asked |= {"season": 1 if film.season is None else film.season, "episode": film.episode}
    # The service insists on the order of the alphabet.
    path = "/".join(f"{name}-{quote(str(value), safe='')}" for name, value in sorted(asked.items()))
    try:
        answer = await client.get(f"{_OPENSUBTITLES}/{path}", headers=_NOBODY)
        answer.raise_for_status()
        rows = [
            row
            for row in answer.json()
            if row["SubFormat"] in _KINDS
            and (film.episode is not None or not film.year or abs(int(row["MovieYear"] or 0) - film.year) < 2)
        ]
        rows.sort(key=lambda row: int(row["SubDownloadsCnt"]), reverse=True)
        files = await _files(
            client, [(row["SubFileName"], row["SubDownloadLink"]) for row in rows[:10]], lambda _: None
        )
    except (httpx.HTTPError, ValueError, KeyError, TypeError, Away) as error:
        # A film is not kept waiting for this one, which is old and may go for good.
        logger.warning("OpenSubtitles: %r", error)
        return []
    unpacked = []
    for name, raw in files:
        try:
            unpacked.append((name, zlib.decompressobj(wbits=31).decompress(raw, _LARGEST)))
        except zlib.error:
            continue
    return unpacked


# ---------- comparing ----------
async def _aside(judge: Callable, files: list[tuple[str, bytes]], dialogue: Dialogue, hear: Callable[[float], None]):
    """What `judge` makes of the files. That takes seconds of arithmetic, so a process of its own does it, behind
    everything else this machine has to do."""
    process = await asyncio.create_subprocess_exec(
        "nice", "-n", "19", sys.executable, __file__, judge.__name__,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )  # fmt: skip
    try:
        async with asyncio.timeout(600):
            process.stdin.write(pickle.dumps((files, dialogue)))
            process.stdin.close()
            # A line says how far it is, and after an empty one comes what it has found.
            while (line := await process.stdout.readline()).strip():
                hear(float(line))
            return pickle.loads(await process.stdout.read())
    finally:
        if process.returncode is None:
            process.kill()
        await process.communicate()


def _best_fansub(
    files: list[tuple[str, bytes]], dialogue: Dialogue, hear: Callable[[float], None]
) -> tuple[list[Cue], str | None] | None:
    """The text most people have uploaded, of those that fit the film, and who made it."""
    fit_of, fitting = _fitter(dialogue), []
    for number, (name, raw) in enumerate(files, 1):
        cues = read(raw)
        chinese = [replace(cue, text=" ".join(own)) for cue in cues if (own := by_language(cue.text)[0])]
        if _is_wanted(chinese) and (fit := fit_of(chinese)):
            lines = {re.sub(r"\W", "", cue.text) for cue in chinese if len(cue.text) > 5}
            # By ear one that fits is as good as another, but some leave out more than others.
            quality = fit.quality if dialogue.times else len(chinese)
            fitting.append(_Upload(name, _moved(cues, fit), quality, lines))
        hear(number / len(files))
    if not fitting:
        return None
    best = max(fitting, key=lambda upload: (sum(upload.shares(other) for other in fitting), upload.quality))
    same = [upload for upload in fitting if best.shares(upload)]
    both = [upload for upload in same if _has_under(upload.cues, dialogue.language)]
    if dialogue.words:
        # These can be put under any of them, but somebody who did it by hand did it better. Good times count for more.
        both = [upload for upload in both if upload.quality > 0.9 * best.quality]
    if both:
        best = max(both, key=lambda upload: upload.quality)
    cues = together(_parted(best.cues, dialogue)[0], [])[0]
    if dialogue.words and not both:
        # What it has under the Chinese is another translation.
        cues = [replace(cue, under="") for cue in cues]
    return cues, _maker([f"{upload.name}\n{_parted(upload.cues, dialogue)[1]}" for upload in same])


def _best_words(files: list[tuple[str, bytes]], dialogue: Dialogue, hear: Callable[[float], None]) -> list[Cue] | None:
    """The film's own words out of the file that has most of them."""
    fit_of, fitting = _fitter(dialogue), []
    for number, (_, raw) in enumerate(files, 1):
        cues = spoken([replace(cue, text="\n".join(own)) for cue in read(raw) if (own := by_language(cue.text)[1])])
        if len(cues) in _LINES and is_english(cues) == (dialogue.language == "eng") and (fit := fit_of(cues)):
            cues = _moved(cues, fit)
            quality = len(cues)
            if dialogue.times:
                quality = len(_gaps([cue.start for cue in dialogue.times], [cue.start for cue in cues]))
            fitting.append((quality, cues))
        hear(number / len(files))
    return max(fitting, key=lambda found: found[0])[1] if fitting else None


@dataclass(frozen=True)
class _Fit:
    # How many of the lines begin with one of the film's, or by ear how far this fit stands out from all others.
    quality: float
    # What a subtitle's own time becomes in the film: that times the rate, and the shift after it.
    rate: float
    shift: float


@dataclass(frozen=True)
class _Upload:
    # What people called it.
    name: str
    cues: list[Cue]
    quality: float
    # What is said in Chinese, without punctuation.
    lines: set[str]

    def shares(self, other: _Upload) -> bool:
        """Whether both are one translation."""
        return len(self.lines & other.lines) > 0.6 * min(len(self.lines), len(other.lines))


def _is_wanted(chinese: list[Cue]) -> bool:
    """Whether this is a translation somebody has made, in simplified characters."""
    if len(chinese) not in _LINES or any("\ufffd" in cue.text for cue in chinese):
        return False
    # Only machines end a line of a subtitle with a full stop.
    if sum(cue.text.endswith("。") for cue in chinese) >= 0.3 * len(chinese):
        return False
    text = "".join(cue.text for cue in chinese)
    # The mainland's old characters have a place for all of a simplified text, and Taiwan's for all of the other.
    return len(text.encode("gb2312", "ignore")) > len(text.encode("big5", "ignore"))


def _fitter(dialogue: Dialogue) -> Callable[[list[Cue]], _Fit | None]:
    """What tells how a subtitle's lines sit on the film. That is None when they are another film's, another episode's or
    another cut's."""
    if dialogue.times:
        return partial(_by_times, [cue.start for cue in dialogue.times])
    return partial(_by_ear, _louder(dialogue.sound))


def _by_times(film: list[float], cues: list[Cue]) -> _Fit | None:
    """By when the film's own lines begin."""
    fit = max((_at_rate(cues, rate, film) for rate in _RATES), key=lambda fit: fit.quality)
    moved = _moved(cues, fit)
    if fit.quality < 0.5 or _worst_stretch([cue.start for cue in moved], film) < 0.4:
        return None
    # A line covers what begins under it, or right before it.
    covers = _shown(moved)
    return fit if sum(covers(start, start + 0.5) for start in film) >= 0.7 * len(film) else None


def _at_rate(cues: list[Cue], rate: float, film: list[float]) -> _Fit:
    """The best fit at one of the rates."""
    starts = [cue.start * rate for cue in cues]
    # The right shift is the distance that most pairs of lines have.
    steps = Counter(
        round((there - start) * 5)
        for start in starts
        for there in film[bisect_left(film, start - 120) : bisect_right(film, start + 120)]
    )
    best = _Fit(0, rate, 0)
    for step, _ in steps.most_common(5):
        shift = step / 5
        shift += median(_gaps([start + shift for start in starts], film) or [0])
        quality = len(_gaps([start + shift for start in starts], film)) / len(starts)
        if quality > best.quality:
            best = _Fit(quality, rate, shift)
    return best


def _gaps(starts: list[float], film: list[float]) -> list[float]:
    """How far the film's lines are from those of these that begin with one."""
    gaps = []
    for start in starts:
        after = bisect_left(film, start)
        gap = min((there - start for there in film[max(0, after - 1) : after + 1]), key=abs)
        if abs(gap) <= _NEAR:
            gaps.append(gap)
    return gaps


def _worst_stretch(starts: list[float], film: list[float]) -> float:
    """The smallest part that fits in any ten minutes: another cut fits before the scene it lacks and not after it."""
    stretches: dict[int, list[float]] = {}
    for start in starts:
        stretches.setdefault(int(start // 600), []).append(start)
    return min((len(_gaps(part, film)) / len(part) for part in stretches.values() if len(part) >= 15), default=0)


def _louder(levels: list[float]) -> list[float]:
    """How much louder each moment is than the four seconds before and after it, since a whole scene can be loud without
    a word; as a running sum."""
    size, sums = len(levels), [0.0, *accumulate(levels)]
    around = [(max(0, at - 80), min(size, at + 81)) for at in range(size)]
    return [
        0.0,
        *accumulate(
            level - (sums[end] - sums[start]) / (end - start)
            for level, (start, end) in zip(levels, around, strict=True)
        ),
    ]


def _by_ear(louder: list[float], cues: list[Cue]) -> _Fit | None:
    """By the one shift at which the film is louder under the lines than around them. For another film's there is none:
    many are about as good as the best then."""
    # Twenty levels are a second. Every half second up to two minutes either way is tried, and there is nothing to hear
    # beyond the film.
    size, reach, step = len(louder) - 1, 2400, 10
    louder = [0.0] * reach + louder + [louder[-1]] * reach
    tried: list[float] = []
    turns = []
    for rate in _RATES:
        lines = [(min(size, int(cue.start * rate * 20)), min(size, int(cue.end * rate * 20))) for cue in cues]
        stretches: dict[int, list[list[float]]] = {}
        for start, end in lines:
            under = map(sub, *(louder[at : at + 2 * reach + 1 : step] for at in (end, start)))
            stretches.setdefault(start // 12000, []).append(list(under))
        parts = [(len(group), list(map(sum, zip(*group, strict=True)))) for group in stretches.values()]
        tried += map(sum, zip(*(part for _, part in parts), strict=True))
        turns.append((rate, lines, parts))
    best = max(range(len(tried)), key=tried.__getitem__)
    turn, place = divmod(best, len(tried) // len(_RATES))
    rate, lines, parts = turns[turn]
    near = range(max(0, place * step - 8), min(2 * reach, place * step + 8) + 1, 2)
    shift = max(near, key=lambda at: sum(louder[end + at] - louder[start + at] for start, end in lines)) - reach
    fit = _Fit(_stands_out(tried, best), rate, shift / 20)
    # Of 12000 wrong files none came to more than 5.1, and of 190 right ones none to less than 13.
    if fit.quality < 8 or lines[-1][1] + shift < 0.7 * size:
        return None
    # As with the times, another cut fits only in a part of it.
    return fit if all(_stands_out(part, place) > 2.5 for count, part in parts if count >= 40) else None


def _stands_out(values: list[float], place: int) -> float:
    """By how many standard deviations the one in this place, or right beside it, is above all of them."""
    return (max(values[max(0, place - 1) : place + 2]) - fmean(values)) / (pstdev(values) or 1)


def _shown(cues: list[Cue]) -> Callable[[float, float], bool]:
    """Tells whether any of these is there at some time between two moments."""
    starts, until = [cue.start for cue in cues], list(accumulate((cue.end for cue in cues), max))
    return lambda start, end: (before := bisect_left(starts, end)) > 0 and until[before - 1] > start


def _moved(cues: Iterable[Cue], fit: _Fit) -> list[Cue]:
    """These on the film's own time, without what would come before it begins."""
    moved = [replace(cue, start=cue.start * fit.rate + fit.shift, end=cue.end * fit.rate + fit.shift) for cue in cues]
    return [replace(cue, start=max(0.0, cue.start)) for cue in moved if cue.end > 0]


def _has_under(cues: list[Cue], language: str | None) -> bool:
    """Whether the film's own language stands under the Chinese."""
    # As for `words`, a film that does not say what it is in is taken for an English one.
    return is_bilingual(cues) and is_english(in_two(cues)) == (language in ("eng", None))


def _parted(cues: list[Cue], dialogue: Dialogue) -> tuple[list[Cue], str]:
    """What belongs to the film, and what its maker says of the subtitle."""
    speaks = _shown(dialogue.times or [])
    silent = [dialogue.times is not None and not speaks(cue.start + 0.2, cue.end - 0.2) for cue in cues]
    until = [0.0, *accumulate((cue.end for cue in cues), max)]
    after = [*(cue.start for cue in cues[1:]), float("inf")]
    credits = []
    for cue, is_silent, before, next_start in zip(cues, silent, until, after, strict=False):
        is_second = before > cue.start + 0.2 or next_start < cue.end - 0.2
        if (is_silent or is_second) and (_CREDIT.search(cue.text) or _LIKELY.search(cue.text)):
            credits.append(cue)
    said, around = [], False
    for cue, is_silent in zip(cues, silent, strict=True):
        around = is_silent and (around or bool(_AROUND.search(cue.text)))
        # A name comes and goes with what its owner did.
        beside = (
            is_silent
            and not _LYRIC.search(cue.text)
            and any(abs(cue.start - credit.start) < 1 and abs(cue.end - credit.end) < 1 for credit in credits)
        )
        if around or beside or cue in credits:
            continue
        if text := "\n".join(line for line in cue.text.split("\n") if not _CREDIT.search(line)):
            said.append(replace(cue, text=text))
    return said, "\n".join(cue.text for cue in credits)


def _maker(credits: list[str]) -> str | None:
    """Who made a translation, as most of its uploads say."""
    signed = Counter()
    for text in credits:
        known = [name for name, signs in _MAKERS.items() if re.search(signs, text, re.IGNORECASE)]
        signed.update(known or {f"{name}字幕组" for name in _MAKER.findall(text)})
    return signed.most_common(1)[0][0] if signed else None


if __name__ == "__main__":
    # This is the process of `_aside`.
    judged = globals()[sys.argv[1]](*pickle.load(sys.stdin.buffer), lambda done: print(done, flush=True))
    print(flush=True)
    sys.stdout.buffer.write(pickle.dumps(judged))
