"""Pictures out of the videos: single ones with the machine's ffmpeg, and when strips are made."""

import asyncio
import shutil
import subprocess
from pathlib import Path

import pytest

import config
import events
import frames
from store import database

from .fake_kodi import until

SDR = {"duration": 8.0, "video": {"hdr": None}}
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="there is no ffmpeg")


def ffmpeg(*arguments, given=None):
    return subprocess.run(["ffmpeg", "-v", "error", *arguments], input=given, capture_output=True, check=True).stdout


def size(picture: bytes) -> tuple[int, int]:
    """Of a JPEG, as its frame header says."""
    at = 2
    while picture[at + 1] not in (0xC0, 0xC1, 0xC2):
        at += 2 + int.from_bytes(picture[at + 2 : at + 4])
    return int.from_bytes(picture[at + 7 : at + 9]), int.from_bytes(picture[at + 5 : at + 7])


def colours(picture: bytes, columns: int, rows: int) -> str:
    """Which of red, green and blue is in the middle of each part of a picture."""
    raw = ffmpeg("-i", "pipe:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1", given=picture)
    width, height = size(picture)
    middles = [
        ((2 * row + 1) * height // (2 * rows) * width + (2 * column + 1) * width // (2 * columns)) * 3
        for row in range(rows)
        for column in range(columns)
    ]
    return "".join("rgb"[max(range(3), key=lambda part, at=at: raw[at + part])] for at in middles)


@pytest.fixture(autouse=True)
def data(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    return tmp_path / "data"


@pytest.fixture(scope="module")
def film(tmp_path_factory):
    """Eight seconds with a keyframe every second: red, green, blue, green, two each."""
    path = tmp_path_factory.mktemp("films") / "Film.mkv"
    parts = [f"color={colour}:s=640x360:r=12:d=2[{index}]" for index, colour in enumerate(("red", "lime", "blue", "lime"))]
    graph = ";".join([*parts, "[0][1][2][3]concat=n=4"])
    ffmpeg("-f", "lavfi", "-i", graph, "-c:v", "libx264", "-preset", "ultrafast", "-g", "12", "-pix_fmt", "yuv420p", str(path))
    return path


@needs_ffmpeg
async def test_a_moment_of_a_film(film, monkeypatch):
    path = await frames.frame(film, 4.5)
    assert size(path.read_bytes()) == (1280, 720) and colours(path.read_bytes(), 1, 1) == "b"
    assert colours((await frames.frame(film, 3.9)).read_bytes(), 1, 1) == "g"
    # There is none behind the end.
    assert await frames.frame(film, 20) is None
    # Asked for again it is there already, whatever is being made, and of the older ones only so many stay.
    monkeypatch.setattr(frames, "KEPT", 2)
    monkeypatch.setattr(frames, "_ffmpeg", None)
    async with frames._one, asyncio.timeout(1):
        assert await frames.frame(film, 4.5) == path

    async def picture(*arguments):
        return b"jpeg"

    monkeypatch.setattr(frames, "_ffmpeg", picture)
    for second in (5, 6, 7):
        await asyncio.sleep(0.01)
        newest = await frames.frame(film, second)
    assert len(list(path.parent.iterdir())) == 2 and newest.exists() and not path.exists()


async def test_whether_a_film_is_hdr(tmp_path, monkeypatch):
    film, filters = tmp_path / "Film.mkv", []
    film.write_bytes(b"film")

    async def picture(*arguments):
        filters.append(arguments[arguments.index("-vf") + 1])
        return b"jpeg"

    monkeypatch.setattr(frames, "_ffmpeg", picture)
    # The catalog has not looked into it yet.
    monkeypatch.setattr(frames, "probe", lambda path, timeout: {"video": {"hdr": "hlg"}})
    await frames.frame(film, 1)
    with database() as db:
        db.execute("INSERT INTO media VALUES (?, 4, 0, ?)", (str(film), '{"video": {"hdr": "hdr10"}}'))
    await frames.frame(film, 2)
    with database() as db:
        db.execute("UPDATE media SET metadata = NULL")
    await frames.frame(film, 3)
    assert ["arib-std-b67" in filters[0], "smpte2084" in filters[1], "tonemap" in filters[2]] == [True, True, False]


@needs_ffmpeg
async def test_a_strip_goes_through_the_film(film, monkeypatch):
    monkeypatch.setattr(frames, "COLUMNS", 2)
    monkeypatch.setattr(frames, "ROWS", 2)
    strip = await frames._make(film, SDR, lambda: False)
    assert size(strip) == (640, 360) and colours(strip, 2, 2) == "rgbg"
    assert await frames._make(film, SDR, lambda: True) is None


@needs_ffmpeg
async def test_what_is_no_video_has_no_strip(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(frames, "COLUMNS", 1)
    monkeypatch.setattr(frames, "ROWS", 2)
    broken = tmp_path / "Film.mkv"
    broken.write_bytes(b"film")
    assert await frames._make(broken, SDR, lambda: False) == b""
    assert "ffmpeg made no picture" in caplog.text
    assert await frames.frame(broken, 1) is None


def test_a_strip_is_ten_by_six():
    assert (frames.COLUMNS, frames.ROWS) == (10, 6)
    assert (frames.COLUMNS * frames.WIDTH, frames.ROWS * frames.HEIGHT) == (3200, 1080)


@pytest.mark.parametrize(
    ("hdr", "light"),
    [(None, None), ("hdr10", "smpte2084"), ("hdr10plus", "smpte2084"), ("dolbyVision", "smpte2084"), ("hlg", "arib-std-b67")],
)
def test_hdr_is_brought_down(hdr, light):
    arguments = frames._first_picture(Path("Film.mkv"), "scale=1280:-2", hdr)
    filters = arguments[arguments.index("-vf") + 1]
    if light is None:
        assert filters == "scale=1280:-2,format=yuv420p"
    else:
        # Made small first: the rest is work for every pixel.
        assert filters.startswith(f"scale=1280:-2,zscale=tin={light}:") and "tonemap" in filters


@pytest.fixture
def home(monkeypatch, tmp_path):
    """Films, with a strip maker that notes what it made and can be held up."""
    monkeypatch.setattr(frames, "AGAIN", 0.01)
    films = {}
    for name in ("One.mkv", "Two.mkv", "Unprobed.mkv", "Arriving.mkv", "Broken.mkv"):
        (tmp_path / name).write_bytes(name.encode())
        films[name] = {"path": str(tmp_path / name), "media": SDR}
    films["Unprobed.mkv"]["media"] = None
    # aria2 has only named it.
    films["Arriving.mkv"]["download"] = 0.0
    (tmp_path / "Arriving.mkv").unlink()
    made: list[str] = []
    home = {"films": films, "made": made, "watching": False, "scan": lambda: [{"files": list(films.values())}]}

    async def make(video, media, busy):
        await asyncio.sleep(0.005)
        if busy():
            return None
        made.append(video.name)
        return b"" if video.name == "Broken.mkv" else b"strip"

    monkeypatch.setattr(frames, "_make", make)
    return home


@pytest.fixture
async def running(home):
    task = asyncio.create_task(frames.keep_up(home["scan"], lambda: home["watching"]))
    yield home
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_every_film_gets_a_strip_once(running, tmp_path):
    before = events.revision
    await until(lambda: len(running["made"]) == 3)
    await asyncio.sleep(0.05)
    # What is on its way or not looked into yet has to wait, and what has no pictures is left alone.
    assert running["made"] == ["One.mkv", "Two.mkv", "Broken.mkv"]
    assert frames.strip(tmp_path / "One.mkv").read_bytes() == b"strip" and events.revision == before + 2
    assert not frames.strip(tmp_path / "Broken.mkv").exists()
    (tmp_path / "Arriving.mkv").write_bytes(b"whole")
    del running["films"]["Arriving.mkv"]["download"]
    events.changed("catalog")
    await until(lambda: running["made"][3:] == ["Arriving.mkv"])


async def test_a_film_that_is_gone_takes_its_strip_along(running, tmp_path):
    strip = frames.strip(tmp_path / "One.mkv")
    await until(strip.exists)
    del running["films"]["One.mkv"]
    events.changed("catalog")
    await until(lambda: not strip.exists())
    assert frames.strip(tmp_path / "Two.mkv").exists()


async def test_nothing_is_made_while_somebody_watches(home):
    home["watching"] = True
    task = asyncio.create_task(frames.keep_up(home["scan"], lambda: home["watching"]))
    await asyncio.sleep(0.05)
    assert home["made"] == []
    home["watching"] = False
    await until(lambda: home["made"])
    home["watching"] = True
    count = len(home["made"])
    await asyncio.sleep(0.05)
    assert len(home["made"]) == count
    home["watching"] = False
    await until(lambda: len(home["made"]) == 3)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_a_scan_that_fails_is_not_the_end(home, caplog):
    scans = iter([OSError("no disk"), None])

    def scan():
        if (error := next(scans, None)) is not None:
            raise error
        return home["scan"]()

    task = asyncio.create_task(frames.keep_up(scan, lambda: False))
    await until(lambda: len(home["made"]) == 3)
    assert "Making the strips failed" in caplog.text
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
