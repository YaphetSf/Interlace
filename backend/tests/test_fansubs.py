"""Which of other people's subtitles fits a film, out of a library that is made up here."""

import asyncio
import gzip
import hashlib
from dataclasses import replace
from random import Random
from urllib.parse import unquote

import httpx
import pytest

import fansubs
from cues import Cue, srt
from dialogue import Dialogue
from fansubs import Away, Film


def said(seed: int, count: int = 160, text: str = "You know what they said in room {}.") -> list[Cue]:
    """What is said in a film, at times no other seed's has."""
    random, time, cues = Random(seed), 20.0, []
    for number in range(count):
        time += random.uniform(2.5, 8)
        cues.append(Cue(round(time, 2), round(time + random.uniform(1, 2.4), 2), text.format(number)))
    return cues


def chinese(film: list[Cue], text: str = "他们说的话在第{}个房间里", under: bool = False) -> list[Cue]:
    return [
        Cue(cue.start, cue.end, text.format(number) + (f"\n{cue.text}" if under else ""))
        for number, cue in enumerate(film)
    ]


def moved(cues: list[Cue], shift: float, rate: float = 1) -> list[Cue]:
    return [Cue(cue.start * rate + shift, cue.end * rate + shift, cue.text) for cue in cues]


def apart(cues: list[Cue], film: list[Cue]) -> float:
    """How far the lines of the two are from each other, at most."""
    return max(abs(cue.start - line.start) for cue, line in zip(cues, film, strict=True))


EPISODE = Film("Harbour Office", 2011, 3, 5, "Harbour.Office.S03E05.1080p.mkv")
LINES, OTHERS = said(5), said(6)
DIALOGUE = Dialogue(LINES, LINES, "eng")
# The same without the words, as when its subtitles are pictures.
PICTURES = Dialogue([Cue(cue.start, cue.end, "") for cue in LINES], None, "eng")
# Another one's words for the same.
SECOND = "第{}个房间里的人都说了些什么"


class Services:
    """The two, as they answer."""

    def __init__(self):
        # What there is by what is asked for: what each file is called, and its cues, what is in it, what happens when it
        # is asked for, or an address of its own.
        self.library: dict[str, list[tuple[str, list[Cue] | bytes | httpx.Response | Exception | str]]] = {}
        self.opensubtitles: dict[str, list[tuple[str, list[Cue]]]] = {}
        # What happens when these are asked for, one after the other.
        self.trouble: dict[str, list[httpx.Response | Exception]] = {}
        self.asked: list[str] = []
        self.files: dict[str, httpx.Response | Exception] = {}

    def answer(self, request: httpx.Request) -> httpx.Response:
        address = str(request.url)
        if address in self.files:
            return self.happen(self.files[address])
        if address.startswith("https://api-shoulei-ssl.xunlei.com/oracle/subtitle?"):
            name, give = request.url.params["name"], self.rows_of_the_library
        else:
            assert address.startswith("https://rest.opensubtitles.org/search/")
            assert request.headers["User-Agent"] == "TemporaryUserAgent"
            name, give = unquote(address.removeprefix("https://rest.opensubtitles.org/search/")), self.rows_of_the_other
        self.asked.append(name)
        if trouble := self.trouble.get(name):
            return self.happen(trouble.pop(0))
        return httpx.Response(200, json=give(name))

    def rows_of_the_library(self, name: str) -> dict:
        rows = []
        for called, content in self.library.get(name, []):
            url = content if isinstance(content, str) else self.put("subtitle.v.geilijiasu.com", content)
            rows.append({"gcid": url[-44:-4], "url": url, "ext": "srt", "name": called, "languages": ["简体"], "mt": 5})
        return {"code": 0, "result": "ok", "data": rows}

    def rows_of_the_other(self, name: str) -> list[dict]:
        return [
            {"SubFileName": called, "SubDownloadLink": self.put("dl.opensubtitles.org", content, gzip.compress)}
            | {"SubFormat": "srt", "MovieYear": "2011", "SubDownloadsCnt": str(1000 - number)}
            for number, (called, content) in enumerate(self.opensubtitles.get(name, []))
        ]

    def put(self, host: str, content: list[Cue] | bytes | httpx.Response | Exception, pack=bytes) -> str:
        if isinstance(content, list):
            content = srt(content).encode()
        known_by = hashlib.sha1(content if isinstance(content, bytes) else repr(content).encode()).hexdigest()
        address = f"https://{host}/{known_by}.srt"
        self.files[address] = httpx.Response(200, content=pack(content)) if isinstance(content, bytes) else content
        return address

    def happen(self, what: httpx.Response | Exception) -> httpx.Response:
        if isinstance(what, Exception):
            raise what
        return httpx.Response(what.status_code, content=what.content)


@pytest.fixture
def services(httpx_mock):
    services = Services()
    httpx_mock.add_callback(services.answer, is_reusable=True, is_optional=True)
    return services


@pytest.fixture
def here(monkeypatch):
    """The comparing goes on in this process, which is quicker."""

    async def judged(judge, files, dialogue, hear):
        return judge(files, dialogue, hear)

    monkeypatch.setattr(fansubs, "_aside", judged)


async def find(film: Film = EPISODE, dialogue: Dialogue = DIALOGUE, hear=lambda _: None):
    return await fansubs.find(film, dialogue, hear)


# ---------- which one ----------
async def test_one_that_is_early_and_runs_faster_is_found(services, here):
    # Half of the way is for the first name, and half of that for the comparing.
    far = []
    services.library["Harbour Office S03E05"] = [
        ("Harbour.Office.S03E06.srt", chinese(OTHERS)),
        ("Harbour.Office.S03E05.srt", moved(chinese(LINES, under=True), 31.4, 23.976 / 25)),
    ]
    found = await find(hear=far.append)
    assert apart(found.cues, LINES) < 0.01 and found.by is None
    assert found.cues[7].text == "他们说的话在第7个房间里"
    assert found.cues[7].under == "You know what they said in room 7."
    assert services.asked == ["Harbour Office S03E05"]
    assert far == [0.125, 0.25, 0.375, 0.5]


async def test_what_most_people_have_uploaded_wins(services, here):
    first, second = chinese(moved(LINES, 0.1)), chinese(LINES, SECOND)
    services.library["Harbour Office S03E05"] = [("a.srt", second), ("b.srt", first), ("c.srt", moved(first, 5))]
    assert (await find()).cues[0].text == first[0].text
    # Of two that are as many it is the one with the better times.
    late = [Cue(cue.start + (0.6 if number % 4 == 0 else 0), cue.end + 1, cue.text) for number, cue in enumerate(first)]
    services.library["Harbour Office S03E05"] = [("b.srt", late), ("a.srt", second)]
    assert (await find()).cues[0].text == second[0].text


async def test_the_one_with_the_films_words_under_it_is_taken(services, here):
    english, french = chinese(LINES, under=True), chinese(said(5, text="Vous savez ce qu'on a dit là {}."), under=True)
    services.library["Harbour Office S03E05"] = [("a.srt", chinese(LINES)), ("b.srt", english), ("c.srt", french)]
    under = {"eng": "You know what they said in room 3.", None: "You know what they said in room 3."}
    for language, words in (under | {"fre": "Vous savez ce qu'on a dit là 3."}).items():
        found = await find(dialogue=replace(PICTURES, language=language))
        assert (found.cues[3].text, found.cues[3].under) == ("他们说的话在第3个房间里", words)
    assert (await find()).cues[3].under == under["eng"]
    # Good times count for more when the words are known, and another language is of no use then.
    late = [replace(cue, start=cue.start + (0.4 if number % 4 == 0 else 0)) for number, cue in enumerate(english)]
    services.library["Harbour Office S03E05"] = [("a.srt", chinese(LINES)), ("b.srt", late), ("c.srt", french)]
    assert (await find()).cues[4] == Cue(LINES[4].start, LINES[4].end, "他们说的话在第4个房间里")
    assert (await find(dialogue=PICTURES)).cues[4].under == "You know what they said in room 4."


@pytest.mark.parametrize(
    "wrong",
    [
        chinese(OTHERS),
        # Another cut, which has a scene more in the middle.
        [*chinese(LINES)[:90], *moved(chinese(LINES)[90:], 45)],
        # Only every second line, or only the beginning.
        chinese(LINES)[::2],
        chinese(LINES)[:105],
        chinese(said(5, 99)),
        chinese(LINES, "他們說的話在第{}個房間裡"),
        # As machines translate.
        chinese(LINES, "他们说的话在第{}个房间里。"),
        chinese(LINES, "他们说\ufffd\ufffd在第{}个房间里"),
        LINES,
        b"\0\1\2\3" * 500,
    ],
    ids=["another", "cut", "half", "beginning", "short", "traditional", "machine", "broken", "english", "no text"],
)
async def test_what_does_not_belong_to_the_film_is_not_taken(services, here, wrong):
    services.library["Harbour Office S03E05"] = [("a.srt", wrong)]
    assert await find() is None


async def test_a_film_without_a_subtitle_is_matched_by_its_sound(services, here):
    film = said(5, 200)
    levels = [-60.0] * int((film[-1].end + 60) * 20)
    for cue in film:
        for at in range(int(cue.start * 20), int(cue.end * 20)):
            levels[at] = -25.0
    heard = Dialogue(None, None, "eng", sound=levels)
    services.library["Harbour Office S03E05"] = [
        ("another.srt", chinese(said(6, 200))),
        ("cut.srt", [*chinese(film)[:110], *moved(chinese(film)[110:], 45)]),
        ("beginning.srt", chinese(film)[:120]),
    ]
    assert await find(dialogue=heard) is None
    # One that leaves out some of it has the same text as the whole.
    services.library["Harbour Office S03E05"] += [
        (f"{name}.srt", moved(chinese(film), -12, 25 / 23.976)[::step]) for name, step in (("some", 3), ("all", 1))
    ]
    found = await find(dialogue=heard)
    assert apart(found.cues, film) < 0.3
    # Nothing tells whether it fits one that says nothing.
    services.asked.clear()
    assert await find(dialogue=Dialogue(None, None, "eng")) is None and not services.asked


# ---------- whose it is ----------
async def test_what_its_maker_says_goes(services, here):
    talk = chinese(LINES)
    # Somebody does speak of a translation.
    talk[8] = Cue(talk[8].start, talk[8].end, "我是翻译 在网上下载的")
    end = LINES[-1].end
    with_credits = [
        Cue(1, 4, "星空字幕组\n翻译：阿明 校对：小红"),
        Cue(1.2, 4, "阿明"),
        Cue(5, 9, "本字幕仅供学习交流 严禁用于商业用途"),
        Cue(10, 12, "海港办公室"),
        *talk,
        # An advertisement over what is said.
        Cue(LINES[20].start, LINES[20].end, "更多字幕请访问 www.example.com"),
        Cue(end + 5, end + 9, "想加入我们 请加QQ群123456"),
    ]
    services.library["Harbour Office S03E05"] = [("a.srt", with_credits)]
    found = await find()
    assert [cue.text for cue in found.cues] == ["海港办公室", *(cue.text for cue in talk)]
    assert found.by == "星空字幕组"


@pytest.mark.parametrize(
    ("names", "by"),
    [
        (["Harbour.Office.S03E05.srt"], None),
        (["Harbour.Office.S03E05.YYeTs.srt"], "人人影视"),
        (["海港办公室.S03E05.FIX字幕侠.srt"], "FIX字幕侠"),
        (["[深影字幕组]Harbour.Office.S03E05.srt"], "深影字幕组"),
        (["【晨光字幕组】Harbour.Office.S03E05.srt"], "晨光字幕组"),
        (["a.srt", "Harbour.Office.S03E05.人人影视.srt", "【晨光字幕组】b.srt", "c.人人影视.srt"], "人人影视"),
    ],
)
async def test_its_makers_name_is_the_one_people_know(services, here, names, by):
    services.library["Harbour Office S03E05"] = [
        (name, moved(chinese(LINES), number)) for number, name in enumerate(names)
    ]
    assert (await find()).by == by


# ---------- asking the library ----------
@pytest.mark.parametrize(
    ("film", "names"),
    [
        (
            EPISODE,
            ["Harbour Office S03E05", "Harbour.Office.S03E05.1080p", "Harbour Office S03E04", "Harbour Office S03E06"],
        ),
        (Film("Fog", 1980, None, 1, "Fog 01.mkv"), ["Fog S01E01", "Fog 01", "Fog S01E02"]),
        (Film("Fog", 1980, None, None, "Fog.1980.720p.mkv"), ["Fog 1980", "Fog.1980.720p"]),
        (Film("Fog", None, None, None, "Fog.720p.mkv"), ["Fog", "Fog.720p"]),
    ],
)
async def test_what_it_is_asked_for(services, here, film, names):
    assert await find(film) is None
    # It may say that there is nothing for no reason.
    assert services.asked == [name for name in names for _ in range(3)]


async def test_an_episode_can_have_the_number_of_the_next(services, here):
    right, wrong = ("Harbour.Office.S03E06.srt", chinese(LINES)), ("Harbour.Office.S03E05.srt", chinese(OTHERS))
    services.library = {"Harbour Office S03E05": [wrong], "Harbour Office S03E06": [wrong, right]}
    far = []
    assert apart((await find(hear=far.append)).cues, LINES) < 0.01
    assert far == sorted(far) and far[-1] < 1


async def test_a_library_that_does_not_answer_is_away(services, here):
    slow, broken, nonsense = httpx.ReadTimeout("slow"), httpx.Response(502), httpx.Response(200, content=b"<html>")
    services.library["Harbour Office S03E05"] = [("a.srt", chinese(LINES))]
    services.trouble["Harbour Office S03E05"] = [slow, broken, nonsense]
    with pytest.raises(Away):
        await find()
    # It answers the next time, but its files are not there.
    services.library["Harbour Office S03E05"] = [("a.srt", slow), ("b.srt", broken)]
    with pytest.raises(Away):
        await find()
    assert services.asked == ["Harbour Office S03E05"] * 4


async def test_files_that_cannot_be_had_are_passed_over(services, here, monkeypatch):
    monkeypatch.setattr(fansubs, "_LARGEST", 20_000)
    services.library["Harbour Office S03E05"] = [
        ("slow.srt", httpx.ReadTimeout("slow")),
        ("gone.srt", httpx.Response(404)),
        # Nobody is asked for a file there.
        ("elsewhere.srt", "https://elsewhere.example/a.srt"),
        ("large.srt", [*chinese(LINES, SECOND), Cue(2000, 2001, "很长的一句话" * 1000)]),
        ("right.srt", chinese(LINES)),
    ]
    assert (await find()).cues[0].text == "他们说的话在第0个房间里"


# ---------- the film's own words ----------
async def test_the_words_come_out_of_a_subtitle_in_both_languages(services, here):
    services.library["Harbour Office S03E05"] = [
        ("chinese.srt", chinese(LINES)),
        ("both.srt", moved([Cue(1, 3, "翻译：阿明\nSubtitles by somebody"), *chinese(LINES, under=True)], 12)),
    ]
    words = await fansubs.words(EPISODE, PICTURES)
    assert apart(words, LINES) < 0.01 and [cue.text for cue in words] == [cue.text for cue in LINES]
    assert services.asked == ["Harbour Office S03E05"]
    # A film that does not say what it is in is taken for an English one.
    assert await fansubs.words(EPISODE, replace(PICTURES, language=None)) == words
    # When the film has nothing but its own Chinese that has the times.
    own = chinese(LINES, SECOND)
    assert await fansubs.words(EPISODE, Dialogue(own, None, "eng", own=own)) == words


async def test_words_in_another_language_come_from_opensubtitles(services, here):
    french = said(5, text="Vous savez ce qu'on a dit dans la chambre {}.")
    path = "episode-5/query-harbour office/season-3/sublanguageid-fre"
    services.opensubtitles[path] = [("wrong.srt", OTHERS), ("english.srt", LINES), ("right.srt", moved(french, 2))]
    words = await fansubs.words(EPISODE, Dialogue(PICTURES.times, None, "fre"))
    assert apart(words, french) < 0.01 and words[0].text == french[0].text
    assert services.asked == [path]
    # A film is told from others of its name by its year.
    services.opensubtitles["query-harbour office/sublanguageid-fre"] = services.opensubtitles[path]
    for year, count in ((2010, 160), (1980, 0)):
        film = Film("Harbour Office", year, None, None, "Harbour.Office.1080p.mkv")
        assert len(await fansubs.words(film, Dialogue(PICTURES.times, None, "fre")) or []) == count


async def test_words_nobody_has(services, here, caplog):
    services.library["Harbour Office S03E05"] = [("chinese.srt", chinese(LINES))]
    assert await fansubs.words(EPISODE, PICTURES) is None
    path = "episode-5/query-harbour office/season-3/sublanguageid-eng"
    assert services.asked[-1] == path and not caplog.records
    # It is old and may be gone for good, so nothing waits for it.
    services.trouble[path] = [httpx.ConnectError("gone")]
    assert await fansubs.words(EPISODE, PICTURES) is None
    assert "OpenSubtitles" in caplog.text


# ---------- a process of its own ----------
@pytest.fixture
def started(monkeypatch):
    started, begin = [], asyncio.create_subprocess_exec

    async def note(*command, **options):
        started.append(await begin(*command, **options))
        return started[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", note)
    return started


async def test_the_comparing_is_done_by_another_process(services, started):
    services.library["Harbour Office S03E05"] = [("a.srt", chinese(OTHERS)), ("b.人人影视.srt", chinese(LINES))]
    far = []
    found = await find(hear=far.append)
    assert apart(found.cues, LINES) < 0.01 and found.by == "人人影视"
    assert far == [0.125, 0.25, 0.375, 0.5]
    assert len(started) == 1 and started[0].returncode is not None


async def test_it_ends_when_nobody_waits_for_it(services, started):
    services.library["Harbour Office S03E05"] = [("a.srt", chinese(LINES))]
    finding = asyncio.create_task(find())
    while not started:
        await asyncio.sleep(0.01)
    finding.cancel()
    await asyncio.gather(finding, return_exceptions=True)
    assert finding.cancelled() and started[0].returncode == -9
