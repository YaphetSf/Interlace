"""What the hub is asked, what is taken of its answers, and what becomes of those that break off."""

import json
from types import SimpleNamespace

import httpx
import pytest
from pytest_httpx import IteratorStream

import config
import translator
from translator import Away, translate

FILM = {"title": "Harbour Office", "year": 2011, "season": 3, "episode": 5, "name": "Fog Procedure"}
FILM |= {"overview": None, "cast": ["Orsolya Kender as Mags"]}
LINES = ["Is it always this quiet?", "It's Tuesday.", "- Tea?\n- No.", "Fine."]
CHINESE = {0: "一直都这么安静吗？", 1: "今天周二", 2: "- 喝茶吗\n- 不了", 3: "行吧"}
MODEL, DONE = {"model": "Opus 5.6"}, {"done": True}


@pytest.fixture(autouse=True)
def hub(monkeypatch):
    monkeypatch.setattr(config, "HUB_URL", "http://hub:9091")
    monkeypatch.setattr(config, "HUB_KEY", "a key")
    monkeypatch.setattr(translator, "AGAIN", 0)


def chinese(*numbers):
    return {"lines": {str(number): CHINESE[number] for number in numbers}}


def written(*news):
    """A line for each, as the hub writes them."""
    return b"".join(json.dumps(line, ensure_ascii=False).encode() + b"\n" for line in news)


class BreaksOff(httpx.AsyncByteStream):
    """An answer whose connection goes after these lines."""

    def __init__(self, *news):
        self.sent = written(*news)

    async def __aiter__(self):
        yield self.sent
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")


def answers(httpx_mock, *streams):
    for stream in streams:
        httpx_mock.add_response(stream=stream if isinstance(stream, BreaksOff) else IteratorStream([written(*stream)]))


def asked(httpx_mock):
    return [json.loads(request.content) for request in httpx_mock.get_requests()]


async def ask(given=None, hear=lambda share: None):
    return await translate(FILM, "eng", LINES, given or {}, hear)


async def test_a_film_goes_out_whole_and_comes_back_line_by_line(httpx_mock):
    data = written(MODEL, chinese(0), {}, chinese(2, 3), DONE)
    # They come in whatever pieces the network makes of them, also in the middle of a character.
    httpx_mock.add_response(stream=IteratorStream([data[at : at + 7] for at in range(0, len(data), 7)]))
    shares = []
    assert await ask({1: "周二嘛"}, shares.append) == ({0: CHINESE[0], 2: CHINESE[2], 3: CHINESE[3]}, "Opus 5.6")
    assert shares == [pytest.approx(1 / 3), 1]
    request = httpx_mock.get_request()
    assert (request.method, str(request.url)) == ("POST", "http://hub:9091/api/translation")
    assert request.headers["Authorization"] == "Bearer a key"
    assert json.loads(request.content) == {"film": FILM, "language": "eng", "lines": LINES, "given": {"1": "周二嘛"}}
    # It may be silent for as long as it takes to be sure that it is gone.
    assert request.extensions["timeout"]["read"] == 60


async def test_only_what_was_asked_for_is_taken(httpx_mock):
    odd = {
        "lines": {"1": "今天周三", "7": "没有这一行", "-1": "也没有", "two": "二", "0": "  ", "2": None, "3": ["行"]}
    }
    answers(httpx_mock, (MODEL, odd, ["no"], chinese(0), DONE), (MODEL, chinese(2, 3), DONE))
    assert await ask({1: "周二嘛"}) == ({0: CHINESE[0], 2: CHINESE[2], 3: CHINESE[3]}, "Opus 5.6")


async def test_a_line_ends_only_where_the_hub_ends_it(httpx_mock):
    answers(httpx_mock, (MODEL, chinese(0, 1, 2), {"lines": {"3": "行\u2028吧\x85"}}, DONE))
    assert (await ask())[0][3] == "行\u2028吧"


@pytest.mark.parametrize("again", [(MODEL, chinese(2, 3), DONE), BreaksOff(MODEL, chinese(2, 3))])
async def test_the_rest_of_what_breaks_off_is_asked_for_once_more(httpx_mock, again):
    answers(httpx_mock, BreaksOff(MODEL, chinese(0)), again)
    shares = []
    assert await ask({1: "周二嘛"}, shares.append) == ({0: CHINESE[0], 2: CHINESE[2], 3: CHINESE[3]}, "Opus 5.6")
    assert [body["given"] for body in asked(httpx_mock)] == [{"1": "周二嘛"}, {"0": CHINESE[0], "1": "周二嘛"}]
    assert shares == [pytest.approx(1 / 3), 1]


async def test_what_has_come_is_not_lost_when_it_breaks_off_again(httpx_mock):
    answers(httpx_mock, (MODEL, chinese(0), {"error": "The model stopped answering"}), BreaksOff(MODEL, chinese(1)))
    with pytest.raises(Away, match="peer closed") as away:
        await ask()
    assert (away.value.lines, away.value.by, away.value.until) == ({0: CHINESE[0], 1: CHINESE[1]}, "Opus 5.6", None)


async def test_a_model_that_was_at_work_for_nothing_is_told_from_none(httpx_mock):
    answers(httpx_mock, (MODEL, {}, {"error": "The model stopped answering"}), ({"error": "Nobody is there"},))
    for by in ("Opus 5.6", None):
        with pytest.raises(Away) as away:
            await ask()
        assert (away.value.lines, away.value.by) == ({}, by)


@pytest.mark.parametrize(
    ("answer", "words"),
    [
        (
            {"status_code": 503, "json": {"error": "Another translation is under way"}},
            "Another translation is under way",
        ),
        ({"status_code": 401, "json": {"detail": "device key required"}}, "device key required"),
        ({"status_code": 502, "html": "<h1>Bad gateway</h1>"}, "HTTP 502"),
        ({"stream": IteratorStream([written(MODEL, {}, {"error": "Claude Code did not start"})])}, "did not start"),
        ({"stream": IteratorStream([written(MODEL, DONE)])}, "left lines out"),
        ({"stream": IteratorStream([written(MODEL, {})])}, "broke off"),
        ({"stream": IteratorStream([b"<html>\n"])}, "JSONDecodeError"),
        ({"stream": BreaksOff(MODEL)}, "peer closed"),
        (httpx.ConnectError("All connection attempts failed"), "ConnectError"),
        (httpx.ReadTimeout(""), "ReadTimeout"),
    ],
)
async def test_without_an_answer_it_is_away_at_once(httpx_mock, answer, words):
    if isinstance(answer, Exception):
        httpx_mock.add_exception(answer)
    else:
        httpx_mock.add_response(**answer)
    with pytest.raises(Away, match=words) as away:
        await ask()
    assert away.value.lines == {} and len(httpx_mock.get_requests()) == 1


async def test_it_is_left_alone_until_it_has_something_to_give_again(httpx_mock, monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(translator, "time", SimpleNamespace(time=lambda: clock.now))
    spent = {"error": "Claude's allowance is used up", "until": 9000}
    answers(httpx_mock, (MODEL, chinese(0), spent))
    for lines in ({0: CHINESE[0]}, {}):
        with pytest.raises(Away, match="allowance is used up") as away:
            await ask()
        assert (away.value.until, away.value.lines) == (9000, lines)
    assert len(httpx_mock.get_requests()) == 1
    clock.now = 9000
    # It says next Friday, but that may change before.
    answers(httpx_mock, (spent | {"until": 900_000},), (MODEL, chinese(0, 1, 2, 3), DONE))
    with pytest.raises(Away) as away:
        await ask()
    assert away.value.until == 9000 + 86400
    clock.now += 86400
    assert await ask() == (CHINESE, "Opus 5.6")


@pytest.mark.parametrize("missing", ["HUB_URL", "HUB_KEY"])
async def test_without_a_hub_it_is_always_away(monkeypatch, missing):
    monkeypatch.setattr(config, missing, "")
    with pytest.raises(Away, match="not set"):
        await ask()


async def test_an_address_that_is_none(monkeypatch):
    for address in ("hub:9091", "http://hub:port"):
        monkeypatch.setattr(config, "HUB_URL", address)
        with pytest.raises(Away):
            await ask()
