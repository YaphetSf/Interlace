"""Two people, each with a bookmark and a subtitle of their own in everything, watching apart and together."""

import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import bookmarks
import chinese
import config
import subtitles
from app import app

from .conftest import INTERLACE, PHONE, probed, sound, subtitled, track, write_registry

FILM, SHOW = "Film.2020.mkv", "Show.S01"
BOTH = ["ding", "sienna"]


def phone(key):
    return TestClient(app, base_url=INTERLACE, client=PHONE, headers={"Authorization": f"Bearer {key}"})


@pytest.fixture
def home(monkeypatch, tmp_path, device_registry):
    root = tmp_path / "films"
    (root / SHOW).mkdir(parents=True)
    for name in ("Show.S01E01.mkv", "Show.S01E02.mkv"):
        (root / SHOW / name).write_bytes(b"episode")
    (root / FILM).write_bytes(b"film")
    monkeypatch.setattr(config, "DOWNLOAD_DIR", root)
    monkeypatch.setattr(config, "TMDB_TOKEN", "")
    monkeypatch.setattr("media.probe", lambda *args, **kwargs: None)
    write_registry(
        device_registry.path,
        [("his", "ding", True), ("hers", "sienna", False), ("machine", "m4p-llmusage", True)],
        {"ding": "Ding", "sienna": "Tianyi"},
    )
    return SimpleNamespace(ding=phone("his"), tianyi=phone("hers"), machine=phone("machine"), root=root.resolve())


def watch(who, path, position, people=(), sitting="one"):
    body = {"path": str(path), "position": position, "duration": 100, "people": list(people), "sitting": sitting}
    response = who.post("/api/progress", json=body)
    assert response.status_code == 200


def places(home, path):
    marks = home.machine.get("/api/progress", params={"path": str(path)}).json()
    return tuple(marks[person]["position"] if person in marks else None for person in BOTH)


def titles(who):
    return {title["id"]: title for title in who.get("/api/catalog").json()["titles"]}


def states(home, title_id):
    return [stand["state"] for stand in titles(home.ding)[title_id]["people"]]


def test_both_see_the_same_titles_and_whose_each_is(home):
    episode = home.root / SHOW / "Show.S01E01.mkv"
    home.ding.post("/api/bookmark", json={"id": FILM})
    watch(home.ding, episode, 30)
    watch(home.tianyi, episode, 5)
    his, hers = titles(home.ding), titles(home.tianyi)
    assert [title["people"] for title in his.values()] == [title["people"] for title in hers.values()]
    assert states(home, FILM) == ["want", None] and states(home, SHOW) == ["watching", "watching"]
    assert places(home, episode) == (30, 5)
    home.tianyi.request("DELETE", "/api/catalog/watched", json={"id": SHOW})
    assert places(home, episode) == (30, None) and states(home, SHOW) == ["watching", "want"]
    # A key that is nobody's reads everything and has no company.
    machines = titles(home.machine)[SHOW]
    assert machines["company"] == {"tv": [], "device": []} and machines["screen"] is None


def test_deleting_keeps_it_for_whoever_finished_it(home):
    watch(home.ding, home.root / FILM, 100)
    watch(home.tianyi, home.root / FILM, 20)
    assert home.tianyi.request("DELETE", "/api/catalog/title", json={"id": FILM}).status_code == 200
    assert states(home, FILM) == ["watched", None] and titles(home.tianyi)[FILM]["files"] == []
    home.ding.request("DELETE", "/api/bookmark", json={"id": FILM})
    assert FILM not in titles(home.tianyi)


def test_together_moves_both_and_puts_nobody_back(home):
    film = home.root / FILM
    watch(home.ding, film, 50, sitting="his")
    watch(home.tianyi, film, 10, sitting="hers")
    # They start where she is, and his place waits until they get there.
    for position, expected in ((12, (50, 12)), (8, (50, 8)), (50, (50, 50)), (60, (60, 60)), (40, (40, 40))):
        watch(home.ding, film, position, BOTH)
        assert places(home, film) == expected
    # Each goes on alone from there.
    watch(home.ding, film, 80, sitting="his again")
    watch(home.tianyi, film, 45, sitting="hers again")
    assert places(home, film) == (80, 45)


def test_leaving_and_joining_while_it_plays(home):
    film = home.root / FILM
    watch(home.ding, film, 50, sitting="his")
    watch(home.ding, film, 20, BOTH)
    # She falls asleep, and what he had seen before still holds.
    watch(home.ding, film, 30, ["ding"])
    assert places(home, film) == (50, 20)
    watch(home.ding, film, 55, ["ding"])
    watch(home.ding, film, 60, BOTH)
    assert places(home, film) == (60, 60)


def test_a_film_one_of_them_has_seen(home):
    film = home.root / FILM
    watch(home.ding, film, 100, sitting="his")
    watch(home.tianyi, film, 20, BOTH)
    assert places(home, film) == (100, 20) and states(home, FILM) == ["watched", "watching"]
    watch(home.tianyi, film, 95, BOTH)
    assert states(home, FILM) == ["watched", "watched"]
    # Once both have seen it, watching it again starts over for both.
    watch(home.tianyi, film, 5, BOTH, sitting="again")
    assert places(home, film) == (5, 5)


def test_alone_goes_wherever_the_file_does(home):
    film = home.root / FILM
    watch(home.ding, film, 50)
    watch(home.ding, film, 20, sitting="two")
    assert places(home, film) == (20, None)


def test_the_company_is_remembered_for_each_kind_of_screen(home):
    film = home.root / FILM
    assert titles(home.ding)[FILM]["company"] == {"tv": ["ding"], "device": ["ding"]}
    watch(home.ding, film, 20, BOTH)
    for who in (home.ding, home.tianyi):
        assert titles(who)[FILM]["company"]["device"] == BOTH
    assert titles(home.tianyi)[FILM]["company"]["tv"] == ["sienna"]
    watch(home.ding, film, 30, ["ding"])
    assert titles(home.ding)[FILM]["company"]["device"] == ["ding"]
    assert titles(home.tianyi)[FILM]["company"]["device"] == BOTH


def test_the_screen_last_watched_on_is_remembered(home):
    film = home.root / FILM
    assert titles(home.ding)[FILM]["screen"] is None
    for screen in ("tv", "device", "tv"):
        bookmarks.save_progress(["ding"], film, 20, 100, screen, screen)
        assert titles(home.ding)[FILM]["screen"] == screen
    assert titles(home.tianyi)[FILM]["screen"] is None and titles(home.ding)[SHOW]["screen"] is None


def test_play_on_the_tv(home, monkeypatch):
    film, played = str(home.root / FILM), []

    async def play(*args):
        played.append(args)

    monkeypatch.setattr("app.tv.play", play)
    for body in ({}, {"people": BOTH}, {"people": ["ding"], "position": 0}):
        assert home.tianyi.post("/api/play", json={"path": film} | body).status_code == 200
    video = home.root / FILM
    assert played == [(["sienna"], video, None), (BOTH, video, None), (["ding"], video, 0)]


def test_only_people_here_watch(home):
    film = str(home.root / FILM)
    progress = {"path": film, "position": 1, "duration": 2, "sitting": "one", "people": ["ding", "m4p-llmusage"]}
    assert home.ding.post("/api/progress", json=progress).status_code == 422
    assert home.ding.post("/api/play", json={"path": film, "people": ["nobody"]}).status_code == 422
    assert home.ding.post("/api/player/people", json={"people": []}).status_code == 422
    assert home.ding.post("/api/player/people", json={"people": ["nobody"]}).status_code == 422


@pytest.mark.parametrize("path", ["Film.2020.mkv", "/etc/passwd", ""])
def test_play_takes_only_a_library_video(home, path):
    assert home.ding.post("/api/play", json={"path": path}).status_code in (403, 404)


# ---------- subtitles ----------


ENGLISH = {"kind": "sidecar", "label": "en", "name": "Film.2020.en.srt"}
OFF = {"kind": "off"}


@pytest.fixture
def clock(monkeypatch):
    """When people choose, as seconds from now."""
    clock = SimpleNamespace(offset=0)
    clock.time = lambda: time.time() + clock.offset
    monkeypatch.setattr(bookmarks, "time", clock)
    return clock


def choose(who, path, choice):
    body = {"path": str(path), "subtitle": choice}
    assert who.post("/api/subtitle-choice", json=body).json() == body


def choice(who, path):
    answer = who.get("/api/subtitle-choice", params={"path": str(path)}).json()
    assert answer["path"] == str(path)
    return answer["subtitle"]


def test_the_chinese_subtitle_is_for_whoever_has_not_chosen(home, clock):
    film = home.root / FILM
    probed(film)
    assert choice(home.ding, film) is None
    # There was no Chinese one to choose then.
    clock.offset = -100
    choose(home.ding, film, ENGLISH)
    assert choice(home.ding, film) == ENGLISH and choice(home.tianyi, film) is None
    made = {"kind": "sidecar", "label": "zh", "name": subtitled(film).name}
    assert choice(home.ding, film) == made == choice(home.tianyi, film)
    clock.offset = 100
    choose(home.ding, film, OFF)
    assert choice(home.ding, film) == OFF and choice(home.tianyi, film) == made
    # Together they see what one of them chose, or the first of both.
    assert subtitles.choice(["sienna", "ding"], film) == OFF
    choose(home.tianyi, film, ENGLISH)
    assert subtitles.choice(["sienna", "ding"], film) == ENGLISH
    # Without the Chinese one every choice counts again.
    chinese.forget([str(film)])
    film.with_name(made["name"]).unlink()
    clock.offset = -100
    choose(home.ding, film, ENGLISH)
    assert choice(home.ding, film) == ENGLISH


def test_a_choice_made_in_another_episode_counts_when_that_had_its_chinese_subtitle(home, clock):
    first, second = (home.root / SHOW / f"Show.S01E0{number}.mkv" for number in (1, 2))
    for video in (first, second):
        probed(video)
    clock.offset = -100
    choose(home.ding, first, OFF)
    assert choice(home.ding, second) == OFF
    subtitled(second)
    made = {"kind": "sidecar", "label": "zh", "name": "Show.S01E02.zh.srt"}
    assert choice(home.ding, second) == made and choice(home.ding, first) == OFF
    subtitled(first)
    assert choice(home.ding, second) == made
    clock.offset = 100
    choose(home.ding, first, OFF)
    assert choice(home.ding, second) == OFF
    # Its own goes before that of the other.
    choose(home.ding, second, made)
    assert choice(home.ding, second) == made and choice(home.ding, first) == OFF


def test_a_chinese_subtitle_the_film_came_with_was_always_there(home, clock):
    film = home.root / FILM
    clock.offset = -100
    choose(home.ding, film, OFF)
    probed(film, track(2, "eng"), track(3, "chi"))
    assert choice(home.ding, film) == OFF
    own = {"kind": "stream", "index": 3, "language": "chi"}
    assert choice(home.tianyi, film) == own
    # So one that is made of it, with both languages, changes nothing for whoever wants none.
    ours = subtitled(film, "embedded", None)
    assert choice(home.tianyi, film) == {"kind": "sidecar", "label": "zh", "name": ours.name}
    assert choice(home.ding, film) == OFF
    # Without it there is the film's own again.
    ours.unlink()
    chinese.refuse(ours)
    assert choice(home.tianyi, film) == own
    # A film in Chinese is left as it is.
    probed(film, track(3, "chi"), sounds=[sound("chi")])
    assert choice(home.tianyi, film) is None
