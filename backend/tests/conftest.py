import hashlib
import json
import os
import secrets

import pytest
from fastapi.testclient import TestClient

import bookmarks
import chinese
import library
from app import app
from auth import DeviceRegistry
from cues import Cue
from store import database

INTERLACE = "http://100.119.149.49:8000"
PHONE = ("192.168.1.158", 50000)
DEVICE_KEY = secrets.token_urlsafe(20)


def write_registry(path, devices, people=None):
    """Each device is (key, name, admin) or (key, name, admin, services); one that is not an admin's and
    names no services is granted Interlace's. `people` are the display names of those that are a person's."""
    people = people or {}
    previous_mtime = path.stat().st_mtime_ns if path.exists() else 0
    path.write_text(
        "\n".join(
            f'[[device]]\nname = {json.dumps(name)}\nsha256 = "{hashlib.sha256(key.encode()).hexdigest()}"\nadmin = {str(admin).lower()}\n'
            + (f"services = {json.dumps(list(services[0] if services else ('media',)))}\n" if not admin else "")
            + (f"person = {json.dumps(people[name])}\n" if name in people else "")
            for key, name, admin, *services in devices
        )
    )
    mtime = max(path.stat().st_mtime_ns, previous_mtime + 1)
    os.utime(path, ns=(mtime, mtime))


def track(index, language=None, title=None, codec="subrip", forced=False):
    """A subtitle of a film, as ffprobe finds it."""
    return {"index": index, "codec": codec, "language": language, "title": title, "forced": forced}


def sound(language, default=True, title=None):
    return {"codec": "aac", "channels": 2, "language": language, "title": title, "atmos": False, "default": default}


def probed(video, *tracks, sounds=(sound("eng"),)):
    """ffprobe has looked into a video."""
    stat = video.stat()
    picture = {"codec": "hevc", "width": 1920, "height": 1080, "bitDepth": 10, "hdr": None}
    media = {"duration": 100.0, "video": picture, "audio": list(sounds), "subtitles": list(tracks)}
    with database() as db:
        row = (str(video), stat.st_size, stat.st_mtime_ns, json.dumps(media))
        db.execute("INSERT OR REPLACE INTO media VALUES (?, ?, ?, ?)", row)


def subtitled(video, source="translated", by="Opus 5.6"):
    """A Chinese subtitle was made for a video, of its own when it has one. Gives its place."""
    [file] = [file for file in library.scan_title(bookmarks.title_id(video))["files"] if file["path"] == str(video)]
    chinese._read([file])
    known = chinese.records()
    own = chinese._own(file, chinese._record(str(video), known), known)
    film = chinese._Film(file, {}, chinese._stamp(video), set(), own, 0)
    subtitle = chinese._write(video, [Cue(1, 3, "行吧", "Fine.")])
    chinese._note(film, chinese._Outcome(source, by, own=own), subtitle)
    return subtitle


@pytest.fixture(autouse=True)
def device_registry(monkeypatch, tmp_path):
    path = tmp_path / "devices.toml"
    write_registry(path, [(DEVICE_KEY, "test phone", False)], {"test phone": "Ding"})
    registry = DeviceRegistry(path)
    monkeypatch.setattr("auth.registry", registry)
    return registry


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """No test writes into the home folder, or reaches an aria2 that runs here or a hub that translates."""
    monkeypatch.setattr("config.DATA_DIR", tmp_path / "data")
    monkeypatch.setattr("config.DOWNLOAD_DIR", tmp_path / "downloads")
    monkeypatch.setattr("config.HUB_URL", "")
    monkeypatch.setattr("config.HUB_KEY", "")
    monkeypatch.setattr("downloads.aria2.url", "http://127.0.0.1:1/jsonrpc")
    monkeypatch.setattr("downloads.listed", [])
    monkeypatch.setattr("library.arriving", {})
    monkeypatch.setattr("library.sizes", {})
    monkeypatch.setattr("chinese.under_way", [])
    monkeypatch.setattr("translator._used_up", 0.0)


@pytest.fixture
def client():
    return TestClient(app, base_url=INTERLACE, client=PHONE, headers={"Authorization": f"Bearer {DEVICE_KEY}"})


@pytest.fixture
def headerless_client():
    return TestClient(app, base_url=INTERLACE, client=PHONE)


@pytest.fixture
def test_dir(tmp_path):
    """A temporary download directory with some video files and subdirectories."""
    (tmp_path / "Movies").mkdir(parents=True, exist_ok=True)
    (tmp_path / "Movies" / "test.mkv").write_text("mkv")
    (tmp_path / "tv.mp4").write_text("mp4")
    (tmp_path / "not-a-video.txt").write_text("text")
    return tmp_path


@pytest.fixture
def mock_download_dir(monkeypatch, test_dir):
    monkeypatch.setattr("app.config.DOWNLOAD_DIR", test_dir)
    monkeypatch.setattr("app.config.DOWNLOAD_DIR", test_dir, raising=False)
    return test_dir
