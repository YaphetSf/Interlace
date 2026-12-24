"""What is said in a film, read with the machine's ffmpeg out of a small one."""

import asyncio
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

import dialogue
from cues import Cue, srt
from dialogue import Dialogue

from .conftest import sound, track

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="there is no ffmpeg")

# Three minutes, with a line every four seconds.
LENGTH = 180
TIMES = [(4.0 * number, 4.0 * number + 2) for number in range(1, 44)]
ENGLISH = [Cue(*times, f"You know what they said in room {number}.") for number, times in enumerate(TIMES)]
FULL = [Cue(*times, f"(LAUGHS)\nANNA: You know, they said it's room {number}.") for number, times in enumerate(TIMES)]
FRENCH = [Cue(*times, f"Vous savez ce qu'on a dit dans la chambre {number}.") for number, times in enumerate(TIMES)]
CHINESE = [Cue(*times, f"他们说的话在第{number}个房间") for number, times in enumerate(TIMES)]
SIGNS = [Cue(10, 12, "Harbour office"), Cue(90, 92, "Room 9")]


# ---------- a track of pictures, as a Blu-ray has it ----------
def part(second: float, kind: int, data: bytes = b"") -> bytes:
    return b"PG" + int(second * 90000).to_bytes(4) + bytes(4) + bytes([kind]) + len(data).to_bytes(2) + data


def screen(objects: bytes) -> bytes:
    return (1920).to_bytes(2) + (1080).to_bytes(2) + b"\x10\0\0" + (b"\x80\0\0\1" if objects else bytes(4)) + objects


def shown(second: float) -> bytes:
    """A picture comes: 32 by 32 dots in two colours."""
    picture, size = b"\1\2" * 512, b"\0\x20\0\x20"
    return (
        part(second, 0x16, screen(bytes(8)))
        + part(second, 0x17, b"\1\0" + bytes(4) + size)
        + part(second, 0x14, b"\0\0\1\xeb\x80\x80\xff\2\x10\x80\x80\xff")
        + part(second, 0x15, b"\0\0\0\xc0" + (len(picture) + 4).to_bytes(3) + size + picture)
        + part(second, 0x80)
    )


def gone(second: float) -> bytes:
    """It is taken away."""
    return part(second, 0x16, screen(b"")) + part(second, 0x17, b"\1\0" + bytes(8)) + part(second, 0x80)


# The last one takes the place of the one before.
PICTURES = (
    gone(0) + b"".join(shown(start) + gone(end) for start, end in TIMES[:-1]) + shown(172) + shown(174) + gone(175)
)

# The subtitles of the film below by their stream; 0 is its picture and 1 its sound. The last has its pictures as a DVD
# does, which says how long each one lasts.
TRACKS = {2: ENGLISH, 3: FULL, 4: FRENCH, 5: CHINESE, 6: SIGNS, 7: PICTURES, 8: PICTURES}


@pytest.fixture(scope="module")
def film(tmp_path_factory):
    """It speaks for one second in every four."""
    folder = tmp_path_factory.mktemp("films")
    speech = f"aevalsrc='sin(1000*2*PI*t)*lt(mod(t,4),1)':s=8000:d={LENGTH}"
    inputs = ["-f", "lavfi", "-i", f"color=s=16x16:r=1:d={LENGTH}", "-f", "lavfi", "-i", speech]
    for index, what in TRACKS.items():
        file = folder / f"{index}{'.sup' if what is PICTURES else '.srt'}"
        file.write_bytes(what if what is PICTURES else srt(what).encode())
        inputs += [*(["-fix_sub_duration"] if index == 8 else []), "-i", file]
    maps = [word for index in range(9) for word in ("-map", str(index))]
    codecs = ["-c:v", "rawvideo", "-c:a", "pcm_s16le", "-c:s", "srt", "-c:s:5", "copy", "-c:s:6", "dvdsub"]
    subprocess.run(["ffmpeg", "-v", "error", *inputs, *maps, *codecs, folder / "Film.mkv"], check=True)
    return folder / "Film.mkv"


async def look(
    film, *tracks, sounds=(sound("eng"),), beside=(), original=None, hear=lambda _: None, own=None
) -> Dialogue:
    """What is made of the film if this is what it says of its tracks."""
    media = {"duration": float(LENGTH), "audio": list(sounds), "subtitles": list(tracks)}
    files = [{"path": str(path), "name": path.name, "label": label} for label, path in beside]
    return await dialogue.of(film, media, files, original, hear, own)


def pictures(language="eng", index=7, codec="hdmv_pgs_subtitle"):
    return track(index, language, codec=codec)


@needs_ffmpeg
async def test_the_films_own_text_is_what_is_said_in_it(film):
    far = []
    said = await look(film, track(3, "eng"), hear=far.append)
    lines = [Cue(*times, f"You know, they said it's room {number}.") for number, times in enumerate(TIMES)]
    assert said == Dialogue(lines, lines, "eng")
    assert far == sorted(far) and 0.9 < far[-1] <= 1


@needs_ffmpeg
async def test_the_films_own_chinese_stands_beside_what_is_said_in_it(film, tmp_path):
    said = Dialogue(ENGLISH, ENGLISH, "eng", own=CHINESE)
    assert await look(film, track(5, "chi"), track(2, "eng"), own=5) == said
    # One without a label that turns out to be in Chinese is told of.
    assert await look(film, track(5), track(2, "eng")) == replace(said, chinese=5)
    # So can one beside the film be, which is known already.
    (tmp_path / "Film.srt").write_text(srt(CHINESE))
    beside = [("", tmp_path / "Film.srt")]
    assert await look(film, track(2, "eng"), beside=beside) == said
    assert await look(film, track(2, "eng"), track(5), beside=beside, own=tmp_path / "Film.srt") == said
    # The film can have several in Chinese, and one that nobody chose is as good as none.
    assert await look(film, track(5, "chi"), track(2, "eng")) == replace(said, own=None)


@needs_ffmpeg
async def test_the_chinese_has_the_times_when_nothing_else_does(film):
    assert await look(film, track(5, "chi"), own=5) == Dialogue(CHINESE, None, "eng", own=CHINESE)
    assert await look(film, track(5), track(6, "eng")) == Dialogue(CHINESE, None, "eng", chinese=5, own=CHINESE)
    said = await look(film, track(5, "chi"), pictures(), own=5)
    assert {cue.text for cue in said.times} == {""} and (said.words, said.own) == (None, CHINESE)


@needs_ffmpeg
async def test_a_track_without_a_label_can_be_the_films_own(film):
    far = []
    assert await look(film, track(4), track(2), hear=far.append) == Dialogue(ENGLISH, ENGLISH, "eng")
    # Read one after the other, and heard of as one.
    assert far == sorted(far)
    assert await look(film, track(4), track(2), sounds=[sound("fra")]) == Dialogue(FRENCH, FRENCH, "fre")
    # English is not what is said in a French film, nor something else in an English one.
    assert await look(film, track(2), sounds=[sound("fre")]) == Dialogue(ENGLISH, None, "fre")
    assert await look(film, track(4)) == Dialogue(FRENCH, None, "eng")


@needs_ffmpeg
async def test_a_film_that_does_not_say_what_it_is_in_is_in_what_it_was_made_in(film):
    unnamed = [sound(None)]
    assert await look(film, track(2), sounds=unnamed) == Dialogue(ENGLISH, ENGLISH, None)
    assert await look(film, track(2), sounds=unnamed, original="en") == Dialogue(ENGLISH, ENGLISH, "eng")
    # Then English is only somebody's translation of a French one.
    assert await look(film, track(2), sounds=unnamed, original="fr") == Dialogue(ENGLISH, None, "fre")
    assert await look(film, track(4), sounds=unnamed, original="fr") == Dialogue(FRENCH, FRENCH, "fre")
    # It may be dubbed when it does say it.
    assert await look(film, track(2), original="fr") == Dialogue(ENGLISH, ENGLISH, "eng")


@needs_ffmpeg
@pytest.mark.parametrize("tag", [None, "und"])
async def test_a_film_that_does_not_say_what_it_is_in_takes_what_there_is(film, tag):
    assert await look(film, track(2), sounds=[sound(tag)]) == Dialogue(ENGLISH, ENGLISH, None)
    assert await look(film, track(4, "fre"), track(2, "eng"), sounds=[sound(tag)]) == Dialogue(ENGLISH, ENGLISH, None)
    assert await look(film, track(4, "fre"), sounds=[sound(tag)]) == Dialogue(FRENCH, FRENCH, None)


@needs_ffmpeg
async def test_the_best_of_several_tracks_is_taken(film):
    full, plain = track(3, "eng", "English (SDH)"), track(2, "eng")
    assert (await look(film, pictures(), track(4, "fre"), full, plain)).words == ENGLISH
    assert "it's room" in (await look(film, pictures(), track(4, "fre"), full)).words[0].text
    # Text is better than pictures, in whichever language it is.
    assert await look(film, pictures(), track(4, "fre")) == Dialogue(FRENCH, None, "eng")
    # These leave out most of what is said, or are of something else.
    partial = [track(2, "eng", forced=True), track(2, "eng", "Signs & Songs"), track(2, "eng", "Commentary by Mags")]
    assert await look(film, *partial, track(4, "fre")) == Dialogue(FRENCH, None, "eng")
    # The film is in the language of the sound that plays by itself.
    sounds = [sound("eng", default=False), sound("fre")]
    assert await look(film, plain, track(4, "fre"), sounds=sounds) == Dialogue(FRENCH, FRENCH, "fre")


@needs_ffmpeg
async def test_a_file_beside_the_film_will_do(film, tmp_path):
    for name, cues in {"English": ENGLISH, "Other": FRENCH, "Mandarin": CHINESE}.items():
        (tmp_path / f"{name}.srt").write_text(srt(cues))
    english, other, chinese = (tmp_path / f"{name}.srt" for name in ("English", "Other", "Mandarin"))
    said = Dialogue(ENGLISH, ENGLISH, "eng")
    assert await look(film, track(4, "fre"), beside=[("English", english)]) == said
    # One that is named like the film has no label.
    assert await look(film, beside=[("", other), ("", english)]) == said
    # One in Chinese has the times.
    assert await look(film, beside=[("Chinese", chinese)]) == Dialogue(CHINESE, None, "eng")
    # What cannot be read is as good as none.
    assert await look(film, track(4, "fre"), beside=[("English", tmp_path / "gone.srt")]) == Dialogue(
        FRENCH, None, "eng"
    )


@needs_ffmpeg
@pytest.mark.parametrize("track", [pictures(), pictures(index=8, codec="dvd_subtitle")])
async def test_pictures_tell_when_something_is_said(film, track):
    far = []
    said = await look(film, track, hear=far.append)
    assert (said.words, said.language, said.sound) == (None, "eng", None)
    times = [(round(cue.start, 2), round(cue.end, 2), cue.text) for cue in said.times]
    assert times == [(start, end, "") for start, end in [*TIMES[:-1], (172, 174), (174, 175)]]
    assert far == sorted(far) and far[-1] > 0.9


@needs_ffmpeg
async def test_the_film_is_read_once_for_all_its_tracks(film, monkeypatch):
    runs, ffmpeg = [], dialogue._ffmpeg

    async def note(look_at, *arguments):
        runs.append(arguments)
        await ffmpeg(look_at, *arguments)

    monkeypatch.setattr(dialogue, "_ffmpeg", note)
    said = await look(film, pictures(), track(4), track(5), track(3, "eng", "SDH"), track(2, "eng"))
    assert said == Dialogue(ENGLISH, ENGLISH, "eng", chinese=5, own=CHINESE)
    assert len(runs) == 1


@needs_ffmpeg
async def test_a_film_without_a_subtitle_is_listened_to(film):
    far = []
    # The signs in it are not what is said.
    said = await look(film, track(6, "eng"), hear=far.append)
    assert (said.times, said.words, said.language) == (None, None, "eng")
    assert abs(len(said.sound) - LENGTH * 20) < 5
    loud = [number / 20 % 4 for number, level in enumerate(said.sound) if level > -20]
    assert all(second < 1.1 for second in loud) and len(loud) > 0.95 * LENGTH / 4 * 20
    assert min(said.sound) == -90
    assert far == sorted(far) and 0.9 < far[-1] <= 1


async def test_the_sound_that_plays_by_itself_is_the_one(monkeypatch):
    asked = []

    async def ffmpeg(look_at, *arguments):
        asked.append(list(arguments))
        look_at(b"lavfi.astats.Overall.RMS_level=-31.5\n")

    monkeypatch.setattr(dialogue, "_ffmpeg", ffmpeg)
    media = {"duration": 7200.0, "audio": [sound("ger", default=False), sound("eng")], "subtitles": []}
    said = await dialogue.of(Path("Film.mkv"), media, [], None, lambda _: None)
    assert said == Dialogue(None, None, "eng", sound=[-31.5])
    assert asked[0][asked[0].index("-map") + 1] == "0:a:1"
    silent = await dialogue.of(Path("Film.mkv"), media | {"audio": []}, [], None, lambda _: None)
    assert silent == Dialogue(None, None, None) and len(asked) == 1


@needs_ffmpeg
async def test_what_cannot_be_read_says_nothing(tmp_path, caplog):
    broken = tmp_path / "Film.mkv"
    broken.write_bytes(b"film")
    assert await look(broken, track(2, "eng"), track(5, "chi"), pictures(), own=5) == Dialogue(None, None, "eng")
    assert "ffmpeg could not read" in caplog.text


async def test_nothing_goes_on_reading_when_nobody_waits_for_it(monkeypatch):
    started, begin = [], asyncio.create_subprocess_exec

    async def note(*command, **options):
        started.append(await begin(*command, **options))
        return started[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", note)
    monkeypatch.setattr(dialogue, "_GENTLY", ("sh", "-c", "exec sleep 60"))
    reading = asyncio.create_task(look(Path("Film.mkv"), track(2, "eng")))
    while not started:
        await asyncio.sleep(0.01)
    reading.cancel()
    await asyncio.gather(reading, return_exceptions=True)
    assert reading.cancelled() and started[0].returncode is not None
