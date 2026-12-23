import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from unicodedata import normalize

import pytest

import config
from app import app
from subtitles import decode

from .conftest import DEVICE_KEY

VIDEO = "Paris.Texas.1984.mkv"
# One sentence in each of the encodings a subtitle comes in without saying which.
SENTENCES = {
    "gb18030": "他说他会在车站等我们。",
    "cp950": "他說他會在這裏等我們。",
    "big5hkscs": "佢話佢會喺車站等我哋。",
    "cp1252": "Il a dit qu’il nous attendrait à la gare.",
}


@pytest.fixture
def root(tmp_path):
    root = tmp_path.resolve() / "downloads"
    root.mkdir()
    return root


@pytest.fixture
def video(root):
    (root / VIDEO).write_bytes(b"film")
    return root / VIDEO


@pytest.fixture
def told(monkeypatch):
    told = []
    monkeypatch.setattr("events.changed", told.append)
    return told


# ---------- films ----------
def put(client, name, content=b"film", **options):
    return client.put("/api/upload", params={"name": name}, content=content, **options)


def test_a_film_goes_up_as_it_is(client, root, told, monkeypatch):
    woken = []
    monkeypatch.setattr("library.wake", lambda: woken.append(True))
    film = os.urandom(3_000_000)
    seen = []

    def in_pieces():
        for start in range(0, len(film), 100_000):
            seen.append([path.name for path in root.iterdir() if not path.name.startswith(".")])
            yield film[start : start + 100_000]

    name = "Amélie & Co. 100% (2001).mkv"
    response = put(client, name, in_pieces())
    assert (response.status_code, response.json()) == (200, {"ok": True, "filename": name})
    assert (root / name).read_bytes() == film
    assert [path.name for path in root.iterdir()] == [name]
    # Until it is whole nobody sees it.
    assert not any(seen)
    assert told == ["catalog"] and woken == [True]


@pytest.mark.parametrize(
    "name", ["", "film.txt", "film", ".hidden.mkv", "../film.mkv", "a/film.mkv", "/film.mkv", "sample.mkv", "nul\0.mkv"]
)
def test_only_what_the_catalog_would_show_goes_up(client, root, name):
    response = put(client, name)
    assert (response.status_code, response.json()) == (422, {"detail": "Only videos can be uploaded"})
    assert list(root.iterdir()) == []


def test_a_name_has_to_fit(client, root):
    assert put(client, "é" * 125 + ".mkv").status_code == 200
    response = put(client, "é" * 126 + ".mkv")
    assert (response.status_code, response.json()) == (422, {"detail": "That name is too long"})


def test_a_film_that_is_there_is_never_replaced(client, video, root):
    taken = (409, {"detail": f"{VIDEO} is already there"})
    response = put(client, VIDEO, b"another film")
    assert (response.status_code, response.json()) == taken

    def meanwhile():
        yield b"first "
        (root / "Late.2020.mkv").write_bytes(b"came by another way")
        yield b"second"

    assert put(client, "Late.2020.mkv", meanwhile()).status_code == 409
    assert {path.name: path.read_bytes() for path in root.iterdir()} == {
        VIDEO: b"film",
        "Late.2020.mkv": b"came by another way",
    }


def test_a_film_that_does_not_fit_is_refused(client, root, monkeypatch):
    full = (507, {"detail": "The disk is full"})
    monkeypatch.setattr("app.shutil.disk_usage", lambda path: SimpleNamespace(free=10))
    response = put(client, VIDEO, b"eleven byte")
    assert (response.status_code, response.json()) == full

    def no_space(path, target):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("app.os.link", no_space)
    response = put(client, VIDEO, b"ten  bytes")
    assert (response.status_code, response.json()) == full
    assert list(root.iterdir()) == []


async def call(key: str | None, receive) -> list[dict]:
    """A PUT of a film whose body comes from `receive`."""
    sent = []

    async def send(message):
        sent.append(message)

    headers = [(b"authorization", f"Bearer {key}".encode()), (b"content-length", b"1000")]
    await app(
        {"type": "http", "method": "PUT", "path": "/api/upload", "query_string": f"name={VIDEO}".encode()}
        | {"headers": headers, "client": ("192.168.1.158", 50000), "scheme": "http", "http_version": "1.1"},
        receive,
        send,
    )
    return sent


async def test_a_stranger_sends_nothing(root):
    async def receive():
        pytest.fail("The body was read")

    assert (await call("unknown", receive))[0]["status"] == 401


async def test_an_upload_that_breaks_off_leaves_nothing(root, told):
    messages = [
        {"type": "http.request", "body": b"half a film", "more_body": True},
        {"type": "http.disconnect"},
    ]
    before = []

    async def receive():
        before.append(len(list(root.iterdir())))
        return messages.pop(0)

    assert (await call(DEVICE_KEY, receive))[0]["status"] == 400
    assert before == [1, 1] and list(root.iterdir()) == [] and told == []


async def test_an_upload_that_stands_still_is_given_up(root, monkeypatch):
    monkeypatch.setattr("app.UPLOAD_IDLE", 0.05)
    messages = [{"type": "http.request", "body": b"half a film", "more_body": True}]

    async def receive():
        if messages:
            return messages.pop()
        await asyncio.Event().wait()

    assert (await call(DEVICE_KEY, receive))[0]["status"] == 400
    assert list(root.iterdir()) == []


async def test_a_restart_takes_away_what_was_half_sent(root, video, monkeypatch, tmp_path):
    (root / ".upload-0123.part").write_bytes(b"half a film")
    monkeypatch.setattr(config, "UPLOAD_TMP_DIR", tmp_path / "upload-tmp")
    async with app.router.lifespan_context(app):
        assert list(root.iterdir()) == [video]


# ---------- subtitles ----------
@pytest.fixture
def tv(monkeypatch):
    """What plays on the TV, and what it was given to show."""
    tv = SimpleNamespace(playing=None, shown=[], away=False)

    async def playing_file():
        if tv.away:
            raise OSError("Kodi unavailable")
        return tv.playing

    async def add_subtitle(video, subtitle):
        if tv.away:
            raise OSError("Kodi unavailable")
        tv.shown.append((video, subtitle))
        return video == tv.playing

    monkeypatch.setattr("app.kodi.playing_file", playing_file)
    monkeypatch.setattr("app.kodi.add_subtitle", add_subtitle)
    return tv


def send(client, name, content=b"1\n00:00:01,000 --> 00:00:02,000\nHello\n", video=None):
    data = {"video_path": str(video)} if video else {}
    return client.post("/api/upload/subtitle", data=data, files={"file": (name, content)})


def test_a_subtitle_goes_beside_its_video(client, video, tv, told):
    tv.playing = str(video)
    path = video.with_name("Paris.Texas.1984.en.srt")
    response = send(client, "en.srt", b"Hello", video)
    assert response.json() == {
        "ok": True,
        "filename": path.name,
        "path": str(path),
        "label": "en",
        "activated": True,
    }
    assert path.read_bytes() == b"Hello"
    assert tv.shown == [(str(video), str(path))]
    assert told == ["catalog"]

    # It stays when Kodi is away.
    tv.away = True
    response = send(client, "zh.srt", b"Hello", video)
    assert (response.status_code, response.json()["activated"]) == (200, False)
    [title] = client.get("/api/catalog").json()["titles"]
    assert [subtitle["label"] for subtitle in title["files"][0]["subtitles"]] == ["en", "zh"]


def test_the_same_language_again_replaces_it(client, video, tv):
    for name, content in (("en.srt", b"first"), ("zh.srt", b"other"), ("Another.Release.en.ass", b"second")):
        assert send(client, name, content, video).status_code == 200
    kept = {path.name: path.read_bytes() for path in video.parent.iterdir() if path != video}
    assert kept == {"Paris.Texas.1984.en.ass": b"second", "Paris.Texas.1984.zh.srt": b"other"}


@pytest.mark.parametrize(
    ("name", "label"),
    [
        ("Paris.Texas.1984.srt", ""),
        ("Paris.Texas.1984.zh.srt", "zh"),
        ("Paris.Texas.1984-forced.en.srt", "forced.en"),
        # A year more, and it is another film's.
        ("Paris.Texas.19845.srt", "Paris.Texas.19845"),
        ("2_English.srt", "English"),
        ("Paris, Texas zh-Hans.ass", "zh-Hans"),
        ("Paris.Texas.1080p.chs&eng.ass", "chs&eng"),
        ("[FANSUB] Paris Texas.简体&英文.ass", "简体&英文"),
        ("Another.Release-GROUP.srt", "Another.Release-GROUP"),
        ("subtitle.srt", "subtitle"),
    ],
)
def test_a_subtitle_is_labelled_by_its_name(client, video, tv, name, label):
    response = send(client, name, video=video).json()
    assert response["label"] == label
    [title] = client.get("/api/catalog").json()["titles"]
    [found] = title["files"][0]["subtitles"]
    assert (found["label"], found["path"]) == (label, response["path"])


def test_names_from_a_phone_are_written_as_everywhere_else(client, root, tv):
    film, subtitle = "Amélie.2001.mkv", "Amélie.2001.zh.srt"
    assert put(client, normalize("NFD", film)).json()["filename"] == film
    assert put(client, normalize("NFD", film)).status_code == 409
    response = send(client, normalize("NFD", subtitle), video=root / film).json()
    assert (response["filename"], response["label"]) == (subtitle, "zh")
    assert sorted(path.name for path in root.iterdir()) == [film, subtitle]


def test_a_long_name_is_cut_to_what_a_file_can_have(client, root, tv):
    long = root / f"{'Film' * 50}.2020.mkv"
    long.write_bytes(b"film")
    response = send(client, "字" * 80 + ".srt", video=long)
    assert response.status_code == 200
    assert response.json()["label"] == "字" * 15


def test_without_a_video_it_is_for_what_plays(client, video, tv, told):
    tv.playing = str(video)
    assert send(client, "en.srt").json()["path"] == str(video.with_name("Paris.Texas.1984.en.srt"))
    assert told == ["catalog"]

    tv.playing = "http://127.0.0.1:8000/api/stream/relay/abc"
    old = config.DATA_DIR / "subtitles" / "old.srt"
    old.parent.mkdir(parents=True)
    old.write_text("old")
    os.utime(old, (0, 0))
    response = send(client, "../Show.zh.ass", b"[Script Info]\n").json()
    kept = Path(response["path"])
    assert kept.parent == old.parent and kept.name.endswith(".Show.zh.ass") and kept.name == response["filename"]
    assert kept.read_bytes() == b"[Script Info]\n"
    assert (response["label"], response["activated"]) == ("zh", True)
    assert not old.exists()
    assert told == ["catalog"]


def test_what_cannot_be_kept_says_why(client, video, tv):
    def refused(*arguments, **options):
        response = send(client, *arguments, **options)
        return response.status_code, response.json()["detail"]

    assert refused("subs.txt", video=video) == (400, "Only .srt, .ass, .ssa and .vtt files are subtitles")
    assert refused("en.srt", bytes(range(256)) * 4, video) == (400, "There is no text in that file")
    assert refused("en.srt", video=video.with_name("Missing.mkv")) == (404, "Video not found")
    assert refused("en.srt", video="/etc/passwd")[0] == 403
    assert refused("en.srt") == (409, "Nothing is playing")
    tv.away = True
    assert refused("en.srt") == (503, "Kodi isn't running")
    assert list(video.parent.iterdir()) == [video]


@pytest.mark.parametrize("encoding", SENTENCES)
@pytest.mark.parametrize("english", [0, 500])
def test_a_subtitle_is_read_in_its_encoding(encoding, english):
    lines = ["Close the door, it's cold."] * english + [SENTENCES[encoding]]
    text = "".join(f"{n}\r\n00:00:01,000 --> 00:00:02,000\r\n{line}\r\n\r\n" for n, line in enumerate(lines, 1))
    assert decode(text.encode(encoding)) == text


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "utf-32"])
def test_unicode_needs_no_guess(encoding):
    text = f"[Script Info]\r\nTitle: Paris, Texas\r\n[Events]\r\nDialogue: 0,0:01:30.00,,,{SENTENCES['gb18030']}\r\n"
    assert decode(text.encode(encoding)) == text


@pytest.mark.parametrize("content", [b"\xff\xfe\x00", b"a\0b", bytes(range(256)) * 4])
def test_what_is_no_text_is_refused(content):
    with pytest.raises(UnicodeError):
        decode(content)
