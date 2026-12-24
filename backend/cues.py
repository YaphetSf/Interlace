"""Subtitle files as cues: reading any kind of them, writing .srt, and putting Chinese and the film's own words together."""

import codecs
import html
import math
import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from itertools import pairwise

from charset_normalizer import from_bytes

_BOMS = (
    # UTF-32 comes first: its mark begins with that of UTF-16.
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)
# Hong Kong's Big5 also reads Taiwan's, with the characters Windows adds to that.
_USUAL = ["gb18030", "big5hkscs", "cp1252"]
# WebVTT leaves out the hours where there are none.
_TIME = re.compile(r"(?:(\d{1,3}):)?(\d\d?):(\d\d)[.,:](\d{1,3})")
# Tags, and characters that only say which way text runs.
_MARKUP = re.compile(r"\{[^{}]*\}|<[^<>\n]*>|[\u200b\u200e\u200f\u202a-\u202e\u2060\ufeff]")
# What .ass draws, also where a conversion has lost the tag that says it is no text.
_DRAWING = re.compile(r"\\p[1-9]|^m(?:\s+-?[\d.]+){2}(?:\s+(?:-?[\d.]+|[mnlbspc]))*\s*$")

# Before the Chinese and before what is under it. Kodi hands these on to its renderer, and the phones' player drops them.
# A Chinese font stands smaller in its line than a Latin one of the same size, so the Chinese is only a bit larger with
# numbers this far apart.
_LARGE = r"{\fscx130\fscy130}"
_SMALL = r"{\fscx66\fscy66\1c&HD1D1D1&}"

_HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
# The letters of Japanese and Korean, which have Chinese characters beside them.
_KANA_HANGUL = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\uac00-\ud7a3]")
_ENGLISH = re.compile(
    r"\b(?:the|you|and|that|what|this|have|with|your|she|they|i['’]m|it['’]s|don['’]t)\b", re.IGNORECASE
)

_SOUND = re.compile(r"[\[【][^\[\]【】]*[\]】]|[(（][^()（）]*[)）]")
_MUSIC = re.compile(r"[♩♪♫♬]|^[ -]*[#*]+|(?<![#*])[#*]++ *$", re.MULTILINE)
# Who speaks, in front of a line: "MAN 2: ", "- Wayne: ", or only ": " where a sound was described.
_SPEAKER = re.compile(r"^([ >‐–—-]*+)((?:[^\W\d_](?:[\w.,'’&#/-]| (?! )){0,30}?)?) *:(?=\s|$)", re.MULTILINE)
_MAKERS = re.compile(
    r"open\W?subtitles|addic7ed|subscene|podnapisi|tvsubtitles|\bosdb\b|\bwww\.|\bhttps?:|"
    r"\b(?:subtitles?|subtitling|subs|captions?|captioning|transcript|sync(?:ed|hroni[sz]ed)?|corrections?|"
    r"corrected|encoded|ripped|translated|translation)\b.{0,30}\b(?:by|from|sponsored)\b|"
    r"\brate this subtitle\b|\bvip member\b|\badvertise your product\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class Cue:
    # In seconds.
    start: float
    end: float
    # Its lines, joined by a line break and without markup. Empty where it is a picture.
    text: str
    # The film's own words below the Chinese, on one line. The text is only the Chinese then.
    under: str = ""


def decode(raw: bytes) -> str:
    """The text of a subtitle file; UnicodeError when it holds none."""
    if wide := next((encoding for bom, encoding in _BOMS if raw.startswith(bom)), None) or _without_mark(raw):
        # Many end in half a character.
        text = raw.decode(wide, "ignore")
    else:
        text = raw.decode("utf-8-sig", "replace")
        broken = text.count("\ufffd") - raw.count("\ufffd".encode())
        # A few broken characters do not make it another encoding.
        if broken * 10 > sum(not character.isascii() for character in text):
            # Only the lines beyond ASCII tell anything, and they can be few.
            foreign = b"\n".join(line for line in raw.splitlines() if not line.isascii())
            guess = from_bytes(foreign, cp_isolation=_USUAL).best() or from_bytes(foreign).best()
            if guess is None:
                raise UnicodeError("Text is in some encoding")
            text = raw.decode(guess.encoding)
    if "\0" in text or not text.strip():
        raise UnicodeError("Text holds characters, and no NUL")
    return text


def _without_mark(raw: bytes) -> str | None:
    """Which UTF-16 it is, when it does not begin with the mark for that."""
    sample = raw[:512]
    if len(sample) < 16:
        return None
    even, odd = (sample[first::2].count(0) / (len(sample) // 2) for first in (0, 1))
    if odd > 0.3 and even < 0.05:
        return "utf-16-le"
    return "utf-16-be" if even > 0.3 and odd < 0.05 else None


def read(raw: bytes) -> list[Cue]:
    """The cues of a subtitle file, whatever its kind and encoding, in their order; none when it holds none."""
    try:
        text = re.sub(r"\r\n?", "\n", decode(raw))
    except UnicodeError:
        return []
    events = re.split(r"^\[Events\]\s*$", text, maxsplit=1, flags=re.MULTILINE | re.IGNORECASE)
    found = _events(events[1]) if len(events) == 2 else _blocks(text)
    cues: list[Cue] = []
    latest: dict[str, int] = {}
    for cue in sorted(found, key=lambda cue: (cue.start, cue.end)):
        if cue.end <= cue.start or not re.search(r"\w", cue.text):
            continue
        before = latest.get(cue.text)
        if before is not None and cue.start - cues[before].end < 0.05:
            # What moves is written anew for every picture.
            cues[before] = replace(cues[before], end=max(cues[before].end, cue.end))
        else:
            latest[cue.text] = len(cues)
            cues.append(cue)
    # Some have a cue for each of two languages.
    alike: list[list[Cue]] = []
    for cue in cues:
        if alike and abs(cue.start - alike[-1][0].start) < 0.1 and abs(cue.end - alike[-1][0].end) < 0.1:
            alike[-1].append(cue)
        else:
            alike.append([cue])
    return _without_seams([several[0] if len(several) == 1 else _as_one(several) for several in alike])


def _without_seams(cues: list[Cue]) -> list[Cue]:
    """Without the moments when one is still there and the next one already. Some files have that as a cue with the lines
    of both, and it is gone before anybody can read it."""
    whole = cues[:1]
    for cue, after in pairwise([*cues[1:], Cue(math.inf, math.inf, "")]):
        lines, earlier, later = (set(one.text.split("\n")) for one in (cue, whole[-1], after))
        is_moment = cue.end - cue.start < 0.5 and cue.start - whole[-1].end < 0.05 and after.start - cue.end < 0.05
        if not (is_moment and lines & earlier and lines & later and lines <= earlier | later):
            whole.append(cue)
    return whole


def _as_one(cues: list[Cue]) -> Cue:
    """Several that are there together, with nothing twice."""
    lines = dict.fromkeys(line for cue in cues for line in cue.text.split("\n") if line)
    under = dict.fromkeys(cue.under for cue in cues if cue.under)
    return Cue(cues[0].start, max(cue.end for cue in cues), "\n".join(lines), " ".join(under))


def _events(section: str) -> Iterable[Cue]:
    """The lines of an .ass or .ssa."""
    fields: list[str] = []
    for line in section.split("\n"):
        kind, _, rest = line.partition(":")
        if kind == "Format":
            fields = [field.strip().lower() for field in rest.split(",")]
        elif kind == "Dialogue":
            # The text comes last, and only there a comma is a comma.
            event = dict(zip(fields, rest.split(",", max(0, len(fields) - 1)), strict=False))
            start, end = _TIME.search(event.get("start", "")), _TIME.search(event.get("end", ""))
            if start and end and not _DRAWING.search(event.get("text", "")):
                yield Cue(_seconds(*start.groups()), _seconds(*end.groups()), _plain(event.get("text", "")))


def _blocks(text: str) -> Iterable[Cue]:
    """The cues of an .srt or .vtt. What is between two lines of times is the first one's text, but for the number that
    stands right before the second."""
    lines, is_vtt = text.split("\n"), text.lstrip("\ufeff").startswith("WEBVTT")
    marks = [(at, times) for at, line in enumerate(lines) if "-->" in line and len(times := _TIME.findall(line)) > 1]
    for (at, times), (after, _) in pairwise([*marks, (len(lines) + 1, [])]):
        said = lines[at + 1 : after]
        if after <= len(lines) and said and said[-1].strip().isdigit():
            said.pop()
        if is_vtt and "" in said:
            # What comes after an empty line there is a name, a note or a style.
            said = said[: said.index("")]
        said = "\n".join(said)
        if not _DRAWING.search(said.strip()):
            yield Cue(_seconds(*times[0]), _seconds(*times[1]), _plain(said))


def _seconds(hours: str | None, minutes: str, seconds: str, fraction: str) -> float:
    return int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds) + int(fraction) / 10 ** len(fraction)


def _plain(text: str) -> str:
    text = _MARKUP.sub("", re.sub(r"\\[Nn]", "\n", text).replace("\\h", " "))
    lines = (" ".join(line.split()) for line in html.unescape(text).split("\n"))
    return "\n".join(line for line in lines if line)


def srt(cues: Iterable[Cue]) -> str:
    return "\n".join(
        f"{number}\n{_stamp(cue.start)} --> {_stamp(cue.end)}\n{_sized(cue)}\n" for number, cue in enumerate(cues, 1)
    )


def _sized(cue: Cue) -> str:
    """Its lines, large where they are in Chinese. One that nobody has translated is as small as the words under others."""
    parts = [(_LARGE if by_language(cue.text)[0] else _SMALL, cue.text), (_SMALL, cue.under)]
    # A brace in what is said would swallow all up to the next one, and an empty line would end the cue.
    return "\n".join(size + re.sub(r"[{}]|\n(?=\s*\n)", "", part) for size, part in parts if part)


def _stamp(seconds: float) -> str:
    whole = round(seconds * 1000)
    return f"{whole // 3600000:02}:{whole // 60000 % 60:02}:{whole // 1000 % 60:02},{whole % 1000:03}"


def by_language(text: str) -> tuple[list[str], list[str]]:
    """The lines of a cue that are in Chinese, and the others."""
    chinese, others = [], []
    for line in text.split("\n"):
        (chinese if _HAN.search(line) and not _KANA_HANGUL.search(line) else others).append(line)
    return chinese, others


def is_chinese(cues: list[Cue]) -> bool:
    """Whether these are in Chinese, alone or with another language."""
    return sum(bool(by_language(cue.text)[0]) for cue in cues) * 2 > len(cues)


def is_bilingual(cues: list[Cue]) -> bool:
    """Whether most of these Chinese cues have another language's words with them."""
    parts = [(cue.under, *by_language(cue.text)) for cue in cues]
    both = [bool(under or others) for under, chinese, others in parts if chinese]
    return sum(both) * 2 > len(both)


def is_english(cues: list[Cue]) -> bool:
    """Whether these are in English, or what is under them if there is something."""
    text = " ".join(cue.under or cue.text for cue in cues)
    # These are every sixth word or so of an English dialogue, and hardly one in a hundred of another language's.
    return len(_ENGLISH.findall(text)) * 15 > len(re.findall(r"\w+", text))


def spoken(cues: list[Cue]) -> list[Cue]:
    """Only what is said: without sounds described, names of who speaks, signs for music and whoever made them."""
    # A bracket can stand in another.
    bare = [
        replace(cue, text=_MUSIC.sub("", _SOUND.sub("", _SOUND.sub("", cue.text))))
        for cue in cues
        if not _MAKERS.search(cue.text)
    ]
    # A file that names who speaks does it all the time. Otherwise "Listen:" is part of what is said.
    names = [name for cue in bare for _, name in _SPEAKER.findall(cue.text) if name[:1].isupper()]

    def without_name(found: re.Match) -> str:
        name = found[2]
        return found[1] if not name or name.isupper() or len(names) >= 10 and name[0].isupper() else found[0]

    said = []
    for cue in bare:
        lines = [" ".join(line.split()) for line in _SPEAKER.sub(without_name, cue.text).split("\n")]
        lines = [line for line in lines if re.search(r"\w", line)]
        if len(lines) == 1:
            # The other one of the two who spoke only made a sound.
            lines = [lines[0].lstrip("‐–—- ")]
        if lines:
            said.append(replace(cue, text="\n".join(lines)))
    return said


def in_turn(cues: Iterable[Cue]) -> list[Cue]:
    """The same in their order, none over the next. One that would be gone before it can be read stands with the next."""
    apart: list[Cue] = []
    for cue in sorted(cues, key=lambda cue: cue.start):
        if apart and cue.start < (last := apart[-1]).end:
            if cue.start - last.start < min(1, last.end - cue.start):
                cue = _as_one([apart.pop(), cue])
            else:
                apart[-1] = replace(last, end=cue.start)
        apart.append(cue)
    return apart


def in_two(cues: list[Cue]) -> list[Cue]:
    """These with the other language under the Chinese, if most of them have one. In a subtitle that is only in Chinese
    another language's word is a name that somebody says, and stays where it is."""
    if not is_bilingual(cues):
        return cues
    parts = [by_language(cue.text) for cue in cues]
    return [
        cue if cue.under else replace(cue, text="\n".join(chinese), under=" ".join(others))
        for cue, (chinese, others) in zip(cues, parts, strict=True)
    ]


def together(chinese: list[Cue], words: list[Cue]) -> tuple[list[Cue], dict[int, str]]:
    """The Chinese lines, each with the film's own words under it, and the Chinese of each of the `words` by its number.
    One without a number there has no Chinese yet. Without `words` it is what the Chinese itself has under it."""
    # One without any Chinese has not been translated yet.
    chinese = in_turn(cue for cue in in_two(chinese) if cue.text or not words)
    starts = [cue.start for cue in chinese]
    under: dict[int, list[str]] = {}
    given: dict[int, str] = {}
    # The lines that have a part of what the film says at once.
    spread: set[int] = set()
    for number, word in enumerate(words):
        shared = {}
        for at in range(max(0, bisect_right(starts, word.start) - 1), bisect_left(starts, word.end)):
            line = chinese[at]
            time = min(line.end, word.end) - max(line.start, word.start)
            if time >= 0.3 * min(line.end - line.start, word.end - word.start):
                shared[at] = time
        if shared:
            most = max(shared, key=shared.get)
            under.setdefault(most, []).append(word.text)
            given[number] = chinese[most].text
        if len(shared) > 1:
            spread |= shared.keys()
    lines = []
    for at, cue in enumerate(chinese):
        said = " ".join(under.get(at, []))
        if at in spread or not said:
            # Whoever made it has parted a sentence of the film's as the Chinese is, if they have the words at all.
            said = cue.under or said
        lines.append(_over(cue, cue.text, said))
    return lines, given


def translated(words: list[Cue], chinese: Mapping[int, str]) -> list[Cue]:
    """Those of the `words` that have Chinese by their number, with it above them."""
    return [_over(word, chinese[number], word.text) for number, word in enumerate(words) if number in chinese]


def _over(cue: Cue, chinese: str, words: str) -> Cue:
    """A cue with these words under this Chinese, but for a name that is the same in both. Without any Chinese the words
    are its text."""
    chinese, words = chinese or words, " ".join(words.split())
    same = _bare(chinese) == _bare(words)
    return replace(cue, text=chinese, under="" if same else words)


def _bare(text: str) -> str:
    return re.sub(r"\W", "", text).casefold()


def merged(first: list[Cue], second: list[Cue]) -> list[Cue]:
    """Both in one order, none of `second` over one of `first`."""
    first = sorted(first, key=lambda cue: cue.start)
    starts = [cue.start for cue in first]
    between = []
    for cue in second:
        after = bisect_right(starts, cue.start)
        start = max(cue.start, first[after - 1].end if after else 0)
        end = min(cue.end, starts[after] if after < len(starts) else math.inf)
        if start < end:
            between.append(replace(cue, start=start, end=end))
    return sorted([*first, *between], key=lambda cue: cue.start)
