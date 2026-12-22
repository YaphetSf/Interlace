"""What plays on the TV counts for whoever pressed Play."""

import asyncio

import pytest

import config
import library
import tv_progress
from tv_progress import TVProgress

from .conftest import write_registry


class FakeKodi:
    """Answers one look after another, then says nothing plays."""

    def __init__(self, looks):
        self.looks = iter(looks)
        self.seeks = []

    async def now_playing(self):
        look = next(self.looks, {"active": False})
        if isinstance(look, Exception):
            raise look
        return look

    async def seek(self, percentage):
        self.seeks.append(percentage)


@pytest.fixture
def show(monkeypatch, tmp_path, device_registry):
    root = tmp_path / "films"
    folder = root / "Show.S01"
    folder.mkdir(parents=True)
    for name in ("Show.S01E01.mkv", "Show.S01E02.mkv"):
        (folder / name).write_bytes(b"episode")
    (root / "Film.mkv").write_bytes(b"film")
    monkeypatch.setattr(config, "DOWNLOAD_DIR", root)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(tv_progress, "STARTING", 0)
    monkeypatch.setattr(tv_progress, "PLAYING", 0)
    write_registry(device_registry.path, [("key", "ding", True)], {"ding": "Ding"})
    return folder.resolve()


def look(path, time, total=100):
    return {"active": True, "file": str(path), "time": time, "totaltime": total}


async def follow(kodi, video):
    tv = TVProgress(kodi)
    tv.follow("ding", video)
    await asyncio.wait_for(tv._task, 5)


async def test_progress_follows_the_tv_into_the_next_episode(show):
    first, second = show / "Show.S01E01.mkv", show / "Show.S01E02.mkv"
    kodi = FakeKodi([look(first, 0), look(first, 50), look(first, 95), look(second, 0), look(second, 20)])
    await follow(kodi, first)
    assert library.get_progress("ding", first)["finished"]
    assert library.get_progress("ding", second)["position"] == 20
    assert kodi.seeks == []


async def test_the_tv_goes_on_from_where_the_person_was(show):
    video = show / "Show.S01E01.mkv"
    library.save_progress("ding", video, 40, 100)
    kodi = FakeKodi([{"active": False}, look(video, 0, 0), look(video, 0, 80), look(video, 41, 80)])
    await follow(kodi, video)
    assert kodi.seeks == [50]
    assert library.get_progress("ding", video)["position"] == 41


async def test_a_finished_video_starts_over(show):
    video = show / "Show.S01E01.mkv"
    library.save_progress("ding", video, 100, 100)
    kodi = FakeKodi([look(video, 0)])
    await follow(kodi, video)
    assert kodi.seeks == [] and library.get_progress("ding", video)["finished"]


async def test_another_title_on_the_tv_is_not_followed(show):
    video, film = show / "Show.S01E01.mkv", show.parent / "Film.mkv"
    await follow(FakeKodi([look(video, 0), look(film, 50), look(film, 60)]), video)
    assert library.get_progress("ding", film) is None and library.get_progress("ding", video) is None


async def test_a_look_that_fails_is_not_the_end(show):
    video = show / "Show.S01E01.mkv"
    await follow(FakeKodi([look(video, 0), RuntimeError("kodi"), look(video, 30)]), video)
    assert library.get_progress("ding", video)["position"] == 30
