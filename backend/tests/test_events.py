"""What the phones hear over their one connection, and when."""

import asyncio
import json

import fastapi.sse
import httpx
import pytest
import uvicorn

import app as api
import chinese
import config
import events
import fansubs
import kodi_client
from cues import Cue
from dialogue import Dialogue
from tv import TV

from .conftest import DEVICE_KEY, probed, write_registry
from .fake_kodi import FakeKodi, until


async def test_everything_at_once_and_then_what_changes():
    heard = []

    async def listen():
        async for name in events.listen():
            heard.append(name)

    task = asyncio.create_task(listen())
    await until(lambda: heard == ["player", "downloads", "subtitles", "catalog"])
    heard.clear()
    # Twice before it is read is once.
    for name in ("player", "downloads", "player", "subtitles"):
        events.changed(name)
    await until(lambda: len(heard) == 3)
    await asyncio.to_thread(events.changed, "catalog")
    await until(lambda: len(heard) == 4)
    assert heard == ["player", "downloads", "subtitles", "catalog"]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert events._listeners == set()


def test_only_the_catalog_is_counted():
    before = events.revision
    for name in ("player", "downloads", "subtitles"):
        events.changed(name)
    assert events.revision == before
    events.changed("catalog")
    assert events.revision == before + 1


@pytest.fixture
async def server(monkeypatch, tmp_path):
    """The whole service on a port, since the test client can't read an answer that has no end."""
    monkeypatch.setattr(config, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(kodi_client, "AGAIN", 0.02)
    monkeypatch.setattr(chinese, "LOOK", 0.02)
    kodi = FakeKodi()
    monkeypatch.setattr(kodi_client, "PORT", await kodi.start())
    # A lock stays with the event loop it was first waited for in, and every test has one of its own.
    monkeypatch.setattr(api, "kodi", kodi_client.Kodi())
    monkeypatch.setattr(api, "tv", TV(api.kodi))
    server = uvicorn.Server(uvicorn.Config(api.app, port=0, log_level="warning", timeout_graceful_shutdown=1))
    task = asyncio.create_task(server.serve())
    await until(lambda: server.started)
    yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}", kodi
    server.should_exit = True
    await task
    await kodi.close()


class Phone(httpx.AsyncClient):
    """A phone with its connection open."""

    def __init__(self, url):
        super().__init__(base_url=url, headers={"Authorization": f"Bearer {DEVICE_KEY}"})

    async def __aenter__(self):
        await super().__aenter__()
        request = self.build_request("GET", "/api/events")
        self.events = await self.send(request, stream=True)
        self.lines = self.events.aiter_lines()
        return self

    async def __aexit__(self, *error):
        await self.events.aclose()
        await super().__aexit__(*error)

    async def hears(self, name, **wanted):
        """The next event of this name that says so."""
        async with asyncio.timeout(3):
            async for line in self.lines:
                if line == f"event: {name}":
                    data = json.loads((await anext(self.lines)).removeprefix("data: "))
                    if not wanted or data.items() >= wanted.items():
                        return data


async def test_one_connection_carries_what_every_part_answers(server, monkeypatch):
    url, kodi = server
    aria2 = {"away": True}

    async def downloads():
        if aria2["away"]:
            raise ConnectionError
        return [{"gid": "1"}]

    monkeypatch.setattr(api, "list_downloads", downloads)
    async with Phone(url) as phone:
        assert phone.events.headers["Content-Type"].startswith("text/event-stream")
        # The first of the downloads is left out, since their aria2 is away.
        first = await phone.hears("player")
        assert first.keys() >= {"active", "away", "people"}
        assert await phone.hears("catalog") == {"revision": events.revision}
        aria2["away"] = False
        events.changed("downloads")
        assert await phone.hears("downloads") == [{"gid": "1"}]
        kodi.turn(80)
        assert await phone.hears("player", volume=80) == (await phone.get("/api/player")).json()
    # A connection that is silent for longer than the phones wait has to be a broken one.
    assert fastapi.sse._PING_INTERVAL <= 15


async def test_a_chinese_subtitle_is_made_while_the_phones_look_on(server, monkeypatch, tmp_path):
    url, kodi = server
    film, begun, go = tmp_path.resolve() / "Film.2020.mkv", asyncio.Event(), asyncio.Event()

    async def of(video, media, subtitles, original, hear, own):
        assert (video, media["duration"], subtitles) == (film, 100, [])
        hear(0.5)
        begun.set()
        await go.wait()
        words = [Cue(1, 3, "Fine.")]
        return Dialogue(words, words, "eng")

    async def find(film, dialogue, hear):
        return fansubs.Fansub([Cue(1, 3, "行吧")], "霧港字幕组")

    monkeypatch.setattr("dialogue.of", of)
    monkeypatch.setattr("fansubs.find", find)
    async with Phone(url) as phone:
        assert await phone.hears("subtitles") == []
        film.write_bytes(b"film")
        probed(film)
        kodi.films[str(film)] = 100
        assert (await phone.post("/api/play", json={"path": str(film)})).status_code == 200
        async with asyncio.timeout(3):
            await begun.wait()
            while not (told := await phone.hears("subtitles")) or told[0]["share"] == 0:
                pass
        assert told == [{"path": str(film), "titleId": film.name, "stage": "finding", "share": 0.4}]
        go.set()
        assert await phone.hears("subtitles") == []
        [title] = (await phone.get("/api/catalog")).json()["titles"]
        made = {"source": "fansub", "by": "霧港字幕组", "path": str(film.with_name("Film.2020.zh.srt")), "error": None}
        assert title["files"][0]["chinese"] == made
        # It is on the TV as well, where the film plays.
        await until(lambda: api.tv.state()["currentsubtitle"].get("name") == "霧港字幕组")


async def test_kodi_goes_and_comes_back(server, tmp_path):
    url, kodi = server
    film = tmp_path / "Film.2020.mkv"
    film.write_bytes(b"film")
    kodi.films[str(film.resolve())] = 100
    async with Phone(url) as phone:
        await phone.hears("player", away=False)
        await kodi.close()
        await phone.hears("player", away=True, active=False)
        refused = await phone.post("/api/play", json={"path": str(film)})
        assert (refused.status_code, refused.json()) == (503, {"detail": "Kodi isn't running"})
        assert (await phone.get("/api/player")).json()["away"]
        await kodi.start(kodi_client.PORT)
        await phone.hears("player", away=False)
        assert (await phone.post("/api/play", json={"path": str(film)})).status_code == 200
        await phone.hears("player", active=True, people=["test phone"])


async def test_a_phone_whose_key_is_gone_hears_no_more(server, device_registry):
    url, _ = server
    async with Phone(url) as phone:
        await phone.hears("catalog")
        whole = device_registry.path.read_text()
        # While nobody can say whose key it is, it stays.
        device_registry.path.write_text("[[device]\n")
        events.changed("catalog")
        assert await phone.hears("catalog") == {"revision": events.revision}
        device_registry.path.write_text(whole)
        write_registry(device_registry.path, [("another key", "another phone", False)])
        events.changed("catalog")
        assert await phone.hears("catalog") is None


async def test_events_are_for_known_devices(server):
    url, _ = server
    async with httpx.AsyncClient(base_url=url) as stranger:
        assert (await stranger.get("/api/events")).status_code == 401
