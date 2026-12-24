import asyncio
import hashlib
import re
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import config
import downloads
import events
import library

from .fake_aria2 import SPEED, FakeAria2

SHOW = "Slow.Horses.S02.1080p.WEB.h264"
FILM = "Paris.Texas.1984.1080p.mkv"


def bencode(value) -> bytes:
    if isinstance(value, int):
        return b"i%de" % value
    if isinstance(value, bytes):
        return b"%d:%s" % (len(value), value)
    if isinstance(value, list):
        return b"l%se" % b"".join(map(bencode, value))
    return b"d%se" % b"".join(bencode(key) + bencode(value[key]) for key in sorted(value))


INFO = {b"length": 5, b"name": FILM.encode(), b"piece length": 16384, b"pieces": bytes(range(20))}
TORRENT = bencode({b"announce": b"http://example.com", b"info": INFO, b"url-list": [b"http://example.com/"]})
HASH = hashlib.sha1(bencode(INFO)).hexdigest()
MAGNET = f"magnet:?xt=urn:btih:{HASH}"


@pytest.fixture
def root(tmp_path, monkeypatch):
    root = (tmp_path / "downloads").resolve()
    root.mkdir()
    monkeypatch.setattr(config, "DOWNLOAD_DIR", root)
    monkeypatch.setattr("library.shutil.disk_usage", lambda path: SimpleNamespace(total=100, free=40))
    return root


@pytest.fixture
def aria2(root, httpx_mock):
    aria2 = FakeAria2(root)
    httpx_mock.add_callback(aria2.answer, url=downloads.aria2.url, is_optional=True, is_reusable=True)
    return aria2


def put(root, *names):
    """Files a download has begun to write, with what aria2 keeps beside them."""
    for name in names:
        path = root / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"holes")
        (root / f"{name.split('/')[0]}.aria2").touch()


def on_disk(root) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*"))


def listed(client) -> list[dict]:
    response = client.get("/api/downloads")
    assert response.status_code == 200
    return response.json()


def season(aria2, status="active") -> dict:
    """A season of which the first episode has arrived, and the torrent file aria2 has kept of it."""
    files = {"Slow.Horses.S02E01.mkv": (1000, 1000), "Slow.Horses.S02E02.mkv": (400, 1000), "info.nfo": (0, 10)}
    put(aria2.root, *(f"{SHOW}/{name}" for name in files))
    (aria2.root / "0123.torrent").write_bytes(TORRENT)
    return aria2.torrent("season", status, SHOW, HASH, files)


def named(aria2, status="waiting") -> dict:
    """The season before aria2 has begun with it: there is only the torrent file on the disk."""
    files = {"Slow.Horses.S02E01.mkv": (0, 1000), "Slow.Horses.S02E02.mkv": (0, 1000), "info.nfo": (0, 10)}
    (aria2.root / "0123.torrent").write_bytes(TORRENT)
    return aria2.torrent("season", status, SHOW, HASH, files)


def catalog(client) -> list[dict]:
    return client.get("/api/catalog").json()["titles"]


def test_a_season_on_its_way_is_listed_as_the_title_it_will_be(client, aria2):
    season(aria2)
    assert listed(client) == [
        {
            "gid": "season",
            "name": SHOW,
            "titleId": SHOW,
            "title": "Slow Horses",
            "season": 2,
            "status": "downloading",
            "total": 2010,
            "completed": 1400,
            "progress": 69.7,
            "speed": SPEED,
            "left": 6,
            "files": [
                {"path": f"{aria2.root}/{SHOW}/Slow.Horses.S02E01.mkv", "size": 1000, "share": 1},
                {"path": f"{aria2.root}/{SHOW}/Slow.Horses.S02E02.mkv", "size": 1000, "share": 0.4},
            ],
            "is_torrent": True,
            "error": None,
        }
    ]
    files = client.get("/api/catalog").json()["titles"][0]["files"]
    assert [(file["episode"], file["download"]) for file in files] == [(1, None), (2, 0.4)]

    # Once TMDB has said what it is, it goes by that name in both.
    with library.database() as db:
        db.execute(
            "INSERT INTO matches (title_id, tmdb_id, title, looked_up) VALUES (?, 95480, 'Slow Horses!', 0)", (SHOW,)
        )
    assert listed(client)[0]["title"] == client.get("/api/catalog").json()["titles"][0]["title"] == "Slow Horses!"


def test_the_videos_of_a_download_are_told_as_they_arrive(client, aria2):
    names = ["Extras", "Slow.Horses.S02E10", "Slow.Horses.S02E02", "Sample/sample", "Slow.Horses.S01E09", ".pad/pad"]
    files = {f"{name}.mkv": (0, 1000) for name in names} | {"Slow.Horses.S02E02.srt": (0, 10)}
    download = aria2.torrent("season", "active", SHOW, HASH, files)

    def shares() -> list[tuple[str, int, float]]:
        [item] = listed(client)
        return [(Path(file["path"]).stem, file["size"], file["share"]) for file in item["files"]]

    order = ["Slow.Horses.S01E09", "Slow.Horses.S02E02", "Slow.Horses.S02E10", "Extras"]
    assert shares() == [(name, 1000, 0) for name in order]
    [title] = catalog(client)
    assert [file["path"] for file in title["files"]] == [file["path"] for file in listed(client)[0]["files"]]

    revision = events.revision
    download["files"][2]["completedLength"] = "250"
    assert shares()[1] == ("Slow.Horses.S02E02", 1000, 0.25)
    # The catalog is not read again for it, and says the same when it is.
    assert events.revision == revision
    assert [file["download"] for file in catalog(client)[0]["files"]] == [0, 0.25, 0, 0]


@pytest.mark.parametrize("status", ["waiting", "paused"])
def test_a_season_that_has_not_begun_is_in_the_catalog(client, aria2, status):
    (aria2.root / FILM).write_bytes(b"film")
    named(aria2, status)
    listed(client)
    title, film = catalog(client)
    assert film["id"] == FILM
    assert [title[key] for key in ("id", "kind", "title", "season", "added")] == [SHOW, "show", "Slow Horses", 2, 0]
    for number, file in enumerate(title["files"], 1):
        assert file["path"] == f"{aria2.root}/{SHOW}/Slow.Horses.S02E0{number}.mkv"
        assert (file["episode"], file["size"], file["download"]) == (number, 1000, 0)
        assert (file["media"], file["strip"], file["chinese"], file["subtitles"]) == (None, False, None, [])
    assert len(title["files"]) == 2


def test_a_season_is_whole_in_the_catalog_before_all_its_files_are_there(client, aria2):
    named(aria2, "active")
    put(aria2.root, f"{SHOW}/Slow.Horses.S02E02.mkv")
    aria2.queue[0]["files"][1]["completedLength"] = "300"
    listed(client)
    [title] = catalog(client)
    # The size is that of the whole file.
    assert [(file["episode"], file["size"], file["download"]) for file in title["files"]] == [
        (1, 1000, 0),
        (2, 1000, 0.3),
    ]
    assert title["added"] > 0


async def test_a_season_that_waits_for_its_turn_gets_its_name_and_cover(aria2, httpx_mock, monkeypatch):
    monkeypatch.setattr(config, "TMDB_TOKEN", "test-token")
    show = {"id": 95480, "name": "Slow Horses!", "poster_path": "/cover.jpg"}
    episodes = [{"episode_number": number, "name": f"Episode {number}"} for number in (1, 2)]
    for url, answer in {
        r"https://api.themoviedb.org/3/search/tv\?.*": {"json": {"results": [show]}},
        r"https://api.themoviedb.org/3/tv/95480\?.*": {"json": {}},
        r"https://api.themoviedb.org/3/tv/95480/season/2\?.*": {"json": {"episodes": episodes}},
        r"https://image.tmdb.org/t/p/w500/cover.jpg": {"content": b"cover"},
    }.items():
        httpx_mock.add_response(url=re.compile(url), **answer)
    background = asyncio.create_task(library.keep_up())
    try:
        async with asyncio.timeout(5):
            assert (await library.catalog("test phone"))["titles"] == []
            named(aria2)
            await downloads.refresh()
            # Nobody reads the catalog meanwhile.
            while library.artwork(SHOW, "poster") is None:
                await asyncio.sleep(0.01)
    finally:
        background.cancel()
    [title] = (await library.catalog("test phone"))["titles"]
    assert (title["title"], title["tmdbId"]) == ("Slow Horses!", 95480)
    assert [file["episodeTitle"] for file in title["files"]] == ["Episode 1", "Episode 2"]
    assert on_disk(aria2.root) == ["0123.torrent"]


def test_only_what_is_still_to_come_is_listed(client, aria2):
    aria2.add("film", "active", {FILM: (250, 1000)})
    aria2.torrent("seeding", "active", "Whole", HASH, {"Whole.mkv": (1000, 1000)})
    aria2.lookup("magnet")
    aria2.add("asking", "active", {"": (0, 0)})
    aria2.add("later", "waiting", {"": (0, 0)})
    aria2.add("held", "paused", {"Held.2020.mkv": (500, 1000)})
    aria2.add("music", "waiting", {"Album/01.flac": (0, 1000)})
    aria2.lookup("looked up", "complete", followedBy=["film"])
    aria2.add("done", "complete", {"Done.2020.mkv": (1000, 1000)}, errorCode="0", errorMessage="")
    aria2.add("thrown away", "removed", {"Gone.2020.mkv": (10, 1000)}, errorCode="31", errorMessage="")
    keys = ("gid", "status", "titleId", "title", "season", "left")
    assert [tuple(item[key] for key in keys) for item in listed(client)] == [
        ("film", "downloading", FILM, "Paris Texas", None, 7),
        ("magnet", "waiting", None, "Some.Film.2020", None, None),
        ("asking", "downloading", None, "example.com", None, None),
        ("later", "waiting", None, "example.com", None, None),
        ("held", "paused", "Held.2020.mkv", "Held", None, None),
        ("music", "waiting", None, "01.flac", None, None),
    ]


def test_what_only_seeds_is_whole(client, aria2):
    # aria2 keeps its control file until it lets go of the torrent.
    put(aria2.root, "Whole/Whole.2020.mkv")
    aria2.torrent("seeding", "active", "Whole", HASH, {"Whole.2020.mkv": (1000, 1000)})
    assert listed(client) == []
    assert client.get("/api/catalog").json()["titles"][0]["files"][0]["download"] is None
    aria2.queue.append(aria2.queue[0] | {"gid": "again", "status": "waiting", "completedLength": "0"})
    assert client.delete("/api/downloads/again").status_code == 200
    assert client.get("/api/catalog").json()["titles"][0]["id"] == "Whole"
    assert client.request("DELETE", "/api/catalog/title", json={"id": "Whole"}).json()["titles"] == []
    assert aria2.queue == [] and on_disk(aria2.root) == []


def test_a_failed_download_says_why(client, aria2):
    # The hundred that ended last are asked for, not the first.
    for number in range(150):
        aria2.add(f"old {number}", "complete", {f"Old.{number}.mkv": (10, 10)}, errorCode="0", errorMessage="")
    texts = {
        "1": "No URI available.",
        "3": "Resource not found",
        "9": "No space left on device",
        "13": "File exists, but",
    }
    for code, text in texts.items():
        aria2.add(code, "error", {f"Failed.{code}.mkv": (0, 1000)}, errorCode=code, errorMessage=text)
    assert [(item["gid"], item["status"], item["error"]) for item in listed(client)] == [
        ("13", "failed", "It is already here"),
        ("9", "failed", "The disk is full"),
        ("3", "failed", "There is nothing behind that link"),
        ("1", "failed", "No URI available."),
    ]


def test_a_title_goes_when_its_download_fails_before_anything_came(client, aria2):
    download = named(aria2)
    listed(client)
    assert [title["id"] for title in catalog(client)] == [SHOW]
    aria2.queue.remove(download)
    aria2.ended.append(download | {"status": "error", "errorCode": "9", "errorMessage": "No space left on device"})
    [item] = listed(client)
    assert (item["status"], item["titleId"], len(item["files"])) == ("failed", SHOW, 2)
    assert catalog(client) == []
    # Of one that had begun there is what has arrived.
    put(aria2.root, f"{SHOW}/Slow.Horses.S02E01.mkv")
    listed(client)
    assert [file["episode"] for file in catalog(client)[0]["files"]] == [1]


def test_without_aria2_nothing_is_taken_for_finished(client, root):
    put(root, FILM)
    calls = [("GET", ""), ("POST", ""), ("POST", "/a/pause"), ("POST", "/a/resume"), ("DELETE", "/a")]
    for method, path in calls:
        response = client.request(method, f"/api/downloads{path}", json={"uri": MAGNET})
        assert (response.status_code, response.json()) == (503, {"detail": "aria2 isn't running"})
    # It would start over with a film that was deleted meanwhile.
    assert client.request("DELETE", "/api/catalog/title", json={"id": FILM}).status_code == 503
    assert client.get("/api/catalog").json()["titles"][0]["files"][0]["download"] == 0


@pytest.mark.parametrize("status", ["active", "paused", "waiting", "error"])
def test_removing_an_unfinished_download_leaves_nothing(client, aria2, status):
    season(aria2, status)
    aria2.closing = 2
    others = ["Other.2020.mkv", "other.torrent"]
    for name in others:
        (aria2.root / name).write_bytes(b"not of this one")
    assert client.delete("/api/downloads/season").json() == {"ok": True}
    assert on_disk(aria2.root) == others
    assert listed(client) == aria2.queue == aria2.ended == []


@pytest.mark.parametrize("status", ["waiting", "paused", "active"])
@pytest.mark.parametrize("path", ["/api/downloads/season", "/api/catalog/title"])
def test_a_season_goes_before_anything_of_it_came(client, aria2, path, status):
    named(aria2, status)
    listed(client)
    [title] = client.post("/api/bookmark", json={"id": SHOW}).json()["titles"]
    assert (title["people"][0]["state"], title["people"][0]["next"]) == ("want", None)
    revision = events.revision
    assert client.request("DELETE", path, json={"id": SHOW}).status_code == 200
    # Before aria2 is asked again.
    assert catalog(client) == [] and downloads.listed == [] and events.revision > revision
    assert listed(client) == aria2.queue == aria2.ended == on_disk(aria2.root) == []
    # Nobody is waiting for it any more, should it come back.
    named(aria2)
    listed(client)
    assert catalog(client)[0]["people"][0]["state"] is None


def test_a_file_that_is_only_named_goes_when_it_is_the_whole_title(client, aria2):
    aria2.add("film", "waiting", {FILM: (0, 1000)})
    named(aria2)
    listed(client)

    def delete(path) -> int:
        return client.request("DELETE", "/api/catalog/file", json={"path": f"{aria2.root}/{path}"}).status_code

    assert delete(f"{SHOW}/Slow.Horses.S02E01.mkv") == 409
    assert delete(f"{SHOW}/Slow.Horses.S02E09.mkv") == delete("Missing.mkv") == 404
    assert [download["gid"] for download in aria2.queue] == ["film", "season"]
    assert delete(FILM) == 200
    assert [title["id"] for title in catalog(client)] == [SHOW]
    assert [download["gid"] for download in aria2.queue] == ["season"]


def test_going_on_from_an_episode_that_is_only_named(client, aria2):
    named(aria2)
    listed(client)
    second = f"{aria2.root}/{SHOW}/Slow.Horses.S02E02.mkv"
    [title] = client.post("/api/catalog/place", json={"path": second}).json()["titles"]
    assert [bool(file["progress"]) for file in title["files"]] == [True, False]
    response = client.post("/api/play", json={"path": second})
    assert (response.status_code, response.json()) == (409, {"detail": "Still downloading"})


def test_a_waiting_torrent_leaves_what_was_here_before_it(client, aria2):
    first = aria2.root / SHOW / "Slow.Horses.S02E01.mkv"
    first.parent.mkdir()
    first.write_bytes(b"whole")
    named(aria2)
    listed(client)
    assert [(file["size"], file["download"]) for file in catalog(client)[0]["files"]] == [(5, None), (1000, 0)]
    assert client.delete("/api/downloads/season").status_code == 200
    assert [file["path"] for file in catalog(client)[0]["files"]] == [str(first)]
    assert on_disk(aria2.root) == [SHOW, f"{SHOW}/{first.name}"]


@pytest.mark.parametrize("status", ["waiting", "error"])
def test_an_episode_goes_with_the_torrent_that_would_bring_it_back(client, aria2, status):
    files = [f"{SHOW}/{name}" for name in ("Slow.Horses.S02E01.mkv", "Slow.Horses.S02E02.mkv", "info.nfo")]
    (aria2.root / SHOW).mkdir()
    for name in files:
        (aria2.root / name).write_bytes(b"whole")
    named(aria2, status)
    listed(client)
    response = client.request("DELETE", "/api/catalog/file", json={"path": f"{aria2.root}/{files[0]}"})
    assert [file["episode"] for file in response.json()["titles"][0]["files"]] == [2]
    assert on_disk(aria2.root) == [SHOW, *files[1:]]
    assert aria2.queue == aria2.ended == []


async def test_a_look_at_the_list_brings_nothing_back(aria2, monkeypatch):
    monkeypatch.setattr(downloads, "_reading", asyncio.Lock())
    named(aria2)
    ask, waits = downloads.aria2.downloads, iter([0.05, 0])

    async def slowly():
        answer = await ask()
        await asyncio.sleep(next(waits))
        return answer

    monkeypatch.setattr(downloads.aria2, "downloads", slowly)
    # The phone's request comes while the list is on its way.
    await asyncio.gather(downloads.refresh(), downloads.remove("season"))
    assert downloads.listed == [] and library.arriving == library.sizes == {}


def test_removing_a_finished_download_keeps_its_film(client, aria2):
    (aria2.root / FILM).write_bytes(b"film")
    aria2.add("film", "complete", {FILM: (4, 4)})
    assert client.delete("/api/downloads/film").json() == {"ok": True}
    assert on_disk(aria2.root) == [FILM]
    assert aria2.ended == []
    response = client.delete("/api/downloads/film")
    assert (response.status_code, response.json()) == (404, {"detail": "That download is gone"})


@pytest.mark.parametrize("status", ["waiting", "error"])
def test_a_torrent_whose_files_are_here_already_does_not_take_them_along(client, aria2, status):
    films = {"Film.mkv": (0, 1000), "Film.en.srt": (0, 10)}
    aria2.torrent("again", status, "Film.2020", HASH, films, errorCode="13", errorMessage="File exists, but")
    (aria2.root / "Film.2020").mkdir()
    for name in films:
        (aria2.root / "Film.2020" / name).write_bytes(b"whole")
    assert listed(client)[0]["titleId"] == "Film.2020"
    assert client.get("/api/catalog").json()["titles"][0]["files"][0]["download"] is None
    assert client.delete("/api/downloads/again").status_code == 200
    assert on_disk(aria2.root) == ["Film.2020", "Film.2020/Film.en.srt", "Film.2020/Film.mkv"]


def test_a_torrent_added_twice_keeps_its_files_until_both_are_removed(client, aria2):
    aria2.queue.append(season(aria2, "paused") | {"gid": "again", "status": "active"})
    before = on_disk(aria2.root)
    assert client.delete("/api/downloads/season").status_code == 200
    assert on_disk(aria2.root) == before
    assert client.delete("/api/downloads/again").status_code == 200
    assert on_disk(aria2.root) == []


def test_pausing_and_going_on(client, aria2):
    season(aria2)
    assert client.post("/api/downloads/season/pause").json() == {"ok": True}
    assert (listed(client)[0]["status"], listed(client)[0]["left"]) == ("paused", None)
    response = client.post("/api/downloads/season/pause")
    assert (response.status_code, response.json()) == (400, {"detail": "It can't be paused now"})
    assert client.post("/api/downloads/season/resume").json() == {"ok": True}
    assert listed(client)[0]["status"] == "waiting"
    response = client.post("/api/downloads/season/resume")
    assert (response.status_code, response.json()) == (400, {"detail": "It can't go on now"})
    response = client.post("/api/downloads/gone/pause")
    assert (response.status_code, response.json()) == (404, {"detail": "That download is gone"})


def add(client, uri):
    response = client.post("/api/downloads", json={"uri": uri})
    return response.status_code, response.json()


def test_adding_a_link(client, aria2, httpx_mock):
    link = "https://example.com/a/The%20Film.2020.mkv?key=1"
    httpx_mock.add_response(url=link, headers={"content-type": "video/x-matroska"})
    assert add(client, f" {link}\n") == (200, {"gid": "link0"})
    assert listed(client)[0]["name"] == "The Film.2020.mkv"
    assert add(client, "film.mkv") == (400, {"detail": "That isn't a link to download"})


def test_a_web_page_is_not_fetched(client, aria2, httpx_mock):
    refused = (400, {"detail": "That is a web page, not a file"})
    page = {"content-type": "text/html; charset=utf-8"}
    httpx_mock.add_response(url="https://example.com/film", headers=page)
    assert add(client, "https://example.com/film") == refused
    # Many a link to a file leads to where one has to sign in.
    httpx_mock.add_response(url="https://example.com/film.mkv", status_code=302, headers={"location": "/login"})
    httpx_mock.add_response(url="https://example.com/login", headers=page)
    assert add(client, "https://example.com/film.mkv") == refused
    assert aria2.calls == []


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"headers": {"content-type": "text/plain"}},
        {"headers": {"content-type": "text/html", "content-disposition": 'attachment; filename="film.mkv"'}},
        # aria2 will say why it fails.
        {"status_code": 403, "headers": {"content-type": "text/html"}},
        None,
    ],
)
def test_a_link_whose_server_does_not_call_it_a_page_is_left_to_aria2(client, aria2, httpx_mock, answer):
    link = "https://example.com/film.mkv"
    if answer is None:
        httpx_mock.add_exception(httpx.ConnectError("nobody there"), url=link)
    else:
        httpx_mock.add_response(url=link, **answer)
    assert add(client, link) == (200, {"gid": "link0"})


def test_a_magnet_link_is_listed_from_the_moment_it_is_asked_for(client, aria2):
    assert add(client, f"{MAGNET}&dn=Slow+Horses%20S02&tr=udp%3A%2F%2Fexample.com") == (200, {"gid": "link0"})
    waiting = {
        "gid": "link0",
        "name": "Slow Horses S02",
        "titleId": None,
        "title": "Slow Horses S02",
        "season": None,
        "status": "waiting",
        "total": 0,
        "completed": 0,
        "progress": 0,
        "speed": 0,
        "left": None,
        "files": [],
        "is_torrent": True,
        "error": None,
    }
    assert listed(client) == [waiting]
    # The list of its files is all that comes, also in the moment when it is whole.
    aria2.queue[0] |= {"totalLength": "30000", "completedLength": "30000"}
    assert listed(client) == [waiting]
    assert client.post("/api/downloads/link0/pause").status_code == 200
    assert listed(client) == [waiting | {"status": "paused"}]
    assert add(client, MAGNET) == (200, {"gid": "link1"})
    assert [item["name"] for item in listed(client)] == ["Magnet link", "Slow Horses S02"]
    for gid in ("link0", "link1"):
        assert client.delete(f"/api/downloads/{gid}").status_code == 200
    assert listed(client) == aria2.queue == aria2.ended == []


def found_out(aria2, gid):
    """A magnet link turns out to be the season: its lookup ends as that begins."""
    lookup = aria2.queue.pop()
    assert lookup["gid"] == gid
    aria2.ended.append(lookup | {"status": "complete", "followedBy": ["season"]})
    season(aria2)


def test_a_magnet_link_gives_way_to_what_it_stands_for(client, aria2):
    add(client, MAGNET)
    found_out(aria2, "link0")
    assert [(item["gid"], item["titleId"]) for item in listed(client)] == [("season", SHOW)]


def test_a_magnet_link_is_a_title_once_its_files_are_known(client, aria2):
    add(client, MAGNET)
    assert listed(client)[0]["files"] == catalog(client) == []
    lookup = aria2.queue.pop()
    aria2.ended.append(lookup | {"status": "complete", "followedBy": ["season"]})
    named(aria2)
    [item] = listed(client)
    [title] = catalog(client)
    assert item["titleId"] == title["id"] == SHOW
    assert [file["path"] for file in item["files"]] == [file["path"] for file in title["files"]]


def test_a_magnet_link_that_was_just_found_out_takes_its_download_along(client, aria2):
    add(client, MAGNET)
    found_out(aria2, "link0")
    assert client.delete("/api/downloads/link0").json() == {"ok": True}
    assert on_disk(aria2.root) == []
    assert listed(client) == aria2.queue == aria2.ended == []


def test_adding_a_torrent(client, aria2):
    assert client.post("/api/downloads/torrent", files={"file": ("a.torrent", TORRENT)}).json() == {"gid": "new"}
    assert aria2.calls == ["addTorrent"]
    # aria2 would keep the file it refuses.
    response = client.post("/api/downloads/torrent", files={"file": ("a.torrent", b"<html>")})
    assert (response.status_code, response.json()) == (400, {"detail": "That isn't a torrent file"})
    assert aria2.calls == ["addTorrent"]


def test_deleting_a_title_on_its_way_ends_its_download(client, aria2):
    season(aria2)
    aria2.add("film", "active", {FILM: (1, 5)})
    put(aria2.root, FILM)
    episode = f"{aria2.root}/{SHOW}/Slow.Horses.S02E01.mkv"
    response = client.request("DELETE", "/api/catalog/file", json={"path": episode})
    assert (response.status_code, response.json()) == (409, {"detail": "Still downloading"})
    catalog = client.request("DELETE", "/api/catalog/title", json={"id": SHOW}).json()
    assert [title["id"] for title in catalog["titles"]] == [FILM]
    assert [download["gid"] for download in aria2.queue] == ["film"]
    # A film that is a file of its own is the whole title.
    assert client.request("DELETE", "/api/catalog/file", json={"path": f"{aria2.root}/{FILM}"}).json()["titles"] == []
    assert aria2.queue == [] and on_disk(aria2.root) == []


def test_a_subtitle_on_its_way_stays_and_one_beside_it_goes(client, aria2):
    aria2.torrent(
        "season", "active", SHOW, HASH, {"Slow.Horses.S02E01.mkv": (5, 1000), "Slow.Horses.S02E01.en.srt": (5, 10)}
    )
    put(aria2.root, f"{SHOW}/Slow.Horses.S02E01.mkv", f"{SHOW}/Slow.Horses.S02E01.en.srt")
    (aria2.root / SHOW / "Slow.Horses.S02E01.zh.srt").touch()
    listed(client)

    def delete(language):
        path = f"{aria2.root}/{SHOW}/Slow.Horses.S02E01.{language}.srt"
        return client.request("DELETE", "/api/catalog/subtitle", json={"path": path})

    assert (delete("en").status_code, delete("en").json()) == (409, {"detail": "Still downloading"})
    [title] = delete("zh").json()["titles"]
    assert [subtitle["label"] for subtitle in title["files"][0]["subtitles"]] == ["en"]


@pytest.mark.parametrize("title_id", ["", ".", "..", "/etc", "Missing", "a/b", "nul\0"])
def test_only_a_title_that_is_there_has_downloads_to_end(client, aria2, title_id):
    assert client.request("DELETE", "/api/catalog/title", json={"id": title_id}).status_code == 404
    assert aria2.calls == []


@pytest.fixture
def told(monkeypatch):
    told = []
    monkeypatch.setattr("events.changed", told.append)
    return told


async def test_the_catalog_changes_when_a_file_is_whole(aria2, told):
    assert await downloads.refresh() is False
    assert told == []
    download = season(aria2)
    assert await downloads.refresh() is True
    assert told == ["catalog"]
    download["files"][1]["completedLength"], download["completedLength"] = "700", "1700"
    assert await downloads.refresh() is True
    assert told == ["catalog"]
    assert library.arriving[f"{aria2.root}/{SHOW}/Slow.Horses.S02E02.mkv"] == 0.7
    assert downloads.listed[0]["completed"] == 1700
    download["files"][1]["completedLength"] = "1000"
    await downloads.refresh()
    assert told == ["catalog"] * 2
    aria2.queue.clear()
    assert await downloads.refresh() is False
    assert told == ["catalog"] * 3
    assert library.arriving == {} and downloads.listed == []


async def test_every_change_of_the_list_is_told_once(aria2, told, monkeypatch):
    waits = []

    async def wait_for(event, seconds):
        event.close()
        waits.append((told.count("downloads"), seconds))
        match len(waits):
            case 1:
                season(aria2)
            case 3:
                aria2.queue[0]["completedLength"] = "1700"
                # A phone that asks sees it before the others are told.
                await downloads.refresh()
                assert told.count("downloads") == 1
            case 5:
                raise asyncio.CancelledError
        raise TimeoutError

    monkeypatch.setattr("downloads.asyncio.wait_for", wait_for)
    with pytest.raises(asyncio.CancelledError):
        await downloads.watch()
    assert waits == [(0, 30), (1, 2), (1, 2), (2, 2), (2, 2)]


async def test_the_list_is_read_when_something_is_added(aria2, told):
    watching = asyncio.create_task(downloads.watch())
    try:
        async with asyncio.timeout(5):
            while not aria2.calls:
                await asyncio.sleep(0)
            await downloads.add(MAGNET)
            while not downloads.listed:
                await asyncio.sleep(0)
    finally:
        watching.cancel()
    assert told == ["downloads"]


async def test_an_aria2_that_is_away_is_logged_once_and_its_return_told(told, monkeypatch, caplog):
    away, waits = [False, True, True, False, False], []

    async def listing():
        if away[len(waits)]:
            raise downloads.Aria2Away("nobody there")
        return []

    async def wait_for(event, seconds):
        event.close()
        waits.append((len(told), seconds))
        if len(waits) == len(away):
            raise asyncio.CancelledError
        raise TimeoutError

    monkeypatch.setattr("downloads.aria2.downloads", listing)
    monkeypatch.setattr("downloads.asyncio.wait_for", wait_for)
    with pytest.raises(asyncio.CancelledError):
        await downloads.watch()
    # The list is as empty as it was before.
    assert waits == [(0, 30), (0, 30), (0, 30), (1, 30), (1, 30)] and told == ["downloads"]
    assert [record.getMessage() for record in caplog.records] == ["aria2 gives no list: nobody there"]


async def test_a_title_on_its_way_is_looked_up_at_once(aria2, monkeypatch):
    woken = []
    monkeypatch.setattr("library.wake", lambda: woken.append(True))
    monkeypatch.setattr("media.probe", lambda path, timeout: None)
    season(aria2)
    await library.catalog("test phone")
    assert woken == [True]
    await library.catch_up()
    await library.catalog("test phone")
    assert woken == [True]


def test_the_hash_of_a_torrent():
    assert downloads.info_hash(TORRENT) == HASH
    broken = [b"", b"<html>", b"d", b"de", b"i5e", b"4:info", b"d4:info", b"d4:infod", b"d3:abci1ee", TORRENT[:-40]]
    for junk in [*broken, b"d" + b"9" * 5000 + b":", b"d4:info" + b"l" * 100_000]:
        assert downloads.info_hash(junk) is None, junk[:20]
