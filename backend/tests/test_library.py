import asyncio
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

import config
import events
import library
import store
import tmdb
from app import app
from library import ParsedName, parse_name
from store import database

from .conftest import DEVICE_KEY, INTERLACE, PHONE

OFFICE = "The.Office.US.S02.1080p.BluRay.x265-RARBG"
TWIN_PEAKS = "Twin.Peaks.SEASON.01.S01.COMPLETE.1080p.10bit.BluRay.6CH.x265.HEVC-PSA"
SWEENEY = (
    "www.UIndex.org    -    Sweeney Todd The Demon Barber of Fleet Street 2007 "
    "REPACK2 UHD BluRay 1080p DDP 5 1 DoVi HDR10 x265-SM737"
)
NAMES = [
    ("1917 (2019) [1080p] [BluRay] [5.1] [YTS.MX]", ParsedName("1917", 2019)),
    (
        "Autumn Sonata (1978) Criterion (1080p BluRay x265 HEVC 10bit AAC 1.0 Swedish Tigole)",
        ParsedName("Autumn Sonata", 1978),
    ),
    ("Scum 1979 Remastered 1080p BluRay HEVC x265 BONE.mkv", ParsedName("Scum", 1979)),
    (
        "The Worst Person In The World (2021) [1080p] [BluRay] [5.1] [YTS.MX]",
        ParsedName("The Worst Person In The World", 2021),
    ),
    (OFFICE, ParsedName("The Office US", season=2)),
    ("The.Office.US.S02E01.1080p.BluRay.x265-RARBG.mkv", ParsedName("The Office US", season=2, episode=1)),
    (TWIN_PEAKS, ParsedName("Twin Peaks", season=1)),
    (
        "Twin.Peaks.S01E01.Northwest.Passage.1080p.10bit.BluRay.6CH.x265.HEVC-PSA.mkv",
        ParsedName("Twin Peaks", season=1, episode=1),
    ),
    (SWEENEY, ParsedName("Sweeney Todd The Demon Barber of Fleet Street", 2007)),
    ("thunderbird.tmp", None),
]


@pytest.fixture(autouse=True)
def isolated_catalog(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "TMDB_TOKEN", "")
    monkeypatch.setattr(config, "TMDB_LANGUAGE", "en-US")
    monkeypatch.setattr("media.probe", lambda *args, **kwargs: None)
    monkeypatch.setattr("library.shutil.disk_usage", lambda path: SimpleNamespace(total=100, free=40))


def catch_up():
    """What the service does in the background."""
    asyncio.run(library.catch_up())


@pytest.fixture
def catalog_dir(mock_download_dir, monkeypatch):
    root = mock_download_dir / "catalog"
    root.mkdir()
    monkeypatch.setattr(config, "DOWNLOAD_DIR", root)
    entries = [NAMES[index][0] for index in (0, 1, 2, 3, 4, 6, 8)]
    for index, name in enumerate(entries):
        entry = root / name
        if entry.suffix == ".mkv":
            entry.write_bytes(b"movie")
        else:
            entry.mkdir()
            if name == OFFICE:
                for episode in (10, 2, 1):
                    (entry / f"The.Office.US.S02E{episode:02}.1080p.BluRay.x265-RARBG.mkv").write_bytes(b"episode")
                video = entry / NAMES[5][0]
                for suffix in ("-cn.srt", ".en.ass", "_commentary.ssa", ".srt", ".fr.vtt"):
                    (entry / f"{video.stem}{suffix}").write_bytes(b"subtitle")
                (entry / "unrelated.srt").write_bytes(b"not a sidecar")
                (entry / "Extras.mkv").write_bytes(b"extra")
                (entry / "SeasonOnly.S02.mkv").write_bytes(b"extra")
            elif name == TWIN_PEAKS:
                (entry / NAMES[7][0]).write_bytes(b"episode")
            else:
                nested = entry / "disc"
                nested.mkdir()
                (nested / "feature.mkv").write_bytes(b"movie")
            (entry / "Sample.mkv").write_bytes(b"sample")
            (entry / "movie_sample_clip.mp4").write_bytes(b"sample")
            hidden = entry / ".hidden"
            hidden.mkdir()
            (hidden / "hidden.mkv").write_bytes(b"hidden")
        for path in [entry, *entry.rglob("*")]:
            os.utime(path, (1000.75 + index, 1000.75 + index))
    (root / "thunderbird.tmp").write_bytes(b"temporary")
    (root / "Sample.mkv").write_bytes(b"sample")
    for name in (".hidden", "NoVideos", "OnlySample"):
        entry = root / name
        entry.mkdir()
        if name == ".hidden":
            (entry / "hidden.mkv").write_bytes(b"hidden")
        elif name == "OnlySample":
            (entry / "sample.mkv").write_bytes(b"sample")
    return root


@pytest.mark.parametrize(("name", "expected"), NAMES)
def test_parse_real_names(name, expected):
    assert parse_name(name) == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("2001.A.Space.Odyssey.1968.2160p.mkv", ParsedName("2001 A Space Odyssey", 1968)),
        ("Film_WEB-DL_1080p.mkv", ParsedName("Film")),
        ("Film [Release Group] 2020.mkv", ParsedName("Film")),
        ("Film (Director's Cut).mkv", ParsedName("Film")),
        ("Film.S03.mkv", ParsedName("Film", season=3)),
        ("Film.SEASON.03.S03E01.mkv", ParsedName("Film", season=3, episode=1)),
        (
            "The.Office.US.S03E12E13.1080p.BluRay.x265-RARBG.mp4",
            ParsedName("The Office US", season=3, episode=12, last_episode=13),
        ),
        ("Show.S01E01-E02.mkv", ParsedName("Show", season=1, episode=1, last_episode=2)),
        ("Show s01e05-06 720p.mkv", ParsedName("Show", season=1, episode=5, last_episode=6)),
        ("Show.S01E04-1080p.mkv", ParsedName("Show", season=1, episode=4)),
        ("Show.S01E04E04.mkv", ParsedName("Show", season=1, episode=4)),
        ("1080p.mkv", None),
    ],
)
def test_parse_boundaries(name, expected):
    assert parse_name(name) == expected


def test_catalog_without_token(client, catalog_dir, httpx_mock):
    response = client.get("/api/catalog")
    assert response.status_code == 200
    data = response.json()
    assert set(data) == {"revision", "disk", "titles"} and data["revision"] == events.revision
    assert data["disk"] == {"free": 40, "total": 100}
    titles = data["titles"]
    assert len(titles) == 7
    assert [title["added"] for title in titles] == list(range(1006, 999, -1))
    assert all(type(title["added"]) is int for title in titles)
    expected = {NAMES[index][0]: NAMES[index][1] for index in (0, 1, 2, 3, 4, 6, 8)}
    for title in titles:
        assert set(title) == {
            "id",
            "kind",
            "title",
            "year",
            "season",
            "overview",
            "tmdbId",
            "poster",
            "backdrop",
            "logo",
            "runtime",
            "certification",
            "genres",
            "crew",
            "matched",
            "cast",
            "added",
            "files",
            "people",
            "company",
            "screen",
        }
        assert title["people"] == [{"person": "test phone", "state": None, "since": None, "next": None}]
        assert title["company"] == {"tv": ["test phone"], "device": ["test phone"]}
        assert title["title"] == expected[title["id"]].title
        assert title["year"] == expected[title["id"]].year
        assert title["season"] == expected[title["id"]].season
        assert title["kind"] == ("show" if title["id"] in (OFFICE, TWIN_PEAKS) else "movie")
        assert title["poster"] is False and title["backdrop"] is False
        assert title["overview"] is None and title["tmdbId"] is None
        assert title["logo"] is False and title["runtime"] is None and title["certification"] is None
        assert title["genres"] == title["crew"] == title["cast"] == []
        assert title["matched"] is None
        for file in title["files"]:
            assert set(file) == {
                "path",
                "name",
                "size",
                "download",
                "extra",
                "season",
                "episode",
                "lastEpisode",
                "episodeTitle",
                "episodeOverview",
                "airDate",
                "runtime",
                "still",
                "strip",
                "media",
                "chinese",
                "subtitles",
                "progress",
            }
            assert file["lastEpisode"] is None
            assert Path(file["path"]).is_file()
            assert file["size"] == Path(file["path"]).stat().st_size
            assert file["progress"] == {} and file["episodeTitle"] is None
            assert file["episodeOverview"] is None and file["airDate"] is None and file["runtime"] is None
            assert file["still"] is False and file["strip"] is False and file["media"] is None
            assert file["download"] is None and file["extra"] is (title["kind"] == "show" and file["episode"] is None)
    office = next(title for title in titles if title["id"] == OFFICE)
    assert [file["episode"] for file in office["files"]] == [1, 2, 10, None, None]
    assert [file["season"] for file in office["files"]] == [2, 2, 2, None, None]
    assert office["files"][-2]["name"] == "Extras.mkv"
    assert {sub["label"] for sub in office["files"][0]["subtitles"]} == {"cn", "en", "commentary", "", "fr"}
    for subtitle in office["files"][0]["subtitles"]:
        assert set(subtitle) == {"path", "name", "label"}
        assert Path(subtitle["path"]).name == subtitle["name"]
    assert not httpx_mock.get_requests()
    with sqlite3.connect(config.DATA_DIR / "library.db") as db:
        assert db.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == 0
    assert client.get("/api/art", params={"id": OFFICE, "kind": "poster"}).status_code == 404


def test_catalog_tmdb_and_art_are_cached(client, catalog_dir, monkeypatch, httpx_mock):
    monkeypatch.setattr(config, "TMDB_TOKEN", "test-token")
    monkeypatch.setattr(config, "TMDB_LANGUAGE", "fr-FR")
    calls = []
    movie_queries = [
        "1917",
        "Autumn Sonata",
        "Scum",
        "The Worst Person In The World",
        "Sweeney Todd The Demon Barber of Fleet Street",
    ]

    def tmdb_response(request):
        calls.append(request)
        assert request.headers["authorization"] == "Bearer test-token"
        path = request.url.path
        if request.url.host == "image.tmdb.org":
            assert path.startswith(("/t/p/w500/", "/t/p/w1280/"))
            return httpx.Response(200, content=b"image:" + path.encode(), headers={"content-type": "image/jpeg"})
        assert request.url.params["language"] == "fr-FR"
        if path == "/3/search/movie":
            query = request.url.params["query"]
            index = movie_queries.index(query)
            year = [2019, 1978, 1979, 2021, 2007][index]
            assert request.url.params["year"] == str(year)
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": 100 + index,
                            "title": query + " matched",
                            "release_date": f"{year}-01-01",
                            "overview": "Movie overview",
                            "poster_path": f"/movie{index}.jpg",
                            "backdrop_path": f"/movie{index}-back.jpg",
                        },
                        {"id": 999, "title": "Do not use the second result"},
                    ]
                },
            )
        if path == "/3/search/tv":
            query = request.url.params["query"]
            if query == "The Office US":
                return httpx.Response(200, json={"results": []})
            assert query in ("The Office", "Twin Peaks")
            tmdb_id = 2316 if query == "The Office" else 1920
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": tmdb_id,
                            "name": query,
                            "first_air_date": "2005-03-24" if tmdb_id == 2316 else "1990-04-08",
                            "overview": "Show overview",
                            "poster_path": f"/show{tmdb_id}.jpg",
                            "backdrop_path": f"/show{tmdb_id}-back.jpg",
                        }
                    ]
                },
            )
        if re.fullmatch(r"/3/(movie|tv)/\d+", path):
            assert request.url.params["include_image_language"] == "en,null"
            assert request.url.params["append_to_response"] == (
                "credits,images,release_dates" if "/movie/" in path else "credits,images,content_ratings"
            )
            return httpx.Response(200, json={})
        assert path in ("/3/tv/2316/season/2", "/3/tv/1920/season/1")
        assert request.url.params["append_to_response"] == "credits"
        return httpx.Response(
            200,
            json={
                "episodes": [
                    {"episode_number": 1, "name": "The Dundies" if "2316" in path else "Northwest Passage"},
                    {"episode_number": 2, "name": "Sexual Harassment"},
                    {"episode_number": 10, "name": "Christmas Party"},
                ]
            },
        )

    httpx_mock.add_callback(
        tmdb_response, url=re.compile(r"https://(?:api\.themoviedb|image\.tmdb)\.org/.*"), is_reusable=True
    )
    before = client.get("/api/catalog").json()
    assert calls == [] and all(title["tmdbId"] is None for title in before["titles"])
    catch_up()
    data = client.get("/api/catalog").json()
    # Once for each title that gained something.
    assert data["revision"] == before["revision"] + 7
    assert len(data["titles"]) == 7
    for title in data["titles"]:
        assert title["tmdbId"] is not None and title["matched"] == "auto"
        assert title["poster"] is True and title["backdrop"] is True
        assert title["overview"] in ("Movie overview", "Show overview")
        if title["kind"] == "movie":
            assert title["title"].endswith(" matched")
    office = next(title for title in data["titles"] if title["id"] == OFFICE)
    assert (office["title"], office["year"], office["tmdbId"]) == ("The Office", 2005, 2316)
    assert [file["episodeTitle"] for file in office["files"]] == [
        "The Dundies",
        "Sexual Harassment",
        "Christmas Party",
        None,
        None,
    ]
    for kind, width, source in (("poster", "w500", "show2316.jpg"), ("backdrop", "w1280", "show2316-back.jpg")):
        art = client.get("/api/art", params={"id": OFFICE, "kind": kind})
        assert art.status_code == 200
        assert art.headers["content-type"] == "image/jpeg"
        assert art.content == f"image:/t/p/{width}/{source}".encode()
    catch_up()
    assert client.get("/api/catalog").json() == data
    assert len(calls) == 31  # Eight searches, seven details, two seasons and fourteen images.
    assert client.get("/api/art", params={"id": OFFICE, "kind": "other"}).status_code == 422
    assert client.get("/api/art", params={"id": "../missing", "kind": "poster"}).status_code == 404

    # Without the token what TMDB has said stays.
    monkeypatch.setattr(config, "TMDB_TOKEN", "")
    catch_up()
    assert client.get("/api/catalog").json() == data and len(calls) == 31


@pytest.fixture
def one_movie(mock_download_dir, monkeypatch):
    root = mock_download_dir / "single"
    root.mkdir()
    movie = root / "Film.2020.mkv"
    movie.write_bytes(b"movie")
    monkeypatch.setattr(config, "DOWNLOAD_DIR", root)
    monkeypatch.setattr(config, "TMDB_TOKEN", "test-token")
    return movie


def only_title(client):
    [title] = client.get("/api/catalog").json()["titles"]
    return title


def test_an_empty_search_holds_for_a_week(client, one_movie, httpx_mock):
    def look_back(days):
        with database() as db:
            db.execute("UPDATE matches SET looked_up = ?", (time.time() - days * 86400,))
        catch_up()

    httpx_mock.add_response(json={"results": []})
    catch_up()
    look_back(6)
    assert only_title(client)["tmdbId"] is None and len(httpx_mock.get_requests()) == 1
    httpx_mock.add_response(json={"results": [{"id": 42, "title": "Out now"}]})
    httpx_mock.add_response(json={})
    look_back(8)
    assert only_title(client)["title"] == "Out now"


def test_a_tmdb_that_is_away_holds_nobody_up(client, one_movie, httpx_mock):
    httpx_mock.add_exception(httpx.ReadTimeout("slow"))
    first = client.get("/api/catalog").json()
    assert first["titles"][0]["title"] == "Film" and not httpx_mock.get_requests()
    catch_up()
    assert client.get("/api/catalog").json() == first
    httpx_mock.add_response(json={"results": [{"id": 42, "title": "Matched", "poster_path": "/poster.jpg"}]})
    httpx_mock.add_response(json={})
    httpx_mock.add_response(content=b"poster")
    catch_up()
    later = client.get("/api/catalog").json()
    assert later["revision"] > first["revision"] and later["titles"][0]["poster"] is True


@pytest.mark.parametrize("failure", ["network", "http", "json"])
def test_failed_search_is_retried(client, one_movie, httpx_mock, failure):
    if failure == "network":
        httpx_mock.add_exception(httpx.ConnectError("offline"))
    elif failure == "http":
        httpx_mock.add_response(status_code=503)
    else:
        httpx_mock.add_response(content=b"not json")
    httpx_mock.add_response(json={"results": [{"id": 42, "title": "Matched", "release_date": "2021-01-01"}]})
    httpx_mock.add_response(json={})
    catch_up()
    assert only_title(client)["title"] == "Film"
    with sqlite3.connect(config.DATA_DIR / "library.db") as db:
        assert db.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == 0
    catch_up()
    title = only_title(client)
    assert (title["title"], title["year"], title["tmdbId"]) == ("Matched", 2021, 42)
    assert len(httpx_mock.get_requests()) == 3


def test_failed_image_is_retried_without_search(client, one_movie, httpx_mock):
    httpx_mock.add_response(json={"results": [{"id": 42, "title": "Matched", "poster_path": "/poster.jpg"}]})
    httpx_mock.add_response(json={})
    httpx_mock.add_response(status_code=503)
    httpx_mock.add_response(content=b"poster")
    catch_up()
    assert only_title(client)["poster"] is False
    assert client.get("/api/art", params={"id": one_movie.name, "kind": "poster"}).status_code == 404
    catch_up()
    assert only_title(client)["poster"] is True
    catch_up()
    requests = httpx_mock.get_requests()
    assert len(requests) == 4
    assert requests[2].url == requests[3].url


def watch(client, path, position=10, duration=100, **more):
    body = {"path": str(path), "position": position, "duration": duration, "sitting": "one"} | more
    response = client.post("/api/progress", json=body)
    assert response.status_code == 200 and response.json() == {"ok": True}


def mark(client, path, person="test phone"):
    return client.get("/api/progress", params={"path": str(path)}).json().get(person)


def going_on(client):
    """What the client's person is in the middle of, latest first."""
    catalog = client.get("/api/catalog").json()
    return [(title_id, mine(catalog, title_id)["next"]) for title_id in standing(catalog)["watching"]]


def test_progress_round_trip(client, catalog_dir, monkeypatch):
    episode = catalog_dir / OFFICE / NAMES[5][0]
    next_episode = catalog_dir / OFFICE / "The.Office.US.S02E02.1080p.BluRay.x265-RARBG.mkv"
    last_episode = catalog_dir / TWIN_PEAKS / NAMES[7][0]
    clock = iter((100.75, 200.75, 300.75, 400.75, 500.75))
    monkeypatch.setattr("bookmarks.time", SimpleNamespace(time=lambda: next(clock)))
    assert client.get("/api/progress", params={"path": str(episode)}).json() == {}
    watch(client, episode, 75.2)
    record = {"position": 75.2, "duration": 100.0, "finished": False, "updated": 100}
    assert client.get("/api/progress", params={"path": str(episode)}).json() == {"test phone": record}
    catalog = client.get("/api/catalog").json()
    assert all(type(title["added"]) is int for title in catalog["titles"])
    assert titled(catalog, OFFICE)["files"][0]["progress"] == {"test phone": record}
    assert mine(catalog, OFFICE) == {
        "person": "test phone",
        "state": "watching",
        "since": 100,
        "next": str(episode),
    }
    with sqlite3.connect(config.DATA_DIR / "library.db") as db:
        columns = {row[1]: row[2] for row in db.execute("PRAGMA table_info(progress)")}
        assert columns["updated"] == "INTEGER"
        assert db.execute("SELECT updated, typeof(updated) FROM progress").fetchone() == (100, "integer")

    watch(client, episode, 90)
    assert mark(client, episode)["finished"] is True
    assert going_on(client) == [(OFFICE, str(next_episode))]
    watch(client, last_episode, 1)
    assert going_on(client) == [(TWIN_PEAKS, str(last_episode)), (OFFICE, str(next_episode))]
    watch(client, last_episode, 100)
    assert going_on(client) == [(OFFICE, str(next_episode))]
    watch(client, episode, 0, 0)
    assert mark(client, episode)["finished"] is False


def test_the_latest_write_goes_first_when_timestamps_tie(client, mock_download_dir, monkeypatch):
    root = mock_download_dir / "ties"
    root.mkdir()
    monkeypatch.setattr(config, "DOWNLOAD_DIR", root)
    monkeypatch.setattr("bookmarks.time", SimpleNamespace(time=lambda: 1000.75))
    for name in ("Alpha", "Zulu"):
        folder = root / name
        folder.mkdir()
        for episode in (1, 2, 3):
            (folder / f"{name}.S01E{episode:02}.mkv").write_bytes(b"episode")
    alpha = [str(root / "Alpha" / f"Alpha.S01E0{episode}.mkv") for episode in (1, 2, 3)]
    for path, position, following in ((alpha[1], 10, 1), (alpha[0], 10, 0), (alpha[1], 10, 1), (alpha[1], 90, 2)):
        watch(client, path, position)
        assert going_on(client) == [("Alpha", alpha[following])]


def test_specials_come_after_the_seasons(client, mock_download_dir, monkeypatch):
    root = mock_download_dir / "specials"
    show = root / "Show"
    show.mkdir(parents=True)
    monkeypatch.setattr(config, "DOWNLOAD_DIR", root)
    for name in ("Show.S00E01.mkv", "Show.S01E01.mkv", "Show.S02E01.mkv"):
        (show / name).write_bytes(b"episode")
    files = client.get("/api/catalog").json()["titles"][0]["files"]
    assert [file["season"] for file in files] == [1, 2, 0]


@pytest.fixture
def watch_dir(mock_download_dir, monkeypatch):
    """A show with an extra, a loose movie with a sidecar, a torrent still downloading, and an unseen film."""
    root = mock_download_dir / "watch"
    root.mkdir()
    monkeypatch.setattr(config, "DOWNLOAD_DIR", root)
    now = [1000.25]
    monkeypatch.setattr("bookmarks.time", SimpleNamespace(time=lambda: now[0]))
    show = root / "Show.S01"
    show.mkdir()
    for name in ("Show.S01E01.mkv", "Show.S01E02.mkv", "Extras.mkv"):
        (show / name).write_bytes(b"episode")
    (root / "Movie.2020.mkv").write_bytes(b"movie")
    (root / "Movie.2020.en.srt").write_bytes(b"subtitle")
    downloading = root / "Busy.S01"
    downloading.mkdir()
    (downloading / "Busy.S01E01.mkv").write_bytes(b"episode")
    (root / "Busy.S01.aria2").touch()
    (root / "Unseen.2021.mkv").write_bytes(b"movie")
    for index, name in enumerate(("Show.S01", "Movie.2020.mkv", "Busy.S01", "Unseen.2021.mkv")):
        for path in [root / name, *(root / name).rglob("*")]:
            os.utime(path, (500 + index, 500 + index))
    return SimpleNamespace(root=root, now=now, show=show)


def finish(client, path, duration=100):
    watch(client, path, duration, duration)


def ids(titles):
    return [title["id"] for title in titles]


def on_disk(catalog):
    return [title["id"] for title in catalog["titles"] if title["files"]]


def standing(catalog, person="test phone"):
    """How far a person is with the titles that are theirs, latest first."""
    stands = {
        title["id"]: stand for title in catalog["titles"] for stand in title["people"] if stand["person"] == person
    }
    latest = sorted((id for id in stands if stands[id]["state"]), key=lambda id: -stands[id]["since"])
    return {state: [id for id in latest if stands[id]["state"] == state] for state in ("want", "watching", "watched")}


def mine(catalog, title_id):
    return titled(catalog, title_id)["people"][0]


def titled(catalog, title_id):
    return next(title for title in catalog["titles"] if title["id"] == title_id)


def test_a_title_from_wanted_to_watched(client, watch_dir):
    library = ["Busy.S01", "Unseen.2021.mkv", "Movie.2020.mkv", "Show.S01"]
    episode1, episode2 = watch_dir.show / "Show.S01E01.mkv", watch_dir.show / "Show.S01E02.mkv"
    response = client.post("/api/bookmark", json={"id": "Unseen.2021.mkv"})
    assert response.status_code == 200
    assert standing(response.json()) == {"want": ["Unseen.2021.mkv"], "watching": [], "watched": []}
    # Playing a title makes it one's own.
    finish(client, episode1)
    watch(client, episode2)
    catalog = client.get("/api/catalog").json()
    assert ids(catalog["titles"]) == library
    assert standing(catalog) == {"want": ["Unseen.2021.mkv"], "watching": ["Show.S01"], "watched": []}
    assert mine(catalog, "Show.S01")["next"] == str(episode2)

    # The extra does not hold the show back.
    watch_dir.now[0] = 2000.75
    finish(client, episode2)
    watch_dir.now[0] = 1500.5
    finish(client, watch_dir.root / "Movie.2020.mkv")
    catalog = client.get("/api/catalog").json()
    assert standing(catalog) == {
        "want": ["Unseen.2021.mkv"],
        "watching": [],
        "watched": ["Show.S01", "Movie.2020.mkv"],
    }
    assert [mine(catalog, title_id)["since"] for title_id in library] == [None, 1000, 1500, 2000]
    # Watched, it starts over from the first episode.
    assert mine(catalog, "Show.S01")["next"] == str(episode1)

    # A bookmark taken out takes the places it kept with it.
    response = client.request("DELETE", "/api/bookmark", json={"id": "Show.S01"})
    assert standing(response.json())["watched"] == ["Movie.2020.mkv"]
    assert mine(response.json(), "Show.S01")["state"] is None and mark(client, episode1) is None
    assert standing(client.post("/api/bookmark", json={"id": "Show.S01"}).json())["want"][0] == "Show.S01"


def test_mark_watched_and_unwatched(client, watch_dir):
    watch(client, watch_dir.show / "Show.S01E01.mkv", 10, 1320)
    response = client.post("/api/catalog/watched", json={"id": "Show.S01"})
    assert response.status_code == 200
    catalog = response.json()
    assert catalog == client.get("/api/catalog").json()
    progress = {
        Path(file["path"]).name: file["progress"]["test phone"] for file in titled(catalog, "Show.S01")["files"]
    }
    assert progress["Show.S01E01.mkv"]["position"] == progress["Show.S01E01.mkv"]["duration"] == 1320
    assert all(record["finished"] for record in progress.values())
    assert standing(catalog) == {"want": [], "watching": [], "watched": ["Show.S01"]}

    response = client.request("DELETE", "/api/catalog/watched", json={"id": "Show.S01"})
    assert response.status_code == 200
    assert all(file["progress"] == {} for file in titled(response.json(), "Show.S01")["files"])
    assert standing(response.json()) == {"want": ["Show.S01"], "watching": [], "watched": []}


def test_going_on_from_an_episode(client, show_dir):
    show = show_dir("Show", "Show.S01E01.mkv", "Show.S01E02.mkv", "Show.S02E01.mkv", "Show.S02E02.mkv", "Extras.mkv")
    first, second, third, fourth, extras = (
        show / name
        for name in ("Show.S01E01.mkv", "Show.S01E02.mkv", "Show.S02E01.mkv", "Show.S02E02.mkv", "Extras.mkv")
    )
    watch(client, first, 10, 1320)
    watch(client, fourth, 20, 1320)

    def place(path):
        response = client.post("/api/catalog/place", json={"path": str(path)})
        assert response.status_code == 200
        [title] = response.json()["titles"]
        marks = [file["progress"].get("test phone") for file in title["files"]]
        return title["people"][0]["state"], title["people"][0]["next"], [mark and mark["finished"] for mark in marks]

    assert place(third) == ("watching", str(third), [True, True, None, None, None])
    assert mark(client, first)["duration"] == 1320
    # Back again: what was watched after it no longer is.
    assert place(second) == ("watching", str(second), [True, None, None, None, None])
    assert place(first) == ("want", str(first), [None] * 5)
    for path, status in ((extras, 404), (show / "Missing.mkv", 404), ("/etc/passwd", 403)):
        assert client.post("/api/catalog/place", json={"path": str(path)}).status_code == status


def test_a_file_shows_how_much_of_it_has_arrived(client, watch_dir, monkeypatch):
    busy = watch_dir.root / "Busy.S01"
    whole, coming = busy / "Busy.S01E01.mkv", busy / "Busy.S01E02.mkv"
    coming.write_bytes(b"holes")
    probed = []
    monkeypatch.setattr("media.probe", lambda path, timeout: probed.append(path.name))

    def busy_title():
        catalog = client.get("/api/catalog").json()
        # What is arriving goes first, whatever its files' dates.
        assert catalog["titles"][0]["id"] == "Busy.S01"
        return catalog["titles"][0]

    # Without word from aria2, its control file beside the folder says that these are not whole.
    assert [file["download"] for file in busy_title()["files"]] == [0, 0]
    monkeypatch.setattr("library.arriving", {str(whole): 1.0, str(coming): 0.4})
    assert [file["download"] for file in busy_title()["files"]] == [None, 0.4]
    catch_up()
    assert sorted(probed) == ["Busy.S01E01.mkv", "Extras.mkv", "Movie.2020.mkv", "Show.S01E01.mkv"] + [
        "Show.S01E02.mkv",
        "Unseen.2021.mkv",
    ]
    client.post("/api/bookmark", json={"id": "Busy.S01"})
    assert busy_title()["people"][0]["next"] == str(whole)
    # The next episode is not passed over because it is still on its way.
    finish(client, whole)
    assert (busy_title()["people"][0]["state"], busy_title()["people"][0]["next"]) == ("watching", None)
    assert client.post("/api/play", json={"path": str(coming)}).json() == {"detail": "Still downloading"}

    monkeypatch.setattr("library.arriving", {})
    (watch_dir.root / "Busy.S01.aria2").unlink()
    assert busy_title()["people"][0]["next"] == str(coming)
    # A single file has its control file beside itself.
    Path(f"{coming}.aria2").touch()
    assert [file["download"] for file in busy_title()["files"]] == [None, 0]


def coming(monkeypatch, *paths):
    """aria2 is still to bring these files of 1000 bytes. Nothing of them is on the disk."""
    monkeypatch.setattr("library.arriving", {str(path): 0.0 for path in paths})
    monkeypatch.setattr("library.sizes", {str(path): 1000 for path in paths})


def test_a_title_that_is_only_named_is_one_like_the_others(client, watch_dir, monkeypatch):
    episodes = [str(watch_dir.root / "New.S01" / f"New.S01E0{number}.mkv") for number in (1, 2)]
    coming(monkeypatch, *episodes)
    catalog = client.post("/api/bookmark", json={"id": "New.S01"}).json()
    # What is arriving goes first, by its name.
    assert ids(catalog["titles"]) == ["Busy.S01", "New.S01", "Unseen.2021.mkv", "Movie.2020.mkv", "Show.S01"]
    assert mine(catalog, "New.S01") == {"person": "test phone", "state": "want", "since": 1000, "next": None}
    catalog = client.post("/api/catalog/watched", json={"id": "New.S01"}).json()
    assert [file["progress"]["test phone"]["finished"] for file in titled(catalog, "New.S01")["files"]] == [True, True]
    assert mine(catalog, "New.S01")["state"] == "watched"
    catalog = client.request("DELETE", "/api/catalog/watched", json={"id": "New.S01"}).json()
    assert mine(catalog, "New.S01")["state"] == "want"
    catalog = client.request("DELETE", "/api/bookmark", json={"id": "New.S01"}).json()
    assert mine(catalog, "New.S01")["state"] is None


def test_the_size_of_a_file_on_its_way_is_what_aria2_says_or_else_the_disk(client, show_dir, monkeypatch):
    show = show_dir("Show.S01", "Show.S01E01.mkv", "Show.S01E02.mkv")
    names = [show / f"Show.S01E0{number}.mkv" for number in (1, 2, 3)]
    monkeypatch.setattr("library.arriving", {str(path): 0.1 for path in names})
    monkeypatch.setattr("library.sizes", {str(names[0]): 1000})
    assert [file["size"] for file in only_title(client)["files"]] == [1000, len(b"episode"), 0]


def test_a_subtitle_is_not_taken_for_that_of_another_video_while_its_own_is_to_come(client, show_dir, monkeypatch):
    show = show_dir("Show", "Show.S1E1.mkv")
    for path in ("Show.S1E10.en.srt", "Subs/2_English.srt"):
        (show / path).parent.mkdir(exist_ok=True)
        (show / path).touch()

    def labels():
        return [[subtitle["label"] for subtitle in file["subtitles"]] for file in only_title(client)["files"]]

    coming(monkeypatch, show / "Show.S1E10.mkv")
    assert labels() == [[], ["en"]]
    coming(monkeypatch)
    assert labels() == [["0.en", "English"]]


def test_where_a_files_chinese_is_from_is_asked_last(client, show_dir, monkeypatch):
    show = show_dir("Show.S01", "Show.S01E01.mkv", "Show.S01E02.mkv", "Extras.mkv")
    first, second = show / "Show.S01E01.mkv", show / "Show.S01E02.mkv"
    (show / "Show.S01E01.zh.srt").touch()
    monkeypatch.setattr(config, "TMDB_TOKEN", "")
    monkeypatch.setattr("media.probe", lambda path, timeout: media_of(10.0))
    monkeypatch.setattr("library.arriving", {str(second): 0.5, str(show / "Show.S01E03.mkv"): 0.0})
    catch_up()
    known, read, asked = {"what": "is known"}, [], []
    answer = {"source": "supplied", "by": None, "path": str(show / "Show.S01E01.zh.srt"), "error": None}

    def of(file, records):
        assert records is known
        asked.append({key: value for key, value in file.items() if key != "progress"})
        return answer

    monkeypatch.setattr("chinese.records", lambda: read.append(True) or known)
    monkeypatch.setattr("chinese.of", of)
    files = only_title(client)["files"]
    assert [(file["name"], file["chinese"]) for file in files] == [
        ("Show.S01E01.mkv", answer),
        ("Show.S01E02.mkv", None),
        ("Show.S01E03.mkv", None),
        ("Extras.mkv", None),
    ]
    # Once for all of them, and with all there is to say about the file.
    assert len(read) == 1 and len(asked) == 1
    assert asked[0] | {"chinese": answer, "progress": {}} == files[0]
    assert asked[0]["path"] == str(first) and asked[0]["media"] == media_of(10.0) and asked[0]["subtitles"]
    assert library.scan_title("Show.S01")["files"] == files and len(read) == 2


def test_a_new_subtitle_leaves_a_title_where_it_stands(client, watch_dir):
    before = [(title["id"], title["added"]) for title in client.get("/api/catalog").json()["titles"]]
    (watch_dir.show / "Show.S01E01.en.srt").write_bytes(b"subtitle")
    assert [(title["id"], title["added"]) for title in client.get("/api/catalog").json()["titles"]] == before


def test_a_title_that_goes_while_it_is_read_is_left_out(client, watch_dir, monkeypatch):
    stat = Path.stat

    def vanishing(path, **options):
        if path.name == "Show.S01E02.mkv" and not options:
            raise FileNotFoundError(path)
        return stat(path, **options)

    monkeypatch.setattr(Path, "is_file", lambda path: path.suffix in (".mkv", ".srt"))
    monkeypatch.setattr(Path, "stat", vanishing)
    response = client.get("/api/catalog")
    assert response.status_code == 200
    assert ids(response.json()["titles"]) == ["Busy.S01", "Unseen.2021.mkv", "Movie.2020.mkv"]


@pytest.mark.parametrize(
    ("names", "lengths", "extras"),
    [
        (("Film.mkv", "Making.Of.mkv"), (97, 12), [False, True]),
        (("Film.CD1.mkv", "Film.CD2.mkv"), (61, 58), [False, False]),
    ],
)
def test_a_featurette_is_no_part_of_the_film(client, show_dir, monkeypatch, names, lengths, extras):
    film = show_dir("Film.2020", *names)
    monkeypatch.setattr(config, "TMDB_TOKEN", "")
    for name, length in zip(names, lengths, strict=True):
        (film / name).write_bytes(b"0" * length)

    def told():
        title = only_title(client)
        assert [file["extra"] for file in title["files"]] == extras
        return title["people"][0]["state"], title["people"][0]["next"]

    finish(client, film / names[0])
    expected = ("watched", str(film / names[0])) if extras[1] else ("watching", str(film / names[1]))
    # By their sizes, then by what ffprobe says; the smaller file could be the longer one.
    assert told() == expected
    for name in names:
        (film / name).write_bytes(b"0")
    monkeypatch.setattr("media.probe", lambda path, timeout: media_of(60.0 * lengths[names.index(path.name)]))
    catch_up()
    assert told() == expected


def test_subtitles_in_a_folder_beside_the_video(client, show_dir):
    show = show_dir("Show.S01", "Show.S01E01.mp4", "Show.S01E02.mp4")
    for path in (
        "Show.S01E01.zh.srt",
        "Subs/Show.S01E01/2_English.srt",
        "Subs/Show.S01E01/3_English.srt",
        "Subs/Show.S01E01/10_French.srt",
        "Subs/Show.S01E01/cover.jpg",
        "Subs/Show.S01E02/2_English.srt",
        "Subs/Show.S01E02.de.srt",
        "Subs/unrelated.srt",
    ):
        (show / path).parent.mkdir(parents=True, exist_ok=True)
        (show / path).write_text(path)
    files = only_title(client)["files"]
    assert [[subtitle["label"] for subtitle in file["subtitles"]] for file in files] == [
        ["zh", "English", "English 2", "French"],
        ["de", "English"],
    ]
    served = client.get("/api/file", params={"path": files[0]["subtitles"][2]["path"]})
    assert served.status_code == 200 and served.text == "Subs/Show.S01E01/3_English.srt"


def test_a_films_subtitles_need_not_carry_its_name(client, show_dir):
    film = show_dir("Film.2020", "Film.2020.1080p.mkv")
    (film / "Subtitles").mkdir()
    (film / "Subtitles" / "2_English.srt").touch()
    assert [subtitle["label"] for subtitle in only_title(client)["files"][0]["subtitles"]] == ["English"]


def test_the_catalog_travels_compressed(client, catalog_dir):
    response = client.get("/api/catalog", headers={"Accept-Encoding": "gzip"})
    assert response.headers["content-encoding"] == "gzip" and len(response.json()["titles"]) == 7
    video = catalog_dir / OFFICE / NAMES[5][0]
    video.write_bytes(b"0" * 4096)
    part = client.get(
        "/api/file", params={"path": str(video)}, headers={"Accept-Encoding": "gzip", "Range": "bytes=0-2047"}
    )
    assert part.status_code == 206 and "content-encoding" not in part.headers and len(part.content) == 2048


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/catalog/watched"),
        ("DELETE", "/api/catalog/watched"),
        ("POST", "/api/bookmark"),
        ("DELETE", "/api/bookmark"),
    ],
)
def test_unknown_titles_are_not_found(client, watch_dir, method, path):
    for title_id in ("Missing", "../watch", ""):
        assert client.request(method, path, json={"id": title_id}).status_code == 404


def delete(client, title_id):
    return client.request("DELETE", "/api/catalog/title", json={"id": title_id})


def test_deleting_a_watched_title_keeps_it_among_the_watched(client, watch_dir):
    assert client.post("/api/catalog/watched", json={"id": "Show.S01"}).status_code == 200
    watch_dir.now[0] = 1500.25
    finish(client, watch_dir.root / "Movie.2020.mkv")
    client.post(
        "/api/subtitle-choice", json={"path": str(watch_dir.root / "Movie.2020.mkv"), "subtitle": {"kind": "off"}}
    )
    for title_id in ("Show.S01", "Movie.2020.mkv", "Unseen.2021.mkv"):
        response = delete(client, title_id)
        assert response.status_code == 200
        assert response.json() == client.get("/api/catalog").json()
    assert not watch_dir.show.exists()
    assert not (watch_dir.root / "Movie.2020.mkv").exists() and not (watch_dir.root / "Movie.2020.en.srt").exists()
    assert not (watch_dir.root / "Unseen.2021.mkv").exists()
    assert (watch_dir.root / "Busy.S01" / "Busy.S01E01.mkv").is_file()
    with sqlite3.connect(config.DATA_DIR / "library.db") as db:
        assert db.execute("SELECT COUNT(*) FROM progress").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM subtitle_choices").fetchone()[0] == 0
        assert db.execute("SELECT * FROM watched ORDER BY title_id").fetchall() == [
            ("test phone", "Movie.2020.mkv", "movie", 501, 1500),
            ("test phone", "Show.S01", "show", 500, 1000),
        ]

    catalog = client.get("/api/catalog").json()
    assert on_disk(catalog) == ["Busy.S01"]
    assert standing(catalog) == {"want": [], "watching": [], "watched": ["Movie.2020.mkv", "Show.S01"]}
    shelved = titled(catalog, "Show.S01")
    assert (shelved["title"], shelved["kind"], shelved["added"], shelved["files"]) == ("Show", "show", 500, [])
    assert mine(catalog, "Show.S01") == {"person": "test phone", "state": "watched", "since": 1000, "next": None}
    for method in ("POST", "DELETE"):
        assert client.request(method, "/api/catalog/watched", json={"id": "Show.S01"}).status_code == 404
    for title_id in ("Show.S01", "Missing", "../watch", ""):
        assert delete(client, title_id).status_code == 404

    # A title downloaded again under the same name is one to watch again.
    watch_dir.show.mkdir()
    (watch_dir.show / "Show.S01E01.mkv").write_bytes(b"episode")
    catalog = client.get("/api/catalog").json()
    assert on_disk(catalog) == ["Busy.S01", "Show.S01"]
    assert standing(catalog) == {"want": ["Show.S01"], "watching": [], "watched": ["Movie.2020.mkv"]}

    # One whose files are gone leaves for good with the last bookmark.
    catalog = client.request("DELETE", "/api/bookmark", json={"id": "Movie.2020.mkv"}).json()
    assert "Movie.2020.mkv" not in ids(catalog["titles"])


def delete_file(client, path):
    return client.request("DELETE", "/api/catalog/file", json={"path": str(path)})


def rows(table):
    with sqlite3.connect(config.DATA_DIR / "library.db") as db:
        return db.execute(f"SELECT path FROM {table}").fetchall()


def test_an_episode_goes_with_its_subtitles_and_records(client, show_dir):
    show = show_dir("Show", "Show.S1E1.mkv", "Show.S1E10.mkv")
    first, tenth = show / "Show.S1E1.mkv", show / "Show.S1E10.mkv"
    for path in ("Show.S1E1.en.srt", "Show.S1E10.en.srt", "Subs/Show.S1E1/2_English.srt"):
        (show / path).parent.mkdir(parents=True, exist_ok=True)
        (show / path).touch()
    for path in (first, tenth):
        watch(client, path)
        client.post("/api/subtitle-choice", json={"path": str(path), "subtitle": {"kind": "off"}})
    catch_up()
    [title] = delete_file(client, first).json()["titles"]
    assert [file["name"] for file in title["files"]] == ["Show.S1E10.mkv"]
    assert sorted(path.name for path in show.rglob("*")) == ["Show.S1E10.en.srt", "Show.S1E10.mkv"]
    for table in ("progress", "subtitle_choices", "media"):
        assert rows(table) == [(str(tenth),)]
    for path, status in ((first, 404), (show / "Show.S1E10.en.srt", 404), ("/etc/passwd", 403)):
        assert delete_file(client, path).status_code == status


def test_a_subtitle_goes_and_nobody_has_chosen_it(client, show_dir):
    show = show_dir("Show.S01", "Show.S01E01.mkv", "Show.S01E02.mkv")
    first, second = show / "Show.S01E01.mkv", show / "Show.S01E02.mkv"
    for path in ("Show.S01E01.en.srt", "Show.S01E02.en.srt", "Show.S01E02.zh.srt", "Subs/Show.S01E02/2_German.srt"):
        (show / path).parent.mkdir(parents=True, exist_ok=True)
        (show / path).touch()

    def delete_subtitle(path):
        return client.request("DELETE", "/api/catalog/subtitle", json={"path": str(path)})

    english = {"kind": "sidecar", "label": "en", "name": "Show.S01E01.en.srt"}
    chinese = {"kind": "sidecar", "label": "zh", "name": "Show.S01E02.zh.srt"}
    for path, subtitle in ((first, english), (second, chinese)):
        client.post("/api/subtitle-choice", json={"path": str(path), "subtitle": subtitle})
    for name, labels in (("Show.S01E02.zh.srt", ["en", "German"]), ("Subs/Show.S01E02/2_German.srt", ["en"])):
        response = delete_subtitle(show / name)
        assert response.status_code == 200 and response.json() == client.get("/api/catalog").json()
        [title] = response.json()["titles"]
        assert [[subtitle["label"] for subtitle in file["subtitles"]] for file in title["files"]] == [["en"], labels]
    assert sorted(path.name for path in show.iterdir()) == [
        "Show.S01E01.en.srt", "Show.S01E01.mkv", "Show.S01E02.en.srt", "Show.S01E02.mkv",
    ]  # fmt: skip
    # Its episode goes by what was chosen in the other one again.
    chosen = client.get("/api/subtitle-choice", params={"path": str(second)}).json()["subtitle"]
    assert chosen == english
    (show / "folder.srt").mkdir()
    for path, status in ((second, 404), (show / "missing.srt", 404), (show / "folder.srt", 404), ("/etc/passwd", 403)):
        assert delete_subtitle(path).status_code == status
    assert second.is_file()


def test_a_subtitle_that_goes_is_refused_before_the_catalog_is_read_again(client, show_dir, monkeypatch):
    subtitle = show_dir("Film.2020", "Film.2020.mkv") / "Film.2020.zh.srt"
    subtitle.touch()
    refused = []
    monkeypatch.setattr("chinese.refuse", refused.append)
    monkeypatch.setattr("chinese.of", lambda file, records: {"source": None if refused else "fansub"})
    assert only_title(client)["files"][0]["chinese"] == {"source": "fansub"}
    response = client.request("DELETE", "/api/catalog/subtitle", json={"path": str(subtitle)})
    assert refused == [subtitle] and not subtitle.exists()
    assert response.json()["titles"][0]["files"][0]["chinese"] == {"source": None}


def test_the_chinese_of_what_goes_is_forgotten(client, show_dir, monkeypatch):
    show = show_dir("Show.S01", *(f"Show.S01E0{number}.mkv" for number in range(1, 6)))
    episodes = [str(show / f"Show.S01E0{number}.mkv") for number in range(1, 6)]
    forgotten = []
    monkeypatch.setattr("chinese.forget", lambda videos: forgotten.append(sorted(videos)))
    assert delete_file(client, episodes[0]).status_code == 200
    library.delete_download({Path(episodes[1]), Path(episodes[2]), show / "info.nfo"})
    assert delete(client, "Show.S01").status_code == 200
    assert forgotten == [episodes[:1], episodes[1:3], episodes[3:]]


def test_a_file_that_is_the_whole_title_takes_it_along(client, show_dir):
    folder = show_dir("Film (2020)", "Film.2020.mkv")
    for name in ("Film.2020.en.srt", "RARBG.txt", "Sample.mkv"):
        (folder / name).touch()
    finish(client, folder / "Film.2020.mkv")
    catalog = delete_file(client, folder / "Film.2020.mkv").json()
    assert not folder.exists()
    assert standing(catalog)["watched"] == ["Film (2020)"] and on_disk(catalog) == []


def test_a_failed_delete_leaves_the_title_on_disk(client, watch_dir, monkeypatch):
    finish(client, watch_dir.root / "Movie.2020.mkv")
    unlink = Path.unlink

    def failing(path, *args, **kwargs):
        if path.name == "Movie.2020.mkv":
            raise PermissionError("read-only")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing)
    response = delete(client, "Movie.2020.mkv")
    assert (response.status_code, response.json()["detail"]) == (500, "The files could not be deleted")
    assert (watch_dir.root / "Movie.2020.mkv").is_file()
    catalog = client.get("/api/catalog").json()
    assert standing(catalog)["watched"] == ["Movie.2020.mkv"]
    movie = titled(catalog, "Movie.2020.mkv")
    assert len(movie["files"]) == 1 and movie["files"][0]["progress"]["test phone"]["finished"]


def test_a_title_that_is_gone_keeps_its_match_and_art(client, wrong_match, httpx_mock):
    finish(client, wrong_match.path)
    assert delete(client, wrong_match.id).status_code == 200
    assert not wrong_match.path.exists()
    catalog = client.get("/api/catalog").json()
    assert on_disk(catalog) == [] and standing(catalog)["watched"] == [wrong_match.id]
    shelved = titled(catalog, wrong_match.id)
    assert (shelved["id"], shelved["tmdbId"], shelved["title"], shelved["poster"]) == (
        wrong_match.id,
        42,
        "Wrong Film",
        True,
    )
    poster = client.get("/api/art", params={"id": wrong_match.id, "kind": "poster"})
    assert poster.status_code == 200 and poster.content == b"wrong poster"
    response = client.request("DELETE", "/api/catalog/match", json={"id": wrong_match.id})
    assert response.status_code == 200
    shelved = titled(response.json(), wrong_match.id)
    assert (shelved["tmdbId"], shelved["files"]) == (42, [])


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize(
    ("name", "status"), [("/etc/passwd", 403), ("missing.mkv", 404), ("not-a-video.txt", 404), ("Movies", 404)]
)
def test_progress_requires_existing_library_video(client, mock_download_dir, method, name, status):
    path = name if name.startswith("/") else str(mock_download_dir / name)
    if method == "GET":
        response = client.get("/api/progress", params={"path": path})
    else:
        body = {"path": path, "position": 10, "duration": 100, "sitting": "one"}
        response = client.post("/api/progress", json=body)
    assert response.status_code == status


@pytest.mark.parametrize(("position", "duration"), [(-1, 100), (1, -100), ("NaN", 100), (1, "Infinity")])
def test_progress_requires_finite_nonnegative_seconds(client, mock_download_dir, position, duration):
    response = client.post(
        "/api/progress",
        json={
            "path": str(mock_download_dir / "tv.mp4"),
            "position": position,
            "duration": duration,
            "sitting": "one",
        },
    )
    assert response.status_code == 422


def test_data_dir_is_read_at_call_time(client, mock_download_dir, monkeypatch, tmp_path):
    path = str(mock_download_dir / "tv.mp4")
    watch(client, path)
    original = config.DATA_DIR
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "another-database")
    assert mark(client, path) is None
    monkeypatch.setattr(config, "DATA_DIR", original)
    assert mark(client, path)["position"] == 10


def test_subtitle_choice_per_file_falls_back_to_the_titles_latest(client, catalog_dir, monkeypatch):
    episode = catalog_dir / OFFICE / NAMES[5][0]
    next_episode = catalog_dir / OFFICE / "The.Office.US.S02E02.1080p.BluRay.x265-RARBG.mkv"
    other_title = catalog_dir / TWIN_PEAKS / NAMES[7][0]
    clock = iter((100, 200, 300, 400))
    monkeypatch.setattr("bookmarks.time", SimpleNamespace(time=lambda: next(clock)))

    def choice(path):
        return client.get("/api/subtitle-choice", params={"path": str(path)}).json()

    def choose(path, subtitle):
        return client.post("/api/subtitle-choice", json={"path": str(path), "subtitle": subtitle})

    assert choice(episode) == {"path": str(episode), "subtitle": None}
    sidecar = {"kind": "sidecar", "label": "cn", "name": "The.Office.US.S02E01.1080p.BluRay.x265-RARBG-cn.srt"}
    assert choose(episode, sidecar).json() == {"path": str(episode), "subtitle": sidecar}
    assert choice(episode) == {"path": str(episode), "subtitle": sidecar}
    assert choice(next_episode) == {"path": str(next_episode), "subtitle": sidecar}
    assert choice(other_title)["subtitle"] is None

    assert choose(next_episode, {"kind": "off"}).status_code == 200
    assert choice(next_episode)["subtitle"] == {"kind": "off"}
    assert choice(episode)["subtitle"] == sidecar

    stream = {"kind": "stream", "index": 3, "language": "eng"}
    assert choose(other_title, stream).json()["subtitle"] == stream
    assert choose(episode, {"kind": "stream", "index": 2, "language": None}).json()["subtitle"] == {
        "kind": "stream",
        "index": 2,
    }
    assert choice(other_title)["subtitle"] == stream


@pytest.mark.parametrize(
    "subtitle",
    [{"kind": "embedded", "index": 1}, {"kind": "stream", "index": -1}, {"kind": "sidecar"}, None],
)
def test_subtitle_choice_rejects_unknown_shapes(client, mock_download_dir, subtitle):
    path = str(mock_download_dir / "tv.mp4")
    assert client.post("/api/subtitle-choice", json={"path": path, "subtitle": subtitle}).status_code == 422


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize(("name", "status"), [("/etc/passwd", 403), ("missing.mkv", 404), ("not-a-video.txt", 404)])
def test_subtitle_choice_requires_existing_library_video(client, mock_download_dir, method, name, status):
    path = name if name.startswith("/") else str(mock_download_dir / name)
    if method == "GET":
        response = client.get("/api/subtitle-choice", params={"path": path})
    else:
        response = client.post("/api/subtitle-choice", json={"path": path, "subtitle": {"kind": "off"}})
    assert response.status_code == status


def test_movie_file_order_and_multi_season_order(client, mock_download_dir, monkeypatch):
    root = mock_download_dir / "ordering"
    root.mkdir()
    monkeypatch.setattr(config, "DOWNLOAD_DIR", root)
    for directory, names in (
        ("Movie", ("Zeta.mkv", "Alpha.mp4", "Middle.mkv")),
        ("Show", ("Show.S02E01.mkv", "Extra.Zeta.mkv", "Show.S01E10.mkv", "Show.S01E02.mkv", "Extra.Alpha.mkv")),
    ):
        folder = root / directory
        folder.mkdir()
        for name in names:
            (folder / name).write_bytes(b"video")
    titles = {title["id"]: title for title in client.get("/api/catalog").json()["titles"]}
    assert [file["name"] for file in titles["Movie"]["files"]] == ["Alpha.mp4", "Middle.mkv", "Zeta.mkv"]
    assert [file["name"] for file in titles["Show"]["files"]] == [
        "Show.S01E02.mkv",
        "Show.S01E10.mkv",
        "Show.S02E01.mkv",
        "Extra.Alpha.mkv",
        "Extra.Zeta.mkv",
    ]


def test_catalog_does_not_follow_symlinks_outside_root(client, mock_download_dir, monkeypatch):
    root = mock_download_dir / "safe"
    root.mkdir()
    monkeypatch.setattr(config, "DOWNLOAD_DIR", root)
    (root / "outside.mp4").symlink_to(mock_download_dir / "tv.mp4")
    (root / "outside-folder").symlink_to(mock_download_dir / "Movies", target_is_directory=True)
    inside = root / "Movie"
    inside.mkdir()
    (inside / "movie.mkv").write_bytes(b"video")
    (inside / "movie.en.srt").symlink_to(mock_download_dir / "not-a-video.txt")
    (inside / "escaped.mkv").symlink_to(mock_download_dir / "tv.mp4")
    titles = client.get("/api/catalog").json()["titles"]
    assert len(titles) == 1
    assert titles[0]["id"] == "Movie"
    assert [file["name"] for file in titles[0]["files"]] == ["movie.mkv"]
    assert titles[0]["files"][0]["subtitles"] == []


SHOW_SEARCH = "https://api.themoviedb.org/3/search/tv?query=Show&language=en-US"


def season_url(number, tmdb_id=42):
    return f"https://api.themoviedb.org/3/tv/{tmdb_id}/season/{number}?language=en-US&append_to_response=credits"


def show_details(tmdb_id=42):
    return re.compile(rf"https://api.themoviedb.org/3/tv/{tmdb_id}\?")


@pytest.fixture
def show_dir(mock_download_dir, monkeypatch):
    """Makes shows out of the names of their files."""
    root = mock_download_dir / "shows"
    root.mkdir()
    monkeypatch.setattr(config, "DOWNLOAD_DIR", root)
    monkeypatch.setattr(config, "TMDB_TOKEN", "test-token")

    def make(entry, *names):
        (root / entry).mkdir()
        for name in names:
            (root / entry / name).write_bytes(b"episode")
        return root / entry

    return make


@pytest.mark.parametrize("empty", [True, False])
def test_seasons_are_retried_then_cached(client, show_dir, httpx_mock, empty):
    show_dir("Show", "Show.S01E01.mkv", "Show.S02E01.mkv")
    httpx_mock.add_response(url=SHOW_SEARCH, json={"results": [{"id": 42, "name": "Matched Show"}]})
    httpx_mock.add_response(url=show_details(), json={}, is_reusable=True)
    httpx_mock.add_response(url=season_url(1), status_code=503)
    catch_up()
    assert only_title(client)["title"] == "Matched Show"
    assert [file["episodeTitle"] for file in only_title(client)["files"]] == [None, None]
    httpx_mock.add_response(
        url=season_url(1), json={"episodes": [] if empty else [{"episode_number": 1, "name": "Pilot"}]}
    )
    httpx_mock.add_response(url=season_url(2), json={"episodes": [{"episode_number": 1, "name": "Season two"}]})
    catch_up()
    assert [file["episodeTitle"] for file in only_title(client)["files"]] == [None if empty else "Pilot", "Season two"]
    count = len(httpx_mock.get_requests())
    catch_up()
    assert len(httpx_mock.get_requests()) == count


def test_a_season_on_the_air_is_asked_for_once_a_day(client, show_dir, httpx_mock, monkeypatch):
    show_dir("Show.S01", "Show.S01E01.mkv", "Show.S01E02.mkv")
    clock = SimpleNamespace(now=time.time())
    monkeypatch.setattr("library.time", SimpleNamespace(**vars(time) | {"time": lambda: clock.now}))

    def date(days_ago):
        return time.strftime("%Y-%m-%d", time.gmtime(clock.now - days_ago * 86400))

    def episode(number, aired, **known):
        return {"episode_number": number, "name": f"Episode {number}", "air_date": aired} | known

    def asked(hours, *answers):
        """How many requests a round this much later makes."""
        for answer in answers:
            httpx_mock.add_response(url=season_url(1), json={"episodes": answer})
        count, revision = len(httpx_mock.get_requests()), events.revision
        clock.now += hours * 3600
        catch_up()
        return len(httpx_mock.get_requests()) - count, events.revision - revision

    known = {"overview": "Told", "runtime": 50}
    httpx_mock.add_response(url=SHOW_SEARCH, json={"results": [{"id": 42, "name": "Show"}]})
    httpx_mock.add_response(url=show_details(), json={}, is_reusable=True)
    httpx_mock.add_response(
        url=re.compile(r"https://image.tmdb.org/t/p/w1280/\w+.jpg"), content=b"still", is_reusable=True
    )
    first = episode(1, date(9), still_path="/first.jpg", **known)
    # The search, the details, the season and the first still.
    assert asked(0, [first]) == (4, 1)
    assert asked(23) == (0, 0)
    # A day later the details and the season again; nothing is new, so nobody has to read the catalog.
    assert asked(2, [first]) == (2, 0)
    aired = date(0)
    assert asked(25, [first, episode(2, aired)]) == (2, 1)
    assert [file["episodeTitle"] for file in only_title(client)["files"]] == ["Episode 1", "Episode 2"]
    second = episode(2, aired, still_path="/second.jpg", **known) | {"name": "The Heist"}
    assert asked(25, [first, second]) == (3, 1)
    files = only_title(client)["files"]
    assert files[1]["episodeTitle"] == "The Heist" and files[1]["still"] is True
    assert asked(25) == (0, 0)


def test_an_old_season_that_lacks_something_is_left_alone(client, show_dir, httpx_mock):
    show_dir("Show.S01", "Show.S01E01.mkv")
    httpx_mock.add_response(url=SHOW_SEARCH, json={"results": [{"id": 42, "name": "Show"}]})
    httpx_mock.add_response(url=show_details(), json={})
    httpx_mock.add_response(
        url=season_url(1), json={"episodes": [{"episode_number": 1, "name": "Pilot", "air_date": "1961-01-01"}]}
    )
    catch_up()
    with database() as db:
        db.execute("UPDATE seasons SET fetched = 1")
    catch_up()
    assert len(httpx_mock.get_requests()) == 3


def test_a_season_wears_its_own_cover_overview_year_and_cast(client, show_dir, httpx_mock):
    show_dir("Show.S01", "Show.S01E01.mkv")
    show_dir("Show.S04", "Show.S04E01.mkv")
    # One name holds several seasons, so it is the show itself.
    show_dir("Show.S01-S02.Complete", "Show.S01E01.mkv", "Show.S02E01.mkv", "Show.S00E01.mkv")

    def actor(person_id, name):
        return {"id": person_id, "name": name, "character": "Detective", "order": 0, "profile_path": None}

    httpx_mock.add_response(url=SHOW_SEARCH, json={"results": [{"id": 42, "name": "Show"}]}, is_reusable=True)
    httpx_mock.add_response(
        url=show_details(),
        json={
            "name": "Show",
            "first_air_date": "2014-01-12",
            "overview": "The show",
            "poster_path": "/latest.jpg",
            "backdrop_path": "/back.jpg",
            "created_by": [{"id": 1, "name": "Creator"}],
            "genres": [{"name": "Crime"}],
            "credits": {"cast": [actor(4, "Of the latest season")]},
        },
        is_reusable=True,
    )
    httpx_mock.add_response(
        url=season_url(1),
        json={
            "episodes": [],
            "air_date": "2015-06-21",
            "overview": "The first season",
            "poster_path": "/first.jpg",
            "credits": {"cast": [actor(1, "Of the first season")]},
        },
        is_reusable=True,
    )
    for number in (0, 2, 4):
        # TMDB says nothing of its own about these.
        httpx_mock.add_response(url=season_url(number), json={"episodes": [], "overview": "", "credits": {"cast": []}})
    httpx_mock.add_response(url=re.compile(r"https://image.tmdb.org/.*"), content=b"image", is_reusable=True)
    catch_up()
    catalog = client.get("/api/catalog").json()

    def dress(title_id):
        title = titled(catalog, title_id)
        return title["season"], title["year"], title["overview"], [actor["name"] for actor in title["cast"]]

    assert dress("Show.S01") == (1, 2015, "The first season", ["Of the first season"])
    assert dress("Show.S04") == (4, 2014, "The show", ["Of the latest season"])
    assert dress("Show.S01-S02.Complete") == (None, 2014, "The show", ["Of the latest season"])
    for title in catalog["titles"]:
        assert (title["title"], title["genres"], title["crew"][0]["name"]) == ("Show", ["Crime"], "Creator")
        assert title["poster"] is True and title["backdrop"] is True
    posters = [
        client.get("/api/art", params={"id": title["id"], "kind": "poster"}).content for title in catalog["titles"]
    ]
    assert posters == [b"image"] * 3
    fetched = [request.url.path for request in httpx_mock.get_requests() if request.url.host == "image.tmdb.org"]
    # Seasons of one show share the pictures they have in common.
    assert sorted(fetched) == ["/t/p/w1280/back.jpg", "/t/p/w500/first.jpg", "/t/p/w500/latest.jpg"]


def test_the_year_in_a_name_finds_the_show(client, show_dir, httpx_mock):
    show_dir("Show (2014) Season 1", "Show.S01E01.mkv")
    httpx_mock.add_response(
        url=SHOW_SEARCH + "&first_air_date_year=2014", json={"results": [{"id": 42, "name": "Of 2014"}]}
    )
    httpx_mock.add_response(url=show_details(), json={})
    httpx_mock.add_response(url=season_url(1), json={"episodes": []})
    catch_up()
    assert only_title(client)["title"] == "Of 2014"


def test_a_year_that_finds_no_show_is_left_out(client, show_dir, httpx_mock):
    show_dir("Show UK (2024) S04", "Show.S04E01.mkv")
    for query in ("Show+UK", "Show"):
        for year in ("&first_air_date_year=2024", ""):
            httpx_mock.add_response(
                url=f"https://api.themoviedb.org/3/search/tv?query={query}&language=en-US{year}", json={"results": []}
            )
    catch_up()
    assert only_title(client)["tmdbId"] is None
    catch_up()
    assert len(httpx_mock.get_requests()) == 4


def test_double_episode_takes_its_place_in_the_season(client, show_dir, httpx_mock):
    show_dir("Show.S03", "Show.S03E11.mkv", "Show.S03E12E13.mkv", "Show.S03E14.mkv", "Show.S03E15-E16.mkv")
    httpx_mock.add_response(url=SHOW_SEARCH, json={"results": [{"id": 42, "name": "Show"}]})
    httpx_mock.add_response(url=show_details(), json={})
    httpx_mock.add_response(
        url=season_url(3),
        json={
            "episodes": [
                {"episode_number": 11, "name": "Back from Vacation", "runtime": 22},
                {"episode_number": 12, "name": "Traveling Salesmen", "runtime": 22},
                {"episode_number": 13, "name": "The Return", "runtime": 22},
                {"episode_number": 14, "name": "Ben Franklin", "runtime": 22},
                {"episode_number": 15, "name": "Phyllis' Wedding", "runtime": 22},
            ]
        },
    )
    catch_up()
    files = client.get("/api/catalog").json()["titles"][0]["files"]
    assert [(file["season"], file["episode"], file["lastEpisode"]) for file in files] == [
        (3, 11, None),
        (3, 12, 13),
        (3, 14, None),
        (3, 15, 16),
    ]
    assert [file["episodeTitle"] for file in files] == [
        "Back from Vacation",
        "Traveling Salesmen / The Return",
        "Ben Franklin",
        "Phyllis' Wedding",
    ]
    # TMDB knows no sixteenth episode, so the runtime falls back to the first.
    assert [file["runtime"] for file in files] == [22, 44, 22, 22]

    for file in files[:3]:
        finish(client, file["path"])
    assert standing(client.get("/api/catalog").json())["watching"] == ["Show.S03"]
    finish(client, files[3]["path"])
    assert standing(client.get("/api/catalog").json())["watched"] == ["Show.S03"]


def test_movie_details_and_new_art(client, one_movie, httpx_mock):
    httpx_mock.add_response(
        url=re.compile(r"https://api.themoviedb.org/3/search/movie\?"),
        json={"results": [{"id": 42, "title": "Matched Film"}]},
    )
    # Deliberately reverse the array: billing order is the explicit order field.
    cast = [
        {
            "id": index,
            "name": f"Actor {index}",
            "character": f"Role {index}",
            "order": index,
            "profile_path": f"/actor{index}.jpg" if index % 2 == 0 else None,
        }
        for index in reversed(range(15))
    ]
    httpx_mock.add_response(
        url=re.compile(r"https://api.themoviedb.org/3/movie/42\?"),
        json={
            "original_language": "no",
            "runtime": 121,
            "genres": [{"id": 2, "name": "Drama"}, {"id": 1, "name": "Comedy"}],
            "release_dates": {
                "results": [
                    {"iso_3166_1": "US", "release_dates": [{"certification": "R"}]},
                    {"iso_3166_1": "GB", "release_dates": [{"certification": ""}, {"certification": "15"}]},
                ]
            },
            "credits": {
                "cast": cast,
                "crew": [
                    {"id": 700, "name": "Writer", "job": "Writer", "profile_path": "/writer.jpg"},
                    {"id": 510, "name": "Tim Burton", "job": "Director", "profile_path": "/burton.jpg"},
                    *[{"id": 510 + index, "name": f"Director {index}", "job": "Director"} for index in range(1, 5)],
                ],
            },
            "images": {
                "logos": [
                    {"iso_639_1": "fr", "file_path": "/french.png"},
                    {"iso_639_1": None, "file_path": "/neutral.png"},
                    {"iso_639_1": "en", "file_path": "/english.png"},
                ]
            },
        },
    )
    httpx_mock.add_response(url="https://image.tmdb.org/t/p/w500/english.png", content=b"logo")
    httpx_mock.add_response(url="https://image.tmdb.org/t/p/w185/burton.jpg", content=b"burton")
    for index in range(0, 12, 2):
        httpx_mock.add_response(
            url=f"https://image.tmdb.org/t/p/w185/actor{index}.jpg", content=f"actor{index}".encode()
        )
    catch_up()
    title = only_title(client)
    assert title["runtime"] == 121 and title["certification"] == "15"
    assert title["genres"] == ["Drama", "Comedy"]
    assert title["crew"] == [
        {"personId": 510, "name": "Tim Burton", "job": "Director", "profile": True},
        *[
            {"personId": 510 + index, "name": f"Director {index}", "job": "Director", "profile": False}
            for index in (1, 2)
        ],
    ]
    assert title["cast"] == [
        {"personId": index, "name": f"Actor {index}", "character": f"Role {index}", "profile": index % 2 == 0}
        for index in range(12)
    ]
    assert title["logo"] is True
    # Whoever makes its subtitles asks for that.
    with database() as db:
        [kept] = db.execute("SELECT metadata FROM matches")
    assert json.loads(kept["metadata"])["language"] == "no"
    art = client.get("/api/art", params={"id": one_movie.name, "kind": "logo"})
    assert art.status_code == 200 and art.content == b"logo" and art.headers["content-type"] == "image/png"
    profile = client.get("/api/art", params={"id": one_movie.name, "kind": "profile", "person": 0})
    assert (
        profile.status_code == 200 and profile.content == b"actor0" and profile.headers["content-type"] == "image/jpeg"
    )
    director = client.get("/api/art", params={"id": one_movie.name, "kind": "profile", "person": 510})
    assert director.status_code == 200 and director.content == b"burton"
    # A file on disk alone never authorizes art for somebody outside the exposed cast and crew.
    for name in ("/actor14.jpg", "/writer.jpg"):
        tmdb.art_path("profile", name).write_bytes(b"not in the catalog entry")
    for params in (
        {"kind": "profile"},
        {"kind": "profile", "person": 14},
        {"kind": "profile", "person": 700},
        {"kind": "profile", "person": 514},
        {"kind": "profile", "person": 1},
        {"kind": "still", "season": 1, "episode": 1},
    ):
        assert client.get("/api/art", params={"id": one_movie.name, **params}).status_code == 404
    catch_up()
    assert only_title(client) == title and len(httpx_mock.get_requests()) == 10


def test_a_picture_is_served_without_reading_the_disk(client, one_movie, httpx_mock, monkeypatch):
    httpx_mock.add_response(json={"results": [{"id": 42, "title": "Film", "poster_path": "/poster.jpg"}]})
    httpx_mock.add_response(json={})
    httpx_mock.add_response(content=b"poster")
    catch_up()
    walked = []
    monkeypatch.setattr("library._videos", lambda *args: walked.append(args) or [])
    assert client.get("/api/art", params={"id": one_movie.name, "kind": "poster"}).content == b"poster"
    assert walked == []


def test_what_an_older_version_kept_is_filled_in(client, one_movie, httpx_mock):
    episode = one_movie.with_name("Show.S01E01.mkv")
    one_movie.rename(episode)
    with database() as db:
        db.execute("INSERT INTO episodes (tmdb_id, season, episode, title) VALUES (42, 1, 1, 'Old title')")
        db.execute(
            "INSERT INTO matches (title_id, tmdb_id, title, year, overview, poster_path, looked_up) "
            "VALUES (?, 42, 'Matched Show', 2005, 'Show overview', '/poster.jpg', 1000)",
            (episode.name,),
        )
    watch(client, episode, 5)
    tmdb.art_path("poster", "/poster.jpg").parent.mkdir()
    tmdb.art_path("poster", "/poster.jpg").write_bytes(b"old poster")
    httpx_mock.add_response(
        url=re.compile(r"https://api.themoviedb.org/3/tv/42\?"),
        json={
            "episode_run_time": [0, 22, 30],
            "created_by": [{"id": 300 + index, "name": f"Creator {index}", "profile_path": None} for index in range(5)],
            "content_ratings": {
                "results": [{"iso_3166_1": "US", "rating": "TV-MA"}, {"iso_3166_1": "GB", "rating": "12"}]
            },
            "images": {
                "logos": [{"iso_639_1": "fr", "file_path": "/fr.png"}, {"iso_639_1": None, "file_path": "/neutral.png"}]
            },
        },
    )
    httpx_mock.add_response(url="https://image.tmdb.org/t/p/w500/neutral.png", content=b"neutral logo")
    httpx_mock.add_response(
        url=season_url(1),
        json={
            "episodes": [
                {
                    "episode_number": 1,
                    "name": "Pilot",
                    "overview": "Episode overview",
                    "air_date": "2005-03-24",
                    "runtime": 23,
                    "still_path": "/pilot.jpg",
                },
                {"episode_number": 2, "name": "Not downloaded", "still_path": "/absent.jpg"},
            ]
        },
    )
    httpx_mock.add_response(url="https://image.tmdb.org/t/p/w1280/pilot.jpg", content=b"pilot still")
    catch_up()
    first = client.get("/api/catalog").json()
    title = first["titles"][0]
    assert title["runtime"] == 22 and title["certification"] == "12" and title["logo"] is True
    assert title["crew"] == [
        {"personId": 300 + index, "name": f"Creator {index}", "job": "Creator", "profile": False} for index in range(3)
    ]
    assert title["genres"] == title["cast"] == [] and title["matched"] == "auto"
    file = title["files"][0]
    assert (file["episodeTitle"], file["episodeOverview"], file["airDate"], file["runtime"], file["still"]) == (
        "Pilot",
        "Episode overview",
        "2005-03-24",
        23,
        True,
    )
    assert file["progress"]["test phone"]["position"] == 5 and mine(first, episode.name)["next"] == str(episode)
    art = client.get("/api/art", params={"id": episode.name, "kind": "still", "season": 1, "episode": 1})
    assert art.status_code == 200 and art.content == b"pilot still" and art.headers["content-type"] == "image/jpeg"
    # The picture of an episode that is not here is never fetched.
    for params in (
        {"kind": "still"},
        {"kind": "still", "season": 1},
        {"kind": "still", "season": 1, "episode": 2},
        {"kind": "still", "season": -1, "episode": 1},
    ):
        assert client.get("/api/art", params={"id": episode.name, **params}).status_code == 404
    catch_up()
    assert client.get("/api/catalog").json() == first
    assert len(httpx_mock.get_requests()) == 4
    assert client.get("/api/art", params={"id": episode.name, "kind": "poster"}).content == b"old poster"


@pytest.mark.parametrize("failure", ["http", "json", "network"])
def test_details_are_retried_without_repeating_search(client, one_movie, httpx_mock, failure):
    httpx_mock.add_response(json={"results": [{"id": 42, "title": "Matched"}]})
    if failure == "http":
        httpx_mock.add_response(status_code=503)
    elif failure == "json":
        httpx_mock.add_response(content=b"not json")
    else:
        httpx_mock.add_exception(httpx.ConnectError("offline"))
    httpx_mock.add_response(json={"runtime": 90})
    revision = events.revision
    catch_up()
    assert only_title(client)["title"] == "Matched" and only_title(client)["runtime"] is None
    assert events.revision == revision + 1
    catch_up()
    assert only_title(client)["runtime"] == 90
    catch_up()
    requests = httpx_mock.get_requests()
    assert len(requests) == 3 and requests[1].url == requests[2].url


def media_of(duration):
    video = {"codec": "h264", "width": 16, "height": 16, "bitDepth": 8, "hdr": None}
    return {"duration": duration, "video": video, "audio": [], "subtitles": []}


@pytest.fixture
def probes(one_movie, monkeypatch):
    """What ffprobe is asked, with a film of ten seconds for an answer."""
    monkeypatch.setattr(config, "TMDB_TOKEN", "")
    asked = SimpleNamespace(paths=[], answer=lambda path: media_of(10.0))

    def probe(path, timeout):
        asked.paths.append(path)
        return asked.answer(path)

    monkeypatch.setattr("media.probe", probe)
    return asked


@pytest.mark.parametrize("change", ["size", "mtime"])
def test_a_file_is_probed_once_and_again_when_it_is_another(client, one_movie, probes, change):
    assert only_title(client)["files"][0]["media"] is None and probes.paths == []
    revision = events.revision
    for _ in range(2):
        catch_up()
        assert only_title(client)["files"][0]["media"] == media_of(10.0)
    assert probes.paths == [one_movie] and events.revision == revision + 1
    stat = one_movie.stat()
    if change == "size":
        one_movie.write_bytes(b"larger video")
        os.utime(one_movie, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    else:
        os.utime(one_movie, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))
    assert only_title(client)["files"][0]["media"] is None
    catch_up()
    assert only_title(client)["files"][0]["media"] == media_of(10.0)
    assert probes.paths == [one_movie, one_movie]


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.CalledProcessError(1, "ffprobe"),
        subprocess.TimeoutExpired("ffprobe", 20),
        ValueError("no JSON"),
        None,
    ],
)
def test_what_ffprobe_cannot_read_is_not_asked_again(client, one_movie, probes, failure):
    def fail(path):
        if failure:
            raise failure

    probes.answer = fail
    revision = events.revision
    catch_up()
    catch_up()
    assert only_title(client)["files"][0]["media"] is None
    assert probes.paths == [one_movie] and events.revision == revision


def test_without_ffprobe_nothing_is_held_against_the_file(client, one_movie, probes):
    def missing(path):
        raise FileNotFoundError("ffprobe")

    probes.answer = missing
    catch_up()
    probes.answer = lambda path: media_of(10.0)
    catch_up()
    assert only_title(client)["files"][0]["media"] == media_of(10.0)


def test_a_file_replaced_while_it_is_probed_is_asked_about_again(client, one_movie, probes):
    def replaced(path):
        path.write_bytes(b"replacement video")
        return media_of(5.0)

    probes.answer = replaced
    catch_up()
    assert only_title(client)["files"][0]["media"] is None
    probes.answer = lambda path: media_of(10.0)
    catch_up()
    assert only_title(client)["files"][0]["media"] == media_of(10.0)


def test_two_files_are_probed_at_a_time(client, one_movie, probes):
    for index in range(5):
        one_movie.with_name(f"Film{index}.mp4").write_bytes(b"movie")
    running, most = set(), []

    def slow(path):
        running.add(path)
        most.append(len(running))
        time.sleep(0.02)
        running.discard(path)

    probes.answer = slow
    folder = one_movie.with_name("Together")
    folder.mkdir()
    for path in list(one_movie.parent.glob("Film*")):
        path.rename(folder / path.name)
    catch_up()
    assert len(probes.paths) == 6 and max(most) == config.MEDIA_PROBE_CONCURRENCY


async def test_the_background_wakes_for_a_file_nobody_announced(one_movie, probes, monkeypatch):
    told = asyncio.Queue()
    monkeypatch.setattr("events.changed", told.put_nowait)
    background = asyncio.create_task(library.keep_up())
    try:
        async with asyncio.timeout(5):
            assert await told.get() == "catalog"
            # Copied in by hand; whoever reads the catalog next notices.
            (one_movie.parent / "Copied.2021.mkv").write_bytes(b"copied")
            await library.catalog("test phone")
            assert await told.get() == "catalog"
    finally:
        background.cancel()
    assert [path.name for path in probes.paths] == ["Film.2020.mkv", "Copied.2021.mkv"]


async def test_a_new_title_does_not_wait_for_the_others(one_movie, httpx_mock, monkeypatch):
    others = [one_movie.with_name(f"Away{number}.2020.mkv") for number in range(4)]
    new = one_movie.with_name("New.2021.mkv")
    coming(monkeypatch, *others)
    asked, answer, probing, probed = [], asyncio.Event(), threading.Event(), threading.Event()

    async def slowly(request):
        asked.append(request)
        await answer.wait()
        return httpx.Response(200, json={"results": []})

    def probe(path, timeout):
        probing.set()
        probed.wait(5)

    monkeypatch.setattr("media.probe", probe)
    search = "https://api.themoviedb.org/3/search/movie"
    found = {"id": 42, "title": "New one", "poster_path": "/new.jpg"}
    httpx_mock.add_callback(slowly, url=re.compile(rf"{search}\?query=(Away|Film).*"), is_reusable=True)
    httpx_mock.add_response(url=re.compile(rf"{search}\?query=New&.*"), json={"results": [found]})
    httpx_mock.add_response(url=re.compile(r"https://api.themoviedb.org/3/movie/42\?.*"), json={})
    httpx_mock.add_response(url="https://image.tmdb.org/t/p/w500/new.jpg", content=b"cover")
    background = asyncio.create_task(library.keep_up())
    try:
        async with asyncio.timeout(5):
            # ffprobe is at the film that is here, and TMDB takes its time with as many titles as are looked up at once.
            while not probing.is_set() or len(asked) < 4:
                await asyncio.sleep(0.01)
            coming(monkeypatch, *others, new)
            library.wake()
            while not (title := titled(await library.catalog("test phone"), new.name))["poster"]:
                await asyncio.sleep(0.01)
            assert title["title"] == "New one"
    finally:
        answer.set()
        probed.set()
        background.cancel()
        await asyncio.gather(background, return_exceptions=True)


async def test_a_title_is_told_before_its_faces_have_come(one_movie, httpx_mock, monkeypatch):
    told, face = [], asyncio.Event()
    monkeypatch.setattr("events.changed", told.append)
    monkeypatch.setattr("library._probing", asyncio.Lock())

    async def slowly(request):
        await face.wait()
        return httpx.Response(200, content=b"face")

    actor = {"id": 7, "name": "Actor", "character": "Lead", "profile_path": "/face.jpg"}
    httpx_mock.add_response(json={"results": [{"id": 42, "title": "Matched", "poster_path": "/poster.jpg"}]})
    httpx_mock.add_response(json={"credits": {"cast": [actor]}})
    httpx_mock.add_response(url="https://image.tmdb.org/t/p/w500/poster.jpg", content=b"poster")
    httpx_mock.add_callback(slowly, url="https://image.tmdb.org/t/p/w185/face.jpg")
    first = asyncio.create_task(library.catch_up())
    async with asyncio.timeout(5):
        while not told:
            await asyncio.sleep(0.01)
        [title] = (await library.catalog("test phone"))["titles"]
        assert (title["title"], title["poster"], title["cast"][0]["profile"]) == ("Matched", True, False)
        # The next round comes upon the first still at the face: it fetches nothing itself, and has nothing to tell.
        second = asyncio.create_task(library.catch_up())
        await asyncio.sleep(0.2)
        face.set()
        await asyncio.gather(first, second)
    assert told == ["catalog"] * 2
    assert (await library.catalog("test phone"))["titles"][0]["cast"][0]["profile"] is True


@pytest.mark.parametrize("kind", ["logo", "profile", "still"])
def test_new_art_failures_are_retried_from_cached_metadata(client, one_movie, httpx_mock, kind):
    path = one_movie
    params = {"id": path.name, "kind": kind}
    if kind == "still":
        path = one_movie.with_name("Show.S01E01.mkv")
        one_movie.rename(path)
        params.update(id=path.name, season=1, episode=1)
    httpx_mock.add_response(json={"results": [{"id": 42, "title": "Matched", "name": "Matched"}]})
    if kind == "logo":
        httpx_mock.add_response(json={"images": {"logos": [{"iso_639_1": "en", "file_path": "/logo.png"}]}})
        image_url = "https://image.tmdb.org/t/p/w500/logo.png"
    elif kind == "profile":
        httpx_mock.add_response(json={"credits": {"cast": [{"id": 1, "name": "Actor", "profile_path": "/actor.jpg"}]}})
        params["person"] = 1
        image_url = "https://image.tmdb.org/t/p/w185/actor.jpg"
    else:
        httpx_mock.add_response(json={})
        httpx_mock.add_response(json={"episodes": [{"episode_number": 1, "still_path": "/episode.jpg"}]})
        image_url = "https://image.tmdb.org/t/p/w1280/episode.jpg"
    httpx_mock.add_response(url=image_url, status_code=503)
    httpx_mock.add_response(url=image_url, content=b"recovered image")

    def available():
        catch_up()
        title = only_title(client)
        if kind == "still":
            return title["files"][0]["still"]
        if kind == "profile":
            return title["cast"][0]["profile"]
        return title["logo"]

    assert available() is False
    assert client.get("/api/art", params=params).status_code == 404
    assert available() is True
    assert available() is True
    response = client.get("/api/art", params=params)
    assert response.status_code == 200 and response.content == b"recovered image"
    assert len(httpx_mock.get_requests()) == (5 if kind == "still" else 4)


def test_the_tables_are_seen_to_once(client, one_movie, monkeypatch):
    prepared = []
    prepare = store._prepare
    monkeypatch.setattr("store._prepare", lambda path: prepared.append(path) or prepare(path))
    for _ in range(3):
        client.get("/api/catalog")
    assert prepared == [config.DATA_DIR / "library.db"]


@pytest.fixture
def wrong_match(client, one_movie, httpx_mock):
    """Film.2020.mkv matched automatically to the wrong TMDB movie."""

    def add():
        httpx_mock.add_response(
            url="https://api.themoviedb.org/3/search/movie?query=Film&language=en-US&year=2020",
            json={
                "results": [
                    {"id": 42, "title": "Wrong Film", "release_date": "2020-01-01", "poster_path": "/wrong.jpg"}
                ]
            },
        )
        httpx_mock.add_response(
            url=re.compile(r"https://api.themoviedb.org/3/movie/42\?"),
            json={"title": "Wrong Film", "release_date": "2020-01-01", "poster_path": "/wrong.jpg"},
        )

    add()
    httpx_mock.add_response(url="https://image.tmdb.org/t/p/w500/wrong.jpg", content=b"wrong poster")
    catch_up()
    title = only_title(client)
    assert (title["tmdbId"], title["title"], title["matched"]) == (42, "Wrong Film", "auto")
    return SimpleNamespace(id=one_movie.name, path=one_movie, auto=add)


def test_search_returns_ten_candidates_and_their_posters(client, wrong_match, httpx_mock):
    results = [
        {
            "id": 100 + index,
            "title": f"Candidate {index}",
            "release_date": f"{1990 + index}-06-01" if index else "",
            "overview": f"Overview {index}" if index != 1 else "",
            "poster_path": f"/candidate{index}.jpg" if index % 2 == 0 else None,
        }
        for index in range(12)
    ]
    # The default query is the title's current name, without the year the automatic match uses.
    httpx_mock.add_response(
        url="https://api.themoviedb.org/3/search/movie?query=Wrong+Film&language=en-US", json={"results": results}
    )
    for index in range(0, 10, 2):
        httpx_mock.add_response(
            url=f"https://image.tmdb.org/t/p/w342/candidate{index}.jpg", content=f"candidate{index}".encode()
        )
    response = client.get("/api/catalog/search", params={"id": wrong_match.id})
    assert response.status_code == 200
    candidates = response.json()
    assert candidates == [
        {
            "tmdbId": 100 + index,
            "title": f"Candidate {index}",
            "year": 1990 + index if index else None,
            "overview": f"Overview {index}" if index != 1 else None,
            "poster": index % 2 == 0,
        }
        for index in range(10)
    ]

    def poster(tmdb_id):
        return client.get("/api/catalog/poster", params={"id": wrong_match.id, "tmdbId": tmdb_id})

    first = poster(100)
    assert first.status_code == 200 and first.content == b"candidate0" and first.headers["content-type"] == "image/jpeg"
    for tmdb_id in (101, 110, 42):
        assert poster(tmdb_id).status_code == 404
    assert client.get("/api/catalog/poster", params={"id": "Other.mkv", "tmdbId": 100}).status_code == 404

    httpx_mock.add_response(
        url="https://api.themoviedb.org/3/search/movie?query=Film+Again&language=en-US",
        json={"results": [results[2], {"id": 200, "title": "Fresh", "poster_path": "/fresh.jpg"}]},
    )
    httpx_mock.add_response(url="https://image.tmdb.org/t/p/w342/fresh.jpg", content=b"fresh")
    second = client.get("/api/catalog/search", params={"id": wrong_match.id, "query": " Film Again "}).json()
    assert [(candidate["tmdbId"], candidate["poster"]) for candidate in second] == [(102, True), (200, True)]
    assert poster(102).content == b"candidate2" and poster(200).content == b"fresh"
    # The latest search decides which posters are served.
    assert poster(100).status_code == 404
    # Search and posters never touch the title's match.
    assert client.get("/api/catalog").json()["titles"][0]["matched"] == "auto"
    assert len(httpx_mock.get_requests()) == 3 + 1 + 5 + 1 + 1


def test_search_for_a_show_uses_tv_fields(client, one_movie, httpx_mock):
    episode = one_movie.with_name("Show.S01E01.mkv")
    one_movie.rename(episode)
    httpx_mock.add_response(
        url="https://api.themoviedb.org/3/search/tv?query=Twin+Peaks&language=en-US",
        json={"results": [{"id": 1920, "name": "Twin Peaks", "first_air_date": "1990-04-08", "overview": "FBI"}]},
    )
    response = client.get("/api/catalog/search", params={"id": episode.name, "query": "Twin Peaks"})
    assert response.json() == [
        {"tmdbId": 1920, "title": "Twin Peaks", "year": 1990, "overview": "FBI", "poster": False}
    ]


def test_manual_match_outlives_rescans_and_restarts(client, wrong_match, httpx_mock):
    httpx_mock.add_response(
        url=re.compile(r"https://api.themoviedb.org/3/movie/7\?"),
        json={
            "id": 7,
            "title": "Right Film",
            "release_date": "1999-05-05",
            "overview": "Right overview",
            "poster_path": "/right.jpg",
            "credits": {"crew": [{"id": 510, "name": "Tim Burton", "job": "Director", "profile_path": "/burton.jpg"}]},
        },
    )
    httpx_mock.add_response(url="https://image.tmdb.org/t/p/w500/right.jpg", content=b"right poster")
    httpx_mock.add_response(url="https://image.tmdb.org/t/p/w185/burton.jpg", content=b"burton")
    response = client.post("/api/catalog/match", json={"id": wrong_match.id, "tmdbId": 7})
    assert response.status_code == 200
    title = titled(response.json(), wrong_match.id)
    assert (title["tmdbId"], title["title"], title["year"], title["overview"], title["matched"]) == (
        7,
        "Right Film",
        1999,
        "Right overview",
        "manual",
    )
    assert title["crew"] == [{"personId": 510, "name": "Tim Burton", "job": "Director", "profile": True}]
    assert client.get("/api/art", params={"id": wrong_match.id, "kind": "poster"}).content == b"right poster"
    count = len(httpx_mock.get_requests())
    catch_up()
    assert client.get("/api/catalog").json()["titles"] == [title]

    hidden = wrong_match.path.with_name(".hidden.mkv")
    wrong_match.path.rename(hidden)
    assert client.get("/api/catalog").json()["titles"] == []
    hidden.rename(wrong_match.path)
    assert client.get("/api/catalog").json()["titles"] == [title]

    library._title_locks.clear()
    catch_up()
    restarted = TestClient(app, base_url=INTERLACE, client=PHONE, headers={"Authorization": f"Bearer {DEVICE_KEY}"})
    assert restarted.get("/api/catalog").json()["titles"] == [title]
    assert len(httpx_mock.get_requests()) == count
    with sqlite3.connect(config.DATA_DIR / "library.db") as db:
        assert db.execute("SELECT tmdb_id, manual FROM matches").fetchall() == [(7, 1)]

    # The automatic match is looked up again; its poster is still here.
    wrong_match.auto()
    response = client.request("DELETE", "/api/catalog/match", json={"id": wrong_match.id})
    assert response.status_code == 200
    title = titled(response.json(), wrong_match.id)
    assert (title["tmdbId"], title["title"], title["matched"], title["crew"]) == (42, "Wrong Film", "auto", [])
    assert client.get("/api/art", params={"id": wrong_match.id, "kind": "poster"}).content == b"wrong poster"
    assert client.get("/api/art", params={"id": wrong_match.id, "kind": "profile", "person": 510}).status_code == 404
    # Dropping a match that is already automatic changes nothing.
    count = len(httpx_mock.get_requests())
    assert client.request("DELETE", "/api/catalog/match", json={"id": wrong_match.id}).json()["titles"] == [title]
    assert len(httpx_mock.get_requests()) == count


def test_match_to_an_unknown_tmdb_id_is_refused(client, wrong_match, httpx_mock):
    httpx_mock.add_response(url=re.compile(r"https://api.themoviedb.org/3/movie/999999\?"), status_code=404)
    response = client.post("/api/catalog/match", json={"id": wrong_match.id, "tmdbId": 999999})
    assert response.status_code == 404
    title = client.get("/api/catalog").json()["titles"][0]
    assert (title["tmdbId"], title["matched"], title["poster"]) == (42, "auto", True)
    assert len(httpx_mock.get_requests()) == 4


def test_matching_rejects_bad_input(client, one_movie, monkeypatch, httpx_mock):
    for body in (
        {"id": one_movie.name},
        {"id": one_movie.name, "tmdbId": "seven"},
        {"id": one_movie.name, "tmdbId": 0},
    ):
        assert client.post("/api/catalog/match", json=body).status_code == 422
    assert client.request("DELETE", "/api/catalog/match", json={}).status_code == 422
    assert client.get("/api/catalog/search").status_code == 422
    assert client.get("/api/catalog/poster", params={"id": one_movie.name, "tmdbId": "x"}).status_code == 422
    for name in ("Missing.mkv", "../Film.2020.mkv", ".hidden"):
        assert client.get("/api/catalog/search", params={"id": name}).status_code == 404
        assert client.post("/api/catalog/match", json={"id": name, "tmdbId": 7}).status_code == 404
        assert client.request("DELETE", "/api/catalog/match", json={"id": name}).status_code == 404
    httpx_mock.add_response(status_code=503)
    assert client.get("/api/catalog/search", params={"id": one_movie.name}).status_code == 502
    monkeypatch.setattr(config, "TMDB_TOKEN", "")
    assert client.get("/api/catalog/search", params={"id": one_movie.name}).status_code == 503
    assert client.post("/api/catalog/match", json={"id": one_movie.name, "tmdbId": 7}).status_code == 503
    assert client.request("DELETE", "/api/catalog/match", json={"id": one_movie.name}).status_code == 503
    assert client.get("/api/catalog/poster", params={"id": one_movie.name, "tmdbId": 7}).status_code == 404
