"""Two people, each with a bookmark of their own in everything, watching apart and together."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import bookmarks
import config
import library
from app import app

from .conftest import INTERLACE, PHONE, write_registry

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
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "TMDB_TOKEN", "")
    monkeypatch.setattr("media.probe", lambda *args, **kwargs: None)
    write_registry(
        device_registry.path,
        [("his", "ding", True), ("hers", "sienna", False), ("machine", "m4p-llmusage", True)],
        {"ding": "Ding", "sienna": "Tianyi"},
    )
    yield SimpleNamespace(ding=phone("his"), tianyi=phone("hers"), machine=phone("machine"), root=root.resolve())
    library.close_media_probes()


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

    async def play_file(path):
        assert path == film

    monkeypatch.setattr("app.kodi.play_file", play_file)
    monkeypatch.setattr("app.tv_progress.follow", lambda *args: played.append(args))
    for body in ({}, {"people": BOTH}, {"people": ["ding"], "position": 0}):
        assert home.tianyi.post("/api/play", json={"path": film} | body).status_code == 200
    assert [(people, position) for people, _, position in played] == [(["sienna"], None), (BOTH, None), (["ding"], 0)]


def test_only_people_here_watch(home):
    film = str(home.root / FILM)
    progress = {"path": film, "position": 1, "duration": 2, "sitting": "one", "people": ["ding", "m4p-llmusage"]}
    assert home.ding.post("/api/progress", json=progress).status_code == 422
    assert home.ding.post("/api/play", json={"path": film, "people": ["nobody"]}).status_code == 422
    assert home.ding.post("/api/player/people", json={"people": []}).status_code == 422
    assert home.ding.post("/api/player/people", json={"people": ["ding"]}).status_code == 409


@pytest.mark.parametrize("path", ["Film.2020.mkv", "/etc/passwd", ""])
def test_play_takes_only_a_library_video(home, path):
    assert home.ding.post("/api/play", json={"path": path}).status_code in (403, 404)
