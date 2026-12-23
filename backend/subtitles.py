"""Subtitle files from a phone, kept as UTF-8."""

import codecs
import re
import secrets
import time
from pathlib import Path

from charset_normalizer import from_bytes

import config
from library import SUBTITLE_SUFFIXES

_DAY = 86400
_BOMS = (
    # UTF-32 comes first: its mark begins with that of UTF-16.
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)
# Hong Kong's Big5 also reads Taiwan's, with the characters Windows adds to that.
_OTHERS = ["gb18030", "big5hkscs", "cp1252"]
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


def _encoding(raw: bytes) -> str:
    for bom, encoding in _BOMS:
        if raw.startswith(bom):
            return encoding
    sample = raw[:512]
    if len(sample) >= 16:
        even = sample[::2].count(0) / len(sample[::2])
        odd = sample[1::2].count(0) / len(sample[1::2])
        if odd > 0.3 and even < 0.05:
            return "utf-16-le"
        if even > 0.3 and odd < 0.05:
            return "utf-16-be"
    try:
        raw.decode()
        return "utf-8-sig"
    except UnicodeDecodeError:
        # Only the lines beyond ASCII tell anything, and they can be few.
        foreign = b"\n".join(line for line in raw.splitlines() if not line.isascii())
        if (best := from_bytes(foreign, cp_isolation=_OTHERS).best()) is None:
            raise
        return best.encoding


def decode(raw: bytes) -> str:
    """The text of a subtitle file; UnicodeError when it holds none."""
    text = raw.decode(_encoding(raw))
    if "\0" in text:
        raise UnicodeError("Text holds no NUL")
    return text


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
