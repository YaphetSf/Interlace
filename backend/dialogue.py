"""What is said in a film, and when: from its own subtitle track, a file beside it, or else its sound."""

import asyncio
import logging
import math
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from cues import Cue, is_chinese, is_english, read, spoken

logger = logging.getLogger("interlace.dialogue")

# ffmpeg reads the whole film, so everything else on this machine goes first.
_GENTLY = ("nice", "-n", "19", *(("ionice", "-c3") if sys.platform == "linux" else ()))
_TEXTS = {"subrip", "ass", "ssa", "mov_text", "webvtt", "text"}
_PICTURES = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}
# Subtitles that leave out most of what is said, or are of something else.
_PARTIAL = re.compile(r"forced|\bsigns?\b|\bsongs?\b|lyrics|karaoke|comment", re.IGNORECASE)
# Those with every sound in them as well.
_FULL = re.compile(r"\bsdh\b|\bcc\b|hearing", re.IGNORECASE)
# The three letters Matroska and OpenSubtitles have for a language, with all else that tags and names call it.
_LANGUAGES = {
    "eng": "en english",
    "chi": "zh zho cmn yue chs cht chinese",
    "jpn": "ja japanese",
    "kor": "ko korean",
    "fre": "fr fra french",
    "ger": "de deu german",
    "spa": "es spanish",
    "ita": "it italian",
    "por": "pt portuguese",
    "dut": "nl nld dutch",
    "swe": "sv swedish",
    "dan": "da danish",
    "nor": "no nb nn nob nno norwegian",
    "fin": "fi finnish",
    "ice": "is isl icelandic",
    "pol": "pl polish",
    "cze": "cs ces czech",
    "hun": "hu hungarian",
    "rum": "ro ron romanian",
    "gre": "el ell greek",
    "rus": "ru russian",
    "ukr": "uk ukrainian",
    "tur": "tr turkish",
    "ara": "ar arabic",
    "heb": "he hebrew",
    "per": "fa fas persian",
    "hin": "hi hindi",
    "tha": "th thai",
    "vie": "vi vietnamese",
    "ind": "id indonesian",
}
_CODES = {name: code for code, names in _LANGUAGES.items() for name in (code, *names.split())}


@dataclass(frozen=True)
class Dialogue:
    # When something is said, by the film's own subtitle; the text is empty where that is pictures. None when it has none.
    times: list[Cue] | None
    # The same as text, only what is said, in the language the film is spoken in. None when there is no such text.
    words: list[Cue] | None
    # What the film is spoken in, by the tag of the sound track that plays by itself, else what it was first made in; None
    # when nothing tells.
    language: str | None
    # How loud it is where speech is, one number for every 50 ms. Only for a film without `times`.
    sound: list[float] | None = None
    # The stream index of a track without a label that turned out to be in Chinese.
    chinese: int | None = None
    # What the film's own Chinese says, of that track or of the one it was known to have.
    own: list[Cue] | None = None


@dataclass
class _Source:
    # Its stream index in the film, or the file beside it.
    place: int | Path
    is_text: bool
    language: str | None
    # Whether it has the sounds in it as well.
    is_full: bool
    cues: list[Cue] = field(default_factory=list)


async def of(
    video: Path,
    media: dict,
    subtitles: list[dict],
    original: str | None,
    hear: Callable[[float], None],
    own: int | Path | None = None,
) -> Dialogue:
    """`media` and `subtitles` as the catalog has them for this file, and `original` the language TMDB has for the film;
    `hear` gets how far it is, 0 to 1. `own` is where the film's Chinese is when it is known to have that as text: the
    stream index of a track, or a file beside it."""
    length, far = media["duration"], 0.0
    track = next((number for number, track in enumerate(media["audio"]) if track["default"]), 0)
    language = media["audio"] and _spoken_in(media["audio"][track]["language"]) or _spoken_in(original)

    def hear_time(time: float) -> None:
        # Where the subtitles are of no use the sound is heard after them, and that is from the beginning again.
        nonlocal far
        if time / length > far:
            far = min(1.0, time / length)
            hear(far)

    tracks, beside = _tracks(media["subtitles"], own), _beside(subtitles, own)
    await _read_tracks(video, tracks, hear_time)
    await asyncio.to_thread(_read_files, beside, {file.place: file.place for file in beside})
    sources = [*tracks, *beside]
    chinese = next((source for source in sources if source.place == own), None)
    for source in sources:
        if source.is_text and source.language is None:
            if is_chinese(source.cues):
                source.language = "chi"
                if own is None:
                    chinese = chinese or source
            elif is_english(source.cues):
                source.language = "eng"
    said = Dialogue(None, None, language)
    if chinese and chinese.cues:
        unknown = own is None and isinstance(chinese.place, int)
        said = replace(said, chinese=chinese.place if unknown else None, own=chinese.cues)

    def rank(source: _Source) -> tuple:
        wanted = language or "eng"
        other = 0 if source.language == wanted else 1 if source.language is None else 2
        in_chinese = 2 if source is chinese else source.language == "chi"
        return in_chinese, not source.is_text, other, source.is_full, isinstance(source.place, Path)

    for source in sorted(sources, key=rank):
        times = spoken(source.cues) if source.is_text else source.cues
        # Nobody makes a film with less than a line a minute: these are the signs, or what is said in another language.
        if not times or len(times) * 60 < length and source is not chinese:
            continue
        # A text in a language nobody can name is the film's own, unless that is English.
        is_own = language in (None, source.language) or source.language is None and language != "eng"
        has_words = source.is_text and source.language != "chi" and is_own
        return replace(said, times=times, words=times if has_words else None)
    return replace(said, sound=await _sound(video, track, hear_time) if media["audio"] else None)


def _tracks(subtitles: list[dict], own: int | Path | None) -> list[_Source]:
    """The film's own subtitles with all that is said, and its Chinese."""
    return [
        _Source(
            track["index"],
            track["codec"] in _TEXTS,
            "chi" if track["index"] == own else _language(track["language"]) or _language(track["title"]),
            bool(_FULL.search(track["title"] or "")),
        )
        for track in subtitles
        if track["codec"] in _TEXTS | _PICTURES
        and (track["index"] == own or not track["forced"] and not _PARTIAL.search(track["title"] or ""))
    ]


def _beside(subtitles: list[dict], own: int | Path | None) -> list[_Source]:
    """The same out of the files beside it."""
    return [
        _Source(
            Path(file["path"]),
            True,
            "chi" if Path(file["path"]) == own else _language(file["label"]),
            bool(_FULL.search(file["label"])),
        )
        for file in subtitles
        if Path(file["path"]) == own or not _PARTIAL.search(file["label"])
    ]


def _spoken_in(tag: str | None) -> str | None:
    """The language that a sound track's tag or TMDB names, which can be one that is not in the list here."""
    return _language(tag) or (None if tag in (None, "und", "mul", "mis", "zxx", "xx") else tag)


def _language(said: str | None) -> str | None:
    """The first language that a tag, a title or a label names."""
    words = re.findall(r"[^\W\d_]+", (said or "").lower())
    return next((_CODES[word] for word in words if word in _CODES), None)


# ---------- reading ----------
async def _read_tracks(video: Path, tracks: list[_Source], hear: Callable[[float], None]) -> None:
    """All of them in one go, since that takes the whole film. `hear` gets how far it is, in seconds."""
    if not tracks:
        return

    def look_at(line: bytes) -> None:
        if not line.startswith(b"#"):
            hear(int(line) / 1000)

    # Subtitles can have nothing for half of a film, so the times of its key pictures tell how far it is.
    clock = ["-map", "0:V:0", "-c", "copy", "-bsf:v", "noise=drop=not(key)", "-f", "mkvtimestamp_v2", "-"]
    with TemporaryDirectory() as folder:
        # Each has a file of its own: in one they would wait for each other.
        files = {track.place: Path(folder, str(track.place)) for track in tracks}
        written = [
            word
            for track in tracks
            for word in (
                *("-map", f"0:{track.place}"),
                *(("-f", "srt") if track.is_text else ("-c", "copy", "-f", "framecrc")),
                files[track.place],
            )
        ]
        await _ffmpeg(look_at, "-i", video, *clock, *written)
        await asyncio.to_thread(_read_files, tracks, files)


def _read_files(sources: list[_Source], files: Mapping[int | Path, Path]) -> None:
    """Gives each of the sources what is in its file."""
    for source in sources:
        try:
            raw = files[source.place].read_bytes()
        except OSError as error:
            logger.warning("%s can't be read: %s", source.place, error)
        else:
            source.cues = read(raw) if source.is_text else _pictures(raw.decode())


def _pictures(listed: str) -> list[Cue]:
    """When there is something on a track of pictures, by ffmpeg's list of its packets. A large one brings a picture. That
    goes with the next one, which is small if it brings none, or earlier if it says how long it lasts."""
    # After its stream each has two times, how long it lasts, its size and more.
    found = re.findall(r"^0, *-?\d+, *(-?\d+), *(\d+), *(\d+),", listed, re.MULTILINE)
    packets = [tuple(map(int, packet)) for packet in found]
    ends = [*(time for time, _, _ in packets[1:]), math.inf]
    shown = [
        (time, min(time + (lasts or math.inf), end))
        for (time, lasts, size), end in zip(packets, ends, strict=False)
        if size > 200
    ]
    # How long a tick of these is stands above them, as "#tb 0: 1/1000".
    ticks, second = map(int, re.search(r"^#tb 0: (\d+)/(\d+)", listed, re.MULTILINE).groups()) if shown else (1, 1)
    return [Cue(time * ticks / second, end * ticks / second, "") for time, end in shown if 0 <= time < end < math.inf]


async def _sound(video: Path, track: int, hear: Callable[[float], None]) -> list[float] | None:
    """How loud every 50 ms of a sound track are at the pitch of speech, in dB. `hear` gets how far it is, in seconds."""
    levels = []

    def look_at(line: bytes) -> None:
        if b"RMS_level=" in line:
            # Silence has no end downwards.
            levels.append(max(-90.0, float(line.split(b"=")[1])))
            hear(len(levels) / 20)

    await _ffmpeg(
        look_at,
        *("-i", video, "-map", f"0:a:{track}", "-af"),
        # With one channel and few samples from the start the rest is hardly any work.
        "aresample=8000:ochl=mono:osf=s16,highpass=f=200,lowpass=f=3500,asetnsamples=n=400:p=0,"
        "astats=metadata=1:reset=1:measure_perchannel=none:measure_overall=RMS_level,"
        "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file=-",
        *("-f", "null", "-"),
    )
    return levels or None


async def _ffmpeg(look_at: Callable[[bytes], None], *arguments: str | Path) -> None:
    """Has ffmpeg do this. `look_at` gets the lines it puts out as they come."""
    process = await asyncio.create_subprocess_exec(
        *_GENTLY, "ffmpeg", "-v", "fatal", *arguments,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )  # fmt: skip
    try:
        async for line in process.stdout:
            look_at(line)
        if await process.wait():
            logger.warning("ffmpeg could not read all of the film")
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
