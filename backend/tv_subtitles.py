"""The subtitles the TV offers for a file: those Kodi lists, and the files of the catalog it has not found.

What a person chose is kept as the phone's player keeps it: off, a subtitle file by its name and label, or a stream of
the film by its index and language.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

# What Kodi, in English, puts behind the name of a subtitle that is a file of its own.
_EXTERNAL = "(External)"


@dataclass(frozen=True)
class Subtitle:
    # As the phones are told, numbered as Kodi does and on from there.
    shown: dict
    # As it is kept for a person; None when the catalog does not know it.
    choice: dict | None = None
    # The file it is; None for a stream of the film, and when the catalog does not know it.
    path: str | None = None
    # Whether Kodi has it. If not it has to load the file before it can show it.
    listed: bool = True


def offered(listed: list[dict], file: dict | None, gone: Mapping[str, int | None] = {}) -> list[Subtitle]:
    """`listed` as Kodi has them, `file` as the catalog has it. `gone` are the subtitle files deleted since Kodi opened
    the film, by path and with the numbers under which it still lists them."""
    left = [sidecar for sidecar in file["subtitles"] if sidecar["path"] not in gone] if file else []
    streams = iter(file["media"]["subtitles"] if file and file["media"] else [])
    there = [entry for entry in listed if entry["index"] not in gone.values()]
    files = _pair([entry for entry in there if entry["name"].endswith(_EXTERNAL)], left, file)
    subtitles = []
    for entry in there:
        name, choice, path = entry["name"].removesuffix(_EXTERNAL).strip(), None, None
        if not entry["name"].endswith(_EXTERNAL):
            stream = next(streams, {})
            if stream.get("index") is not None:
                choice = {"kind": "stream", "index": stream["index"], "language": stream["language"]}
        elif sidecar := files.get(entry["index"]):
            choice, path = kept(sidecar), sidecar["path"]
            # Without a language Kodi has only the bare name of the file.
            name = _maker(sidecar, file) or (name if entry["language"] else sidecar["label"])
        subtitles.append(Subtitle(entry | {"name": name}, choice, path))
    for number, sidecar in enumerate(left, len(listed)):
        maker = _maker(sidecar, file)
        shown = {"index": number, "language": "chi" if maker else "", "name": maker or sidecar["label"]}
        subtitles.append(Subtitle(shown, kept(sidecar), sidecar["path"], listed=False))
    return subtitles


def counterpart(choice: dict, subtitles: list[Subtitle]) -> Subtitle | None:
    """The one that a choice made in this file or another of its title means here, by the phone's player's rule."""

    def first(**wanted) -> Subtitle | None:
        return next((item for item in subtitles if item.choice and item.choice.items() >= wanted.items()), None)

    if choice["kind"] == "sidecar":
        return first(kind="sidecar", name=choice.get("name")) or first(kind="sidecar", label=choice["label"])
    language = {"language": choice["language"]} if choice.get("language") else {}
    same = first(kind="stream", index=choice["index"], **language)
    return same or (first(kind="stream", **language) if language else None)


def kept(sidecar: dict) -> dict:
    """A subtitle file of the catalog as a person's choice."""
    return {"kind": "sidecar", "label": sidecar["label"], "name": sidecar["name"]}


def _maker(sidecar: dict, file: dict) -> str | None:
    """Who made a subtitle that is from here, or what sets it apart from the film's own that it was made of."""
    chinese = file["chinese"]
    if not chinese or chinese["path"] != sidecar["path"]:
        return None
    return chinese["by"] or ("Fansub" if chinese["source"] == "fansub" else "Bilingual")


def _pair(entries: list[dict], left: list[dict], file: dict | None) -> dict[int, dict]:
    """Which file each of Kodi's entries is, by its index; takes them out of `left`."""
    stem = Path(file["name"]).stem if file else ""
    pairs: dict[int, dict] = {}
    # First where the word for the language looks like it, then what is left over: Kodi calls zh "chi".
    for alike in (True, False):
        for entry in entries:
            if entry["index"] in pairs:
                continue
            for sidecar in left:
                if _is(entry, _words(sidecar["name"], stem), alike):
                    pairs[entry["index"]] = sidecar
                    left.remove(sidecar)
                    break
    return pairs


def _words(name: str, stem: str) -> list[str]:
    """The words Kodi reads in the name of a subtitle file, behind that of the video."""
    name = Path(name).stem.lower()
    name = re.sub(r"^[^a-z0-9]+", "", name.removeprefix(stem.lower()))
    return [word for word in re.split(r"[ .-]+", name) if word and word not in ("none", "default", "forced")]


def _is(entry: dict, words: list[str], alike: bool) -> bool:
    """Kodi makes the last word that names a language the entry's language, and the others its name."""
    name = entry["name"].removesuffix(_EXTERNAL).lower().split()
    if not entry["language"]:
        return words == name
    return any(
        words[:index] + words[index + 1 :] == name and (word[:2] == entry["language"][:2] or not alike)
        for index, word in enumerate(words)
    )
