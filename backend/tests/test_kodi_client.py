"""The line to Kodi: messages with nothing between them, over a connection that comes and goes."""

import asyncio

import pytest

import kodi_client
from kodi_client import Kodi, KodiAway, KodiRefused, as_seconds, as_time, messages

from .fake_kodi import FakeKodi, until


@pytest.fixture
async def kodi(monkeypatch):
    monkeypatch.setattr(kodi_client, "AGAIN", 0.02)
    kodi = FakeKodi()
    monkeypatch.setattr(kodi_client, "PORT", await kodi.start())
    yield kodi
    await kodi.close()


@pytest.fixture
async def line(kodi):
    line = Kodi()
    line.start()
    await until(lambda: not line.away)
    yield line
    await line.close()


async def read(*pieces: bytes) -> list[dict]:
    reader, heard = asyncio.StreamReader(), []

    async def listen():
        async for message in messages(reader):
            heard.append(message)

    task = asyncio.create_task(listen())
    for piece in pieces:
        reader.feed_data(piece)
        await asyncio.sleep(0.001)
    reader.feed_eof()
    await task
    return heard


@pytest.mark.parametrize(
    "pieces",
    [
        ['{"id":1,"a":"}{"}{"id":2}'],
        ['{"id":1,"a"', ':"}{"}{"i', 'd":2}'],
        ['{"id":1,"a":"}{"}\n', '\n {"id":2}\n'],
    ],
)
async def test_messages_come_in_any_pieces(pieces):
    assert await read(*(piece.encode() for piece in pieces)) == [{"id": 1, "a": "}{"}, {"id": 2}]


async def test_a_letter_may_be_cut_in_two():
    text = '{"label":"片"}'.encode()
    assert await read(text[:11], text[11:]) == [{"label": "片"}]


@pytest.mark.parametrize("seconds", [0, 59.999, 3723.045, 36000])
def test_times(seconds):
    assert as_seconds(as_time(seconds)) == pytest.approx(seconds)


async def test_an_answer_and_a_refusal(kodi, line):
    assert await line.call("Application.SetVolume", volume=30) == 30
    with pytest.raises(KodiRefused, match="Player.PlayPause: Failed to execute method.") as refused:
        await line.call("Player.PlayPause", playerid=1, play=True)
    assert refused.value.method == "Player.PlayPause"


async def test_a_dropped_connection_ends_the_calls_and_comes_back(kodi, line):
    kodi.frozen = True
    call = asyncio.create_task(line.call("Application.SetVolume", volume=30))
    await asyncio.sleep(0.01)
    port = kodi_client.PORT
    await kodi.close()
    with pytest.raises(KodiAway):
        await call
    assert line.away
    with pytest.raises(KodiAway, match="Kodi isn't running"):
        await line.call("Application.SetVolume", volume=30)
    kodi.frozen = False
    await kodi.start(port)
    await until(lambda: not line.away)
    heard = [line.heard.get_nowait()[0] for _ in range(line.heard.qsize())]
    assert heard == ["connected", "lost", "connected"]


async def test_a_subtitle_is_loaded_for_the_video_that_is_on(kodi, line, tmp_path):
    video = tmp_path / "Film.mkv"
    video.touch()
    assert await line.playing_file() is None
    kodi.films[str(video)] = 100
    kodi.put_on(str(video))
    assert await line.playing_file() == str(video)
    # Kodi listed the folder when the video began.
    subtitle = video.with_name("Film.en.srt")
    subtitle.write_text("1\n")
    assert not await line.add_subtitle("/another.mkv", str(subtitle)) and kodi.calls == []
    assert await line.add_subtitle(str(video), str(subtitle))
    assert kodi.calls[-1] == ("Player.AddSubtitle", {"playerid": 1, "subtitle": str(subtitle)}) and kodi.shown == 0
