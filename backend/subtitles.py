"""Which subtitle a video is seen with, and those from a phone, kept as UTF-8."""

import re
import secrets
import time
from collections.abc import Sequence
from pathlib import Path

import bookmarks
import config
import library
from cues import decode
from library import SUBTITLE_SUFFIXES

_DAY = 86400
# The language a subtitle file's name ends in, with a region or a second one: zh-Hans, pt-BR, chs&eng. Chinese releases
# name it in Chinese, so a word that is not ASCII counts.
_LANGUAGE = re.compile(
    r"(?:^|[ ._\-])((?:[^\x00-\x7f]+|"
    r"ar|ara|arabic|cs|cze|ces|czech|da|dan|danish|de|ger|deu|german|el|gre|ell|greek|en|eng|english|es|spa|"
    r"spanish|fi|fin|finnish|fr|fre|fra|french|he|heb|hebrew|hin|hindi|hu|hun|hungarian|id|ind|indonesian|it|"
    r"ita|italian|ja|jpn|japanese|ko|kor|korean|nl|dut|nld|dutch|no|nor|norwegian|pl|pol|polish|pt|por|"
    r"portuguese|ro|rum|ron|romanian|ru|rus|russian|sv|swe|swedish|th|tha|thai|tr|tur|turkish|uk|ukr|ukrainian|"
    r"vi|vie|vietnamese|zh|chi|zho|chinese|chs|cht|cn|tw|hk|sc|tc"
    r")(?:[-_&+]\w+)?)$",
    re.IGNORECASE,
)


def choice(people: Sequence[str], video: Path) -> dict | None:
    """What these people see a video of the library with; None when nobody has chosen and it has no Chinese one."""
    try:
        files = library.scan_title(bookmarks.title_id(video))["files"]
    except library.NotFound:
        files = []
    return bookmarks.subtitle_choice(people, video, files)


def _label(name: str, video: Path | None) -> str:
    """What tells a subtitle from the others of its video: what its name has after the video's, else the language it
    ends in, else all of it."""
    stem = Path(name).stem
    if video and (own := re.fullmatch(rf"{re.escape(video.stem)}(?:[ ._\-](.*))?", stem)):
        return (own[1] or "").strip(" ._-")
    language = _LANGUAGE.search(stem)
    return language[1] if language else stem


def _for_a_day(name: str) -> Path:
    folder = config.DATA_DIR / "subtitles"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.iterdir():
        if old.stat().st_mtime < time.time() - _DAY:
            old.unlink(missing_ok=True)
    return folder / f"{secrets.token_hex(4)}.{name}"


def save(name: str, raw: bytes, video: Path | None) -> tuple[Path, str]:
    """Keeps a subtitle beside its video, where it replaces the one with the same label, or for a day when it is a
    stream's. Gives its place and label."""
    text = decode(raw)
    label = _label(name, video)
    suffix = Path(name).suffix.lower()
    if video is None:
        path = _for_a_day(name)
    else:
        # A file's name holds 255 bytes.
        label = label.encode()[: max(0, 250 - len(video.stem.encode()))].decode(errors="ignore")
        stem = f"{video.stem}.{label}" if label else video.stem
        for other in SUBTITLE_SUFFIXES:
            video.with_name(stem + other).unlink(missing_ok=True)
        path = video.with_name(stem + suffix)
    path.write_bytes(text.encode())
    return path, label
