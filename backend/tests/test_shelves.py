"""Two people, each with a shelf the other may look at, and what a lock or a hidden DVD keeps from them."""

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import config
import library
import tmdb
from app import app
from store import database

from .conftest import INTERLACE, PHONE, write_registry

FILM, SHOW, OTHER = "Film.2020.mkv", "Show.S01", "Other.2021.mkv"


def phone(key):
    return TestClient(app, base_url=INTERLACE, client=PHONE, headers={"Authorization": f"Bearer {key}"})


@pytest.fixture
def home(monkeypatch, tmp_path, device_registry):
    """Ding, whose key is an admin's, and Tianyi, with a film, a show and another film between them."""
    root = tmp_path / "films"
    show = root / SHOW
    show.mkdir(parents=True)
    for name in ("Show.S01E01.mkv", "Show.S01E02.mkv"):
        (show / name).write_bytes(b"episode")
    for name in (FILM, OTHER):
        (root / name).write_bytes(b"film")
    (root / "Film.2020.en.srt").write_bytes(b"subtitle")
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


def put(person, title_id):
    response = person.post("/api/shelf", json={"id": title_id})
    assert response.status_code == 200
    return response.json()


def access(person, value, title_id=None):
    response = person.post("/api/shelf/access", json={"access": value} | ({"id": title_id} if title_id else {}))
    assert response.status_code == 200
    return response.json()


def catalog(person):
    return person.get("/api/catalog").json()


def titles(view):
    return {title["id"]: title for title in view["titles"]}


def progress(person, path, position, duration=100):
    return person.post("/api/progress", json={"path": str(path), "position": position, "duration": duration})


def test_each_person_has_their_own_shelf_and_sees_the_others(home):
    put(home.ding, FILM)
    put(home.tianyi, SHOW)
    his, hers = catalog(home.ding), catalog(home.tianyi)
    assert [shelf["person"]["name"] for shelf in his["shelves"]] == ["Ding", "Tianyi"]
    assert [shelf["person"]["name"] for shelf in hers["shelves"]] == ["Tianyi", "Ding"]
    assert his["shelves"][0] == hers["shelves"][1] and his["shelves"][1] == hers["shelves"][0]
    assert his["shelves"][0]["want"] == [FILM] and his["shelves"][1]["want"] == [SHOW]
    # `access` is on one's own DVDs only: nobody sets another's.
    assert titles(his)[FILM]["access"] == "open" and titles(his)[SHOW]["access"] is None
    # A key that is nobody's reads the library and has no shelf.
    assert [shelf["person"]["name"] for shelf in catalog(home.machine)["shelves"]] == ["Ding", "Tianyi"]


def test_what_one_watches_is_not_the_others(home):
    episode = home.root / SHOW / "Show.S01E01.mkv"
    progress(home.ding, home.root / FILM, 100)
    progress(home.ding, episode, 30)
    # Tianyi goes on with a DVD from Ding's shelf, and it is hers from there.
    progress(home.tianyi, episode, 5)
    his, hers = catalog(home.ding), catalog(home.tianyi)
    assert [his["shelves"][0][state] for state in ("want", "watching", "watched")] == [[], [SHOW], [FILM]]
    assert [hers["shelves"][0][state] for state in ("want", "watching", "watched")] == [[], [SHOW], []]
    assert titles(his)[SHOW]["files"][0]["progress"]["position"] == 30
    assert titles(hers)[SHOW]["files"][0]["progress"]["position"] == 5
    assert titles(his)[FILM]["watched"] and titles(hers)[FILM]["watched"] is None
    assert home.tianyi.get("/api/progress", params={"path": str(home.root / FILM)}).status_code == 404
    home.tianyi.request("DELETE", "/api/catalog/watched", json={"id": SHOW})
    assert home.ding.get("/api/progress", params={"path": str(episode)}).json()["position"] == 30


def requests(home, title_id):
    """Every way to open a title or change it."""
    path = home.root / title_id
    video = str(path if path.is_file() else path / "Show.S01E01.mkv")
    subtitle = {"subtitle": {"kind": "off"}}
    return {
        "file": ("GET", "/api/file", {"params": {"path": video}}),
        "sidecar": ("GET", "/api/file", {"params": {"path": str(Path(video).with_suffix(".en.srt"))}}),
        "upload": ("POST", "/api/upload", {"files": {"file": (f"{title_id}/a.mkv", b"1", "video/mp4")}}),
        "thumbnail": ("GET", "/api/thumbnail", {"params": {"path": video}}),
        "progress": ("GET", "/api/progress", {"params": {"path": video}}),
        "save progress": ("POST", "/api/progress", {"json": {"path": video, "position": 1, "duration": 2}}),
        "clear progress": ("DELETE", "/api/progress", {"json": {"path": video}}),
        "subtitle": ("GET", "/api/subtitle-choice", {"params": {"path": video}}),
        "save subtitle": ("POST", "/api/subtitle-choice", {"json": {"path": video} | subtitle}),
        "upload subtitle": (
            "POST",
            "/api/upload/subtitle",
            {"data": {"video_path": video}, "files": {"file": ("a.srt", b"1", "text/plain")}},
        ),
        "play": ("POST", "/api/play", {"json": {"path": video}}),
        "delete file": ("DELETE", "/api/library", {"json": {"path": video}}),
        "delete title": ("DELETE", "/api/catalog/title", {"json": {"id": title_id}}),
        "watched": ("POST", "/api/catalog/watched", {"json": {"id": title_id}}),
        "unwatched": ("DELETE", "/api/catalog/watched", {"json": {"id": title_id}}),
        "shelve": ("POST", "/api/shelf", {"json": {"id": title_id}}),
        "unshelve": ("DELETE", "/api/shelf", {"json": {"id": title_id}}),
        "together": ("POST", "/api/shelf/together", {"json": {"id": title_id}}),
        "apart": ("DELETE", "/api/shelf/together", {"json": {"id": title_id}}),
        "search": ("GET", "/api/catalog/search", {"params": {"id": title_id}}),
        "candidate": ("GET", "/api/catalog/poster", {"params": {"id": title_id, "tmdbId": 1}}),
        "match": ("POST", "/api/catalog/match", {"json": {"id": title_id, "tmdbId": 1}}),
        "unmatch": ("DELETE", "/api/catalog/match", {"json": {"id": title_id}}),
        "backdrop": ("GET", "/api/art", {"params": {"id": title_id, "kind": "backdrop"}}),
    }


@pytest.mark.parametrize("whole", [False, True])
@pytest.mark.parametrize(("value", "status"), [("locked", 403), ("hidden", 404)])
@pytest.mark.parametrize("title_id", [FILM, SHOW])
def test_a_shut_dvd_opens_for_nobody_but_its_owner(home, monkeypatch, whole, value, status, title_id):
    monkeypatch.setattr(config, "TMDB_TOKEN", "token")
    # Ding's key is an admin's, and Tianyi's lock holds against it all the same.
    put(home.tianyi, title_id)
    access(home.tianyi, value, None if whole else title_id)
    for name, (method, path, body) in requests(home, title_id).items():
        response = home.ding.request(method, path, **body)
        assert response.status_code == status, name
        assert response.json() == {"detail": "Locked by Tianyi" if value == "locked" else "Title not found"}, name
    assert catalog(home.ding)["shelves"][0]["want"] == []
    assert (home.root / title_id).exists()
    video = home.root / title_id if title_id == FILM else home.root / title_id / "Show.S01E01.mkv"
    assert home.tianyi.get("/api/file", params={"path": str(video)}).status_code == 200
    assert progress(home.tianyi, video, 10).status_code == 200


def test_a_locked_dvd_shows_its_cover_and_nothing_else(home, monkeypatch):
    details = {"logo_path": None, "runtime": 90, "certification": "15", "genres": ["Drama"], "crew": [], "cast": []}
    with database() as db:
        db.execute(
            "INSERT INTO matches (title_id, tmdb_id, title, year, overview, poster_path, looked_up, metadata) "
            "VALUES (?, 7, 'The Film', 2020, 'What happens', '/p.jpg', 1, ?)",
            (FILM, json.dumps(details)),
        )
    # The film is the only title, so that nothing is looked up at TMDB.
    (home.root / OTHER).unlink()
    shutil.rmtree(home.root / SHOW)
    monkeypatch.setattr(config, "TMDB_TOKEN", "token")
    put(home.tianyi, FILM)
    for kind in ("poster", "backdrop"):
        art = tmdb.art_path(FILM, kind)
        art.parent.mkdir(exist_ok=True)
        art.write_bytes(b"art")
    access(home.tianyi, "locked", FILM)
    his = catalog(home.ding)
    film = titles(his)[FILM]
    assert (film["title"], film["year"], film["poster"], film["lockedBy"]) == ("The Film", 2020, True, "sienna")
    assert film["overview"] is film["runtime"] is None and film["files"] == film["genres"] == []
    assert his["library"].count(FILM) == 1 and his["shelves"][1]["want"] == [FILM]
    assert home.ding.get("/api/art", params={"id": FILM, "kind": "poster"}).content == b"art"
    assert home.ding.get("/api/art", params={"id": FILM, "kind": "backdrop"}).status_code == 403
    hers = titles(catalog(home.tianyi))[FILM]
    assert (hers["access"], hers["lockedBy"], hers["overview"]) == ("locked", None, "What happens")
    assert len(hers["files"]) == 1


def test_a_hidden_dvd_is_nowhere_for_the_other(home, monkeypatch):
    progress(home.tianyi, home.root / FILM, 10)
    access(home.tianyi, "hidden", FILM)

    async def downloads():
        return [{"name": name} for name in (FILM, OTHER, f"[METADATA]{FILM}")]

    async def now_playing():
        return {"active": True, "title": "Film", "file": str(home.root / FILM), "speed": 1}

    monkeypatch.setattr("app.aria2.all_downloads", downloads)
    monkeypatch.setattr("app.kodi.now_playing", now_playing)
    his = catalog(home.ding)
    assert FILM not in str(his)
    assert FILM not in home.ding.get("/api/library").text
    assert home.ding.get("/api/downloads").json() == [{"name": OTHER}]
    # The remote still works; it does not say what is on.
    assert home.ding.get("/api/player").json() == {"active": True, "title": "", "file": "", "speed": 1}

    hers = catalog(home.tianyi)
    assert hers["shelves"][0]["watching"] == [FILM] and titles(hers)[FILM]["access"] == "hidden"
    assert FILM in home.tianyi.get("/api/library").text
    assert len(home.tianyi.get("/api/downloads").json()) == 3
    assert home.tianyi.get("/api/player").json()["title"] == "Film"

    access(home.tianyi, "open", FILM)
    assert catalog(home.ding)["shelves"][1]["watching"] == [FILM]
    assert home.ding.get("/api/player").json()["title"] == "Film"


def test_the_stricter_of_a_dvd_and_its_shelf_holds(home):
    for title_id in (FILM, SHOW):
        put(home.tianyi, title_id)
    access(home.tianyi, "hidden", FILM)
    access(home.tianyi, "locked")
    his = catalog(home.ding)
    assert his["shelves"][1]["access"] == "locked" and his["shelves"][1]["want"] == [SHOW]
    assert titles(his)[SHOW]["lockedBy"] == "sienna" and FILM not in titles(his)

    # A hidden shelf is not there to look at, and neither is what stands on it.
    access(home.tianyi, "hidden")
    his = catalog(home.ding)
    assert len(his["shelves"]) == 1 and his["library"] == [OTHER]
    hers = catalog(home.tianyi)
    assert hers["shelves"][0]["access"] == "hidden" and set(hers["library"]) == {FILM, SHOW, OTHER}
    # Each DVD keeps its own setting for when the shelf opens again.
    access(home.tianyi, "open")
    assert set(titles(catalog(home.ding))) == {SHOW, OTHER}


def test_a_dvd_on_ones_own_shelf_stays_whatever_the_other_does(home):
    put(home.ding, FILM)
    put(home.tianyi, FILM)
    access(home.tianyi, "hidden", FILM)
    his = catalog(home.ding)
    assert his["shelves"][0]["want"] == [FILM] and his["shelves"][1]["want"] == []
    assert titles(his)[FILM]["lockedBy"] is None and len(titles(his)[FILM]["files"]) == 1


def test_only_the_owner_sets_access(home):
    put(home.tianyi, FILM)
    response = home.ding.post("/api/shelf/access", json={"id": FILM, "access": "hidden"})
    assert response.status_code == 404
    assert home.ding.post("/api/shelf/access", json={"access": "shut"}).status_code == 422
    # A whole-shelf setting is always the caller's own.
    access(home.ding, "hidden")
    assert len(catalog(home.ding)["shelves"]) == 2 and catalog(home.ding)["shelves"][1]["access"] == "open"


def test_deleting_keeps_it_on_the_shelf_of_whoever_finished_it(home):
    progress(home.ding, home.root / FILM, 100)
    progress(home.tianyi, home.root / FILM, 20)
    response = home.tianyi.request("DELETE", "/api/catalog/title", json={"id": FILM})
    assert response.status_code == 200
    his, hers = catalog(home.ding), catalog(home.tianyi)
    assert response.json() == hers
    assert his["shelves"][0]["watched"] == [FILM] and FILM not in his["library"]
    assert hers["shelves"][0]["watching"] == [] and hers["shelves"][1]["watched"] == [FILM]
    assert titles(hers)[FILM]["watched"] is None and titles(his)[FILM]["watched"]


def test_watching_together_moves_both_and_never_back(home):
    film = home.root / FILM
    progress(home.tianyi, film, 40)
    response = home.ding.post("/api/shelf/together", json={"id": FILM})
    assert response.json()["shelves"][0]["want"] == [FILM] and titles(response.json())[FILM]["together"]
    progress(home.ding, film, 10)
    assert home.tianyi.get("/api/progress", params={"path": str(film)}).json()["position"] == 40
    progress(home.ding, film, 60)
    assert home.tianyi.get("/api/progress", params={"path": str(film)}).json()["position"] == 60
    progress(home.tianyi, film, 100)
    assert catalog(home.ding)["shelves"][0]["watched"] == [FILM]
    progress(home.ding, film, 5)
    assert catalog(home.tianyi)["shelves"][0]["watched"] == [FILM]

    # Whoever locks theirs watches alone, and so do both once it ends.
    access(home.ding, "locked", FILM)
    progress(home.ding, film, 3)
    assert not titles(catalog(home.ding))[FILM]["together"]
    access(home.ding, "open", FILM)
    response = home.tianyi.request("DELETE", "/api/shelf/together", json={"id": FILM})
    assert not titles(response.json())[FILM]["together"]
    other = home.root / OTHER
    progress(home.ding, other, 50)
    assert home.tianyi.get("/api/progress", params={"path": str(other)}).status_code == 404


@pytest.mark.parametrize("path", ["Film.2020.mkv", "/etc/passwd", ""])
def test_play_takes_only_a_library_video(home, path):
    assert home.ding.post("/api/play", json={"path": path}).status_code in (403, 404)
    assert Path(home.root / FILM).is_file()
