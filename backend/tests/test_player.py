"""The player's routes: what they take, what they ask of the TV, and what they say when it doesn't work out."""

import time
from types import SimpleNamespace

import pytest

import app as api
import config
import events
import frames
from kodi_client import KodiRefused
from stream_relay import StreamRelayError
from stream_resolver import Input, StreamResolutionError, Video
from tv import CalledOff, NotNow

# Every route that asks something of the TV, with a body, and what that is.
COMMANDS = [
    ("people", {"people": ["test phone"]}, ("watch", ["test phone"])),
    ("paused", {"paused": True}, ("pause", True)),
    ("last", {"last": True}, ("stop_after_this", True)),
    ("stop", None, ("stop",)),
    ("seek", {"percentage": 50}, ("seek", 50)),
    ("skip", {"seconds": -15}, ("skip", -15)),
    ("audio", {"index": 1}, ("audio", 1)),
    ("video", {"index": 0}, ("picture", 0)),
    ("subtitle", {"value": 2}, ("subtitle", 2)),
    ("subtitle", {"value": "off"}, ("subtitle", "off")),
    ("volume", {"level": 30}, ("volume", 30)),
    ("mute", {"muted": True}, ("mute", True)),
    ("audio-delay", {"direction": "minus"}, ("delay", "audiodelayminus", 1)),
    ("subtitle-delay", {"direction": "plus", "steps": 12}, ("delay", "subtitledelayplus", 12)),
]


@pytest.fixture
def asked(monkeypatch):
    """What was asked of the TV; an entry of `failing` is what a call raises instead."""
    asked = SimpleNamespace(calls=[], failing={})

    def stand_in(name):
        async def call(*args):
            asked.calls.append((name, *args))
            if name in asked.failing:
                raise asked.failing[name]

        return call

    for name in ("play", *(command[0] for _, _, command in COMMANDS)):
        monkeypatch.setattr(api.tv, name, stand_in(name))
    return asked


@pytest.mark.parametrize(("route", "body", "command"), COMMANDS)
def test_what_each_asks_of_the_tv(client, asked, route, body, command):
    response = client.post(f"/api/player/{route}", json=body)
    assert response.status_code == 200 and response.json() == {"ok": True}
    assert asked.calls == [command]


def test_the_toggle_until_the_phones_do_without_it(client, asked, monkeypatch):
    for speed in (1, 0):
        monkeypatch.setattr(api.tv, "state", lambda speed=speed: {"active": True, "speed": speed})
        assert client.post("/api/player/playpause").json() == {"ok": True}
    assert asked.calls == [("pause", True), ("pause", False)]


@pytest.mark.parametrize(
    ("route", "body"),
    [
        ("people", {"people": []}),
        ("paused", {}),
        ("last", {"last": None}),
        ("seek", {"percentage": -1}),
        ("subtitle", {"value": "sideways"}),
        ("audio-delay", {"direction": "up"}),
        ("audio-delay", {"direction": "plus", "steps": 0}),
        ("subtitle-delay", {"direction": "plus", "steps": 100000}),
    ],
)
def test_what_makes_no_sense_is_not_asked(client, asked, route, body):
    assert client.post(f"/api/player/{route}", json=body).status_code == 422
    assert asked.calls == []


@pytest.mark.parametrize(
    ("error", "status", "words"),
    [
        (KodiRefused("Player.Open", "Invalid params."), 502, "The TV did not start it"),
        (KodiRefused("Player.PlayPause", "Failed to execute method."), 502, "The TV did not do that"),
        (NotNow("Nothing is playing"), 409, "Nothing is playing"),
        (CalledOff("Called off"), 409, "Called off"),
        (StreamResolutionError("The link gave no video"), 400, "The link gave no video"),
        (StreamRelayError("The site refused the video"), 502, "The site refused the video"),
    ],
)
def test_what_goes_wrong_is_said_in_a_sentence(client, asked, error, status, words):
    asked.failing["pause"] = error
    response = client.post("/api/player/paused", json={"paused": True})
    assert response.status_code == status and response.json() == {"detail": words}


def test_without_kodi(client, mock_download_dir):
    """It has not been started here, so it is away."""
    response = client.get("/api/player")
    assert response.status_code == 200
    assert response.json() == {"active": False, "away": True, "volume": None, "muted": None, "people": []}
    away = {"detail": "Kodi isn't running"}
    for route, body, _ in COMMANDS:
        response = client.post(f"/api/player/{route}", json=body)
        assert (response.status_code, response.json()) == (503, away), route
    response = client.post("/api/play", json={"path": str(mock_download_dir / "tv.mp4")})
    assert (response.status_code, response.json()) == (503, away)


def test_a_web_video(client, monkeypatch):
    async def stream(url, quality):
        assert url == "https://example.com/watch/123"
        known = "1080p" if quality == "1080p" else None
        return Video("Example", "ExampleSite", known, 60, (Input("https://cdn.example.com/video.mp4"),))

    monkeypatch.setattr(api.tv, "stream", stream)
    for quality, answered in (("1080p", "1080p"), ("compatible", "source")):
        body = {"url": "https://example.com/watch/123", "quality": quality}
        answer = {"ok": True, "title": "Example", "source": "ExampleSite", "quality": answered}
        assert client.post("/api/stream", json=body).json() == answer


def test_what_is_deleted_leaves_the_tv_first(client, asked, mock_download_dir, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", mock_download_dir / "data")
    left = []

    async def leave(path):
        assert path.exists()
        left.append(path)

    monkeypatch.setattr(api.tv, "leave", leave)
    # One that is no title touches nothing.
    assert client.request("DELETE", "/api/catalog/title", json={"id": ""}).status_code == 404
    assert client.request("DELETE", "/api/catalog/title", json={"id": "Movies"}).status_code == 200
    assert client.request("DELETE", "/api/library", json={"path": str(mock_download_dir / "tv.mp4")}).status_code == 200
    root = mock_download_dir.resolve()
    assert left == [root / "Movies", root / "tv.mp4"] and not any(path.exists() for path in left)


def test_frames_and_strips(client, mock_download_dir, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", mock_download_dir / "data")
    monkeypatch.setattr("media.probe", lambda *args, **kwargs: None)
    video, picture = mock_download_dir / "tv.mp4", mock_download_dir / "picture.jpg"
    picture.write_bytes(b"jpeg")

    async def frame(path, at):
        assert path == video.resolve()
        return picture if at < 100 else None

    monkeypatch.setattr(frames, "frame", frame)
    response = client.get("/api/frame", params={"path": str(video), "at": 61.5})
    assert response.status_code == 200 and response.content == b"jpeg"
    assert response.headers["Content-Type"] == "image/jpeg"
    for at, status in ((100, 404), (-1, 422), ("nan", 422)):
        assert client.get("/api/frame", params={"path": str(video), "at": at}).status_code == status

    def strip():
        response = client.get("/api/strip", params={"path": str(video)})
        titles = client.get("/api/catalog").json()["titles"]
        return response, next(file["strip"] for title in titles for file in title["files"] if file["name"] == "tv.mp4")

    response, told = strip()
    assert response.status_code == 404 and not told
    made = frames.strip(video.resolve())
    made.parent.mkdir(parents=True)
    made.write_bytes(b"strip")
    response, told = strip()
    assert response.status_code == 200 and response.content == b"strip" and told
    for route in ("frame", "strip"):
        assert client.get(f"/api/{route}", params={"path": "/etc/passwd", "at": 1}).status_code == 403
        missing = str(mock_download_dir / "missing.mkv")
        assert client.get(f"/api/{route}", params={"path": missing, "at": 1}).status_code == 404


def test_a_phone_that_reads_a_video_is_somebody_watching(client, mock_download_dir, monkeypatch):
    monkeypatch.setattr(api.Streamed, "last", time.monotonic() - 100)
    assert not api.somebody_watches()
    assert client.get("/api/file", params={"path": str(mock_download_dir / "tv.mp4")}).content == b"mp4"
    assert api.somebody_watches()


async def test_a_phones_progress_reaches_the_catalogs_in_a_while(mock_download_dir, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", mock_download_dir / "data")
    waiting = []

    class Loop:
        def call_later(self, seconds, act):
            assert seconds == 60
            waiting.append(act)
            return act

    monkeypatch.setattr(api.asyncio, "get_running_loop", Loop)
    monkeypatch.setattr(api, "_progress_told", None)
    before = events.revision
    video = str(mock_download_dir / "tv.mp4")
    for position in (10, 20, 30):
        body = api.ProgressIn(path=video, position=position, duration=100, sitting="one")
        await api.save_progress(body, "test phone")
    assert len(waiting) == 1 and events.revision == before
    waiting.pop()()
    assert events.revision == before + 1
    await api.save_progress(body, "test phone")
    assert len(waiting) == 1
    waiting.pop()()
