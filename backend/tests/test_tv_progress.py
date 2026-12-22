"""What plays on the TV counts for whoever is watching it."""

import asyncio

import pytest

import bookmarks
import config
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
    write_registry(device_registry.path, [("his", "ding", True), ("hers", "sienna", False)], {"ding": "Ding", "sienna": "Tianyi"})
    return folder.resolve()


def look(path, time, total=100):
    return {"active": True, "file": str(path), "time": time, "totaltime": total}


async def follow(kodi, video, people=("ding",), position=None):
    tv = TVProgress(kodi)
    tv.follow(people, video, position)
    await asyncio.wait_for(tv._task, 5)


def place(person, video):
    mark = bookmarks.progress(video).get(person)
    return mark and mark["position"]


async def test_progress_follows_the_tv_into_the_next_episode(show):
    first, second = show / "Show.S01E01.mkv", show / "Show.S01E02.mkv"
    kodi = FakeKodi([look(first, 0), look(first, 50), look(first, 95), look(second, 0), look(second, 20)])
    await follow(kodi, first)
    assert bookmarks.progress(first)["ding"]["finished"]
    assert place("ding", second) == 20
    assert kodi.seeks == []


async def test_the_tv_goes_on_from_where_the_person_was(show):
    video = show / "Show.S01E01.mkv"
    bookmarks.save_progress(["ding"], video, 40, 100)
    kodi = FakeKodi([{"active": False}, look(video, 0, 0), look(video, 0, 80), look(video, 41, 80)])
    await follow(kodi, video)
    assert kodi.seeks == [50]
    assert place("ding", video) == 41


async def test_a_finished_video_starts_over(show):
    video = show / "Show.S01E01.mkv"
    bookmarks.save_progress(["ding"], video, 100, 100)
    kodi = FakeKodi([look(video, 0)])
    await follow(kodi, video)
    assert kodi.seeks == [] and bookmarks.progress(video)["ding"]["finished"]


async def test_another_title_on_the_tv_is_not_followed(show):
    video, film = show / "Show.S01E01.mkv", show.parent / "Film.mkv"
    await follow(FakeKodi([look(video, 0), look(film, 50), look(film, 60)]), video)
    assert place("ding", film) is None and place("ding", video) is None


async def test_a_look_that_fails_is_not_the_end(show):
    video = show / "Show.S01E01.mkv"
    await follow(FakeKodi([look(video, 0), RuntimeError("kodi"), look(video, 30)]), video)
    assert place("ding", video) == 30


async def test_two_start_where_the_one_behind_is(show):
    first, second = show / "Show.S01E01.mkv", show / "Show.S01E02.mkv"
    bookmarks.save_progress(["ding"], first, 60, 100)
    bookmarks.save_progress(["sienna"], first, 20, 100)
    bookmarks.save_progress(["ding"], second, 30, 100)
    kodi = FakeKodi([look(first, 0), look(first, 40), look(first, 95), look(second, 0), look(second, 10)])
    await follow(kodi, first, ["ding", "sienna"])
    assert kodi.seeks == [20]
    # She had not begun the second episode, so it starts over, and his place in it waits.
    assert (place("ding", first), place("sienna", first)) == (95, 95)
    assert (place("ding", second), place("sienna", second)) == (30, 10)
    assert bookmarks.company("sienna", "Show.S01", "tv") == ["ding", "sienna"]
    assert bookmarks.company("sienna", "Show.S01", "device") == ["sienna"]


async def test_a_place_to_start_from_is_for_the_first_file(show):
    first, second = show / "Show.S01E01.mkv", show / "Show.S01E02.mkv"
    bookmarks.save_progress(["ding"], first, 60, 100)
    bookmarks.save_progress(["ding"], second, 30, 100)
    kodi = FakeKodi([look(first, 0), look(first, 5), look(second, 0)])
    await follow(kodi, first, position=0)
    assert kodi.seeks == [30] and place("ding", first) == 5


async def test_who_is_watching_changes_while_it_plays(show):
    video = show / "Show.S01E01.mkv"
    tv = TVProgress(None)

    class Kodi(FakeKodi):
        async def now_playing(self):
            playing = await super().now_playing()
            if playing.get("time") == 30:
                assert tv.watching(str(video)) == ["ding", "sienna"] and tv.watching("/elsewhere") == []
                assert tv.change(["ding"])
            return playing

    tv._kodi = Kodi([look(video, 0), look(video, 20), look(video, 30), look(video, 40)])
    tv.follow(["ding", "sienna"], video)
    await asyncio.wait_for(tv._task, 5)
    assert (place("ding", video), place("sienna", video)) == (40, 20)
    assert tv.watching(str(video)) == [] and not tv.change(["ding"])
