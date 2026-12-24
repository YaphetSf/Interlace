"""Which Chinese subtitle a film has, and how one is made for every film without. What reads the films, looks for fansubs'
and translates is played here."""

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

import chinese
import config
import cues
import events
import fansubs
import library
import translator
from cues import Cue
from dialogue import Dialogue
from fansubs import Fansub
from store import database

from .conftest import probed, sound, track
from .fake_kodi import until

WORDS = [Cue(1, 3, "Is it always this quiet?"), Cue(4, 6, "It's Tuesday."), Cue(7, 9, "Fine.")]
CHINESE = ["一直都这么安静吗？", "今天周二", "行吧"]
# The same as a subtitle in Chinese only, and what it says with the film's own words under it.
ALONE = [Cue(word.start, word.end, line) for word, line in zip(WORDS, CHINESE, strict=True)]
BOTH = [f"{line}\n{word.text}" for word, line in zip(WORDS, CHINESE, strict=True)]


def srt(*lines):
    return cues.srt(Cue(at * 3 + 1, at * 3 + 3, line) for at, line in enumerate(lines))


def lines(subtitle):
    """What a subtitle file says, one after the other."""
    return [cue.text for cue in cues.read(subtitle.read_bytes())]


class Home:
    """A downloads folder with films in it, and what is found out about them."""

    def __init__(self, root: Path):
        self.root = root
        # What happened, one after the other: who was asked about which film.
        self.asked: list[tuple[str, str]] = []
        # What each finds for a film, by the name of its file. An exception is raised.
        self.said: dict[str, object] = {}
        self.fansubs: dict[str, object] = {}
        self.words: dict[str, object] = {}
        self.translated: dict[str, object] = {}
        # Which Chinese of its own each film was read with, one after the other, and the language TMDB has for it.
        self.own: list[int | Path | None] = []
        self.original: list[str | None] = []
        # What the translator was told, and the subtitles that `made` heard of.
        self.told: list[SimpleNamespace] = []
        self.made: list[tuple[Path, Path]] = []
        # Holds up whoever is about to be asked.
        self.go = asyncio.Event()
        self.go.set()
        self.clock = 1_000_000.0

    def film(self, name, *tracks, sounds=(sound("eng"),), age=0) -> Path:
        """Puts a film there that is `age` seconds old."""
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
        os.utime(path, (self.clock - age, self.clock - age))
        probed(path, *tracks, sounds=sounds)
        return path

    def file(self, path) -> dict:
        """As the catalog has it."""
        files = library.scan_title(path.relative_to(self.root).parts[0])["files"]
        return next(file for file in files if file["path"] == str(path))

    def answer(self, path) -> tuple:
        """Where its Chinese subtitle is from, by whom, and the name of its file or why there is none."""
        found = self.file(path)["chinese"]
        return found and (found["source"], found["by"], found["path"] and Path(found["path"]).name or found["error"])

    async def ask(self, whom, name, answers):
        self.asked.append((whom, name))
        await self.go.wait()
        answer = answers.get(name)
        if isinstance(answer, BaseException):
            raise answer
        return answer


@pytest.fixture
async def home(monkeypatch, tmp_path):
    root = (tmp_path / "films").resolve()
    root.mkdir()
    monkeypatch.setattr(config, "DOWNLOAD_DIR", root)
    monkeypatch.setattr(chinese, "LOOK", 0.005)
    home = Home(root)
    monkeypatch.setattr(chinese, "time", SimpleNamespace(**vars(time) | {"time": lambda: home.clock}))

    async def of(video, media, subtitles, original, hear, own=None):
        hear(0.5)
        home.own.append(own)
        home.original.append(original)
        said = Dialogue(WORDS, WORDS, "eng", own=None if own is None else ALONE)
        return await home.ask("dialogue", video.name, home.said) or said

    async def find(film, dialogue, hear):
        hear(0.5)
        return await home.ask("fansubs", film.name, home.fansubs)

    async def words(film, dialogue):
        return await home.ask("words", film.name, home.words)

    async def translate(film, language, lines, given, hear):
        home.told.append(SimpleNamespace(film=film, language=language, lines=lines, given=dict(given)))
        hear(0.4)
        name = f"{film['title']} {film['episode'] or ''}".strip()
        if answer := await home.ask("translator", name, home.translated):
            return answer
        return {number: CHINESE[number] for number in range(len(lines)) if number not in given}, "Opus 5.6"

    monkeypatch.setattr("dialogue.of", of)
    monkeypatch.setattr("fansubs.find", find)
    monkeypatch.setattr("fansubs.words", words)
    monkeypatch.setattr("translator.translate", translate)
    return home


@asynccontextmanager
async def at_work(home):
    """The service runs."""

    async def made(video, subtitle):
        home.made.append((video, subtitle))

    home.job = chinese._Job(library.scan, made)
    task = asyncio.create_task(home.job.run())
    yield home
    assert not task.done()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
async def running(home):
    async with at_work(home):
        yield home


async def at_rest(home):
    """It knows the catalog as it is, and nothing is left to do now."""

    def idle():
        waiting = all(item["stage"] == "waiting" for item in chinese.under_way)
        return waiting and home.job._work is None and home.job._seen == events.revision

    await until(idle)
    # The time of one may just have come.
    await asyncio.sleep(0.05)
    await until(idle)


# ---------- what a film has ----------


@pytest.mark.parametrize(
    ("found", "counts"),
    [
        (track(2, "chi"), True),
        (track(2, "zho"), True),
        (track(2, "zh-Hans"), True),
        (track(2, "yue"), True),
        (track(2, "cmn", codec="hdmv_pgs_subtitle"), True),
        (track(2, "chi", "Mandarin Chinese (Simplified)"), True),
        (track(2, "und", "简体中文"), True),
        (track(2, None, "中英双语"), True),
        (track(2, "eng", "CHS&ENG"), True),
        (track(2, None, "繁體"), True),
        (track(2, "eng", "English (SDH)"), False),
        (track(2, "eng", "英文（中国版）"), False),
        (track(2, "jpn", "日本語"), False),
        (track(2, None, None), False),
        # Those with only some of what is said.
        (track(2, "chi", forced=True), False),
        (track(2, "chi", "Forced"), False),
        (track(2, "chi", "Chinese (Director's Commentary)"), False),
    ],
)
async def test_which_tracks_are_a_chinese_subtitle(home, found, counts):
    film = home.film("Film.2020.mkv", track(1, "eng"), found)
    assert home.answer(film) == (("embedded", None, None) if counts else None)


@pytest.mark.parametrize(
    ("label", "counts"),
    [
        (".zh", True),
        ("-cn", True),
        (".chs&eng", True),
        ("_zh-Hant", True),
        (".zh.English", True),
        (".简体", True),
        (".Chinese", True),
        ("", False),
        (".en", False),
        (".English", False),
        (".sc", False),
        # Only what the film says in other languages.
        (".zh.forced", False),
    ],
)
async def test_which_names_tell_of_a_chinese_subtitle(home, label, counts):
    film = home.film("Film.2020/Film.2020.mkv")
    (film.parent / f"Film.2020{label}.srt").write_text(srt("Hello"))
    assert home.answer(film) == (("supplied", None, None) if counts else None)
    shown = chinese.choice(home.file(film))
    assert shown == ({"kind": "sidecar", "label": label[1:], "name": f"Film.2020{label}.srt"} if counts else None)


async def test_the_name_of_a_film_says_nothing_of_its_subtitle(home):
    film = home.film("The.Chinese.Lantern.2020/The.Chinese.Lantern.2020.mkv")
    (film.parent / "The.Chinese.Lantern.2020.en.srt").write_text(srt("Hello"))
    assert home.answer(film) is None


@pytest.mark.parametrize(
    "sounds", [(sound("chi"),), (sound("eng", default=False), sound("zh")), (sound("und", title="国语"),)]
)
async def test_a_film_in_chinese_needs_none(running, sounds):
    film = running.film("Film.2020.mkv", track(2, "chi"), sounds=sounds)
    events.changed("catalog")
    await at_rest(running)
    assert running.answer(film) is None and running.asked == [] and chinese.under_way == []


async def test_a_film_that_does_not_say_what_it_is_in_is_in_what_it_was_made_in(running):
    with database() as db:
        for name, language in (("Ours", "cn"), ("Theirs", "no"), ("Dubbed", "zh")):
            db.execute(
                "INSERT INTO matches (title_id, tmdb_id, title, metadata, looked_up) VALUES (?, 7, ?, ?, 0)",
                (f"{name}.2020.mkv", name, json.dumps({"language": language})),
            )
    ours, theirs = (running.film(f"{name}.2020.mkv", sounds=(sound(None),)) for name in ("Ours", "Theirs"))
    dubbed = running.film("Dubbed.2020.mkv", age=10)
    events.changed("catalog")
    await until(lambda: len(running.made) == 2)
    await at_rest(running)
    assert [video for video, _ in running.made] == [theirs, dubbed] and running.answer(ours) is None
    assert running.original == ["no", "zh"]


async def test_a_film_has_to_be_whole_and_looked_into(running, monkeypatch):
    coming, unknown = running.film("Coming.2020.mkv"), running.film("Unknown.2020.mkv")
    monkeypatch.setattr("library.arriving", {str(coming): 0.5})
    with database() as db:
        db.execute("DELETE FROM media WHERE path = ?", (str(unknown),))
    events.changed("catalog")
    await at_rest(running)
    assert running.answer(coming) is None is running.answer(unknown) and running.asked == [] == chinese.under_way
    library.arriving.clear()
    probed(unknown)
    events.changed("catalog")
    await until(lambda: running.answer(coming) and running.answer(unknown))


async def test_a_film_with_a_chinese_dub_needs_one(running):
    film = running.film("Film.2020.mkv", sounds=(sound("eng"), sound("chi", default=False)))
    events.changed("catalog")
    await until(lambda: running.answer(film))


async def test_an_extra_gets_none(running):
    episode = running.film("Show.S01/Show.S01E01.mkv")
    extra = running.film("Show.S01/Behind the scenes.mkv", track(2, "chi"))
    events.changed("catalog")
    await until(lambda: running.answer(episode))
    await at_rest(running)
    assert running.answer(extra) is None and {name for _, name in running.asked} == {"Show.S01E01.mkv", "Show 1"}


@pytest.mark.parametrize(
    ("tracks", "taken"),
    [
        (
            [
                track(2, "chi", "Traditional"),
                track(3, "chi"),
                track(4, "chi", "Simplified"),
                track(5, "chi", "简英双语"),
            ],
            5,
        ),
        ([track(2, "chi", "Traditional"), track(3, "chi"), track(4, "chi", "Simplified")], 4),
        ([track(2, "zh-TW"), track(3, "chi")], 3),
        ([track(2, "chi", "繁英双语"), track(3, "eng"), track(4, "chi", forced=True)], 2),
        ([track(2, "chi", "简体", codec="hdmv_pgs_subtitle"), track(3, "chi", "简体"), track(4, "chi", "简体")], 3),
        ([track(2, "chi", "简体", codec="hdmv_pgs_subtitle"), track(3, "chi", "繁体")], 2),
    ],
)
async def test_which_of_several_tracks_is_shown(home, tracks, taken):
    file = home.file(home.film("Film.2020.mkv", *tracks))
    language = next(entry["language"] for entry in tracks if entry["index"] == taken)
    assert chinese.choice(file) == {"kind": "stream", "index": taken, "language": language}


async def test_which_of_several_files_is_shown(home):
    film = home.film("Film.2020/Film.2020.mkv")
    assert chinese.choice(home.file(film)) is None
    for label in ("cht", "chs", "zh"):
        (film.parent / f"Film.2020.{label}.srt").write_text(srt("你好"))
    assert chinese.choice(home.file(film)) == {"kind": "sidecar", "label": "chs", "name": "Film.2020.chs.srt"}
    # What the film has goes before what came with it.
    probed(film, track(3, "chi"))
    assert chinese.choice(home.file(film)) == {"kind": "stream", "index": 3, "language": "chi"}


async def test_a_file_that_does_not_say_so_is_read_once(running, monkeypatch):
    read, inside = [], cues.read
    monkeypatch.setattr("cues.read", lambda raw: read.append(raw) or inside(raw))
    film = running.film("Film.2020/Film.2020.mkv")
    (film.parent / "Film.2020.en.srt").write_text(srt("Hello", "Is anybody there"))
    subtitle = film.parent / "Film.2020.srt"
    subtitle.write_text(srt("你好\nHello", "有人吗\nIs anybody there"))
    before = events.revision
    events.changed("catalog")
    await until(lambda: running.answer(film) == ("supplied", None, None))
    assert chinese.choice(running.file(film)) == {"kind": "sidecar", "label": "", "name": "Film.2020.srt"}
    # The phones hear of it, and the film needs nothing more.
    await until(lambda: events.revision == before + 2)
    await at_rest(running)
    assert running.asked == [] and len(read) == 2
    events.changed("catalog")
    await at_rest(running)
    assert len(read) == 2
    # Another one of the name counts anew.
    subtitle.write_text(srt("Good evening", "Nobody"))
    events.changed("catalog")
    await until(lambda: running.answer(film) == ("translated", "Opus 5.6", "Film.2020.zh.srt"))
    assert read[2] == subtitle.read_bytes()
    subtitle.unlink()
    events.changed("catalog")
    await until(lambda: str(subtitle) not in chinese.records())


async def test_a_file_that_can_not_be_read_holds_nobody_up(running, monkeypatch, caplog):
    monkeypatch.setattr("cues.read", lambda raw: 1 / 0)
    film = running.film("Film.2020/Film.2020.mkv")
    (film.parent / "Film.2020.en.srt").write_text(srt("Hello"))
    events.changed("catalog")
    await until(lambda: running.answer(film) == ("translated", "Opus 5.6", "Film.2020.zh.srt"))
    assert "Film.2020.en.srt can't be read" in caplog.text


# ---------- each source in turn ----------


async def test_a_fansubs_goes_before_a_translation(running, caplog):
    caplog.set_level("INFO")
    film = running.film("Film.2020/Film.2020.mkv")
    running.fansubs["Film.2020.mkv"] = Fansub(
        [Cue(1.2, 3, CHINESE[0]), Cue(4, 6, CHINESE[1]), Cue(7, 9, "好吧")], "霧港字幕组"
    )
    before = events.revision
    events.changed("catalog")
    await until(lambda: running.made)
    subtitle = film.parent / "Film.2020.zh.srt"
    assert running.answer(film) == ("fansub", "霧港字幕组", subtitle.name) and running.made == [(film, subtitle)]
    assert running.asked == [("dialogue", "Film.2020.mkv"), ("fansubs", "Film.2020.mkv")]
    assert [cue.text for cue in cues.read(subtitle.read_bytes())] == [
        f"{CHINESE[0]}\n{WORDS[0].text}",
        f"{CHINESE[1]}\n{WORDS[1].text}",
        f"好吧\n{WORDS[2].text}",
    ]
    assert chinese.choice(running.file(film)) == {"kind": "sidecar", "label": "zh", "name": subtitle.name}
    # Nothing else is left behind, and the catalog has changed once.
    assert sorted(path.name for path in film.parent.iterdir()) == ["Film.2020.mkv", subtitle.name]
    assert events.revision == before + 2
    assert "Film.2020.mkv: spoken in eng, 3 lines, 3 as text" in caplog.text
    assert "Film.2020.mkv: fansub by 霧港字幕组, after 0 s" in caplog.text


async def test_what_a_fansub_has_passed_over_is_translated(running):
    film = running.film("Film.2020/Film.2020.mkv")
    running.fansubs["Film.2020.mkv"] = Fansub([Cue(1, 3, CHINESE[0]), Cue(7, 9, CHINESE[2])], None)
    events.changed("catalog")
    await until(lambda: running.made)
    assert running.answer(film) == ("fansub", None, "Film.2020.zh.srt")
    [told] = running.told
    assert (told.language, told.lines) == ("eng", [word.text for word in WORDS])
    assert told.given == {0: CHINESE[0], 2: CHINESE[2]}
    text = [cue.text for cue in cues.read(running.made[0][1].read_bytes())]
    assert text == [f"{chinese}\n{word.text}" for chinese, word in zip(CHINESE, WORDS, strict=True)]


async def test_a_fansubs_stands_without_a_translator(running, caplog):
    caplog.set_level("INFO")
    away = translator.Away("Another translation is under way")
    # What it had done by then is taken along.
    away.lines = {1: CHINESE[1]}
    running.translated["Film"] = away
    running.film("Film.2020/Film.2020.mkv")
    running.fansubs["Film.2020.mkv"] = Fansub([Cue(1, 3, CHINESE[0])], "霧港字幕组")
    events.changed("catalog")
    await until(lambda: running.made)
    text = [cue.text for cue in cues.read(running.made[0][1].read_bytes())]
    assert text == [f"{CHINESE[number]}\n{WORDS[number].text}" for number in (0, 1)]
    assert "Film.2020.mkv: 1 of 3 lines without Chinese: Another translation is under way" in caplog.text


@pytest.mark.parametrize("words", [None, []])
async def test_a_fansubs_for_a_film_whose_words_nobody_knows(running, words):
    film = running.film("Film.2020/Film.2020.mkv")
    running.said["Film.2020.mkv"] = Dialogue([Cue(1, 3, "")], words, "eng")
    running.fansubs["Film.2020.mkv"] = Fansub([Cue(1, 3, CHINESE[0])], "霧港字幕组")
    events.changed("catalog")
    await until(lambda: running.made)
    assert [cue.text for cue in cues.read(running.made[0][1].read_bytes())] == [CHINESE[0]]
    assert running.answer(film)[0] == "fansub" and running.told == []


async def test_without_a_fansubs_its_words_are_translated(running):
    film = running.film("Film.2020/Film.2020.mkv")
    events.changed("catalog")
    await until(lambda: running.made)
    assert running.answer(film) == ("translated", "Opus 5.6", "Film.2020.zh.srt")
    assert running.asked == [(whom, "Film.2020.mkv") for whom in ("dialogue", "fansubs")] + [("translator", "Film")]
    text = [cue.text for cue in cues.read(running.made[0][1].read_bytes())]
    assert text == [f"{chinese}\n{word.text}" for chinese, word in zip(CHINESE, WORDS, strict=True)]


async def test_somebody_else_may_have_its_words(running):
    film = running.film("Film.2020/Film.2020.mkv")
    running.said["Film.2020.mkv"] = Dialogue([Cue(1, 3, "")], None, "swe")
    running.words["Film.2020.mkv"] = [Cue(1, 3, "Är det alltid så här tyst?")]
    events.changed("catalog")
    await until(lambda: running.made)
    assert running.answer(film)[0] == "translated"
    assert (running.told[0].language, running.told[0].lines) == ("swe", ["Är det alltid så här tyst?"])


async def test_with_nothing_to_translate_there_is_none(running, caplog):
    caplog.set_level("INFO")
    film = running.film("Film.2020/Film.2020.mkv")
    running.said["Film.2020.mkv"] = Dialogue(None, None, None)
    events.changed("catalog")
    await until(lambda: "Film.2020.mkv: There is nothing to translate it from, after 0 s" in caplog.text)
    assert running.answer(film) == (None, None, "There is nothing to translate it from")
    assert [whom for whom, _ in running.asked] == ["dialogue", "fansubs", "words"] and running.made == []


async def test_the_translator_hears_what_the_film_is(running):
    running.film("Show.S03/Show.S03E05-E06.mkv")
    running.film("Film.2020.mkv", age=10)
    cast = [{"name": "Orsolya Kender", "character": "Mags"}, {"name": "Bertrand Osei", "character": ""}]
    with database() as db:
        db.execute(
            "INSERT INTO matches (title_id, tmdb_id, title, year, overview, metadata, looked_up) VALUES (?, 7, ?, 2011, ?, ?, 0)",
            ("Show.S03", "Harbour Office", "A harbour.", json.dumps({"cast": cast})),
        )
        for episode, title, overview in (
            (5, "Fog Procedure", "There is fog."),
            (6, "Tide", None),
            (7, "Rope", "A rope."),
        ):
            db.execute(
                "INSERT INTO episodes (tmdb_id, season, episode, title, overview) VALUES (7, 3, ?, ?, ?)",
                (episode, title, overview),
            )
    events.changed("catalog")
    await until(lambda: len(running.made) == 2)
    assert running.told[0].film == {
        "title": "Harbour Office",
        "year": 2011,
        "season": 3,
        "episode": 5,
        "name": "Fog Procedure / Tide",
        "overview": "A harbour.\nThere is fog.",
        "cast": ["Orsolya Kender as Mags", "Bertrand Osei"],
    }
    # TMDB has said nothing of the other one.
    nothing = {"season": None, "episode": None, "name": None, "overview": None, "cast": []}
    assert running.told[1].film == {"title": "Film", "year": 2020} | nothing


# ---------- the film's own words under the Chinese it has or came with ----------


def with_chinese(home, source, *tracks) -> tuple[Path, Path | None]:
    """A film that has only Chinese in a track, or in a file beside it, which has the name that ours would have."""
    if source == "embedded":
        return home.film("Film.2020/Film.2020.mkv", track(2, "eng"), track(3, "chi")), None
    film = home.film("Film.2020/Film.2020.mkv", track(2, "eng"))
    theirs = film.with_name("Film.2020.zh.srt")
    theirs.write_text(cues.srt(ALONE))
    return film, theirs


OWN = pytest.mark.parametrize(
    ("source", "name"), [("embedded", "Film.2020.zh.srt"), ("supplied", "Film.2020.zh-Hans.srt")]
)


@OWN
async def test_only_chinese_gets_the_films_own_words_under_it(running, source, name):
    film, theirs = with_chinese(running, source)
    ours, own = film.with_name(name), chinese.choice(running.file(film))
    running.go.clear()
    events.changed("catalog")
    await until(lambda: running.asked and chinese.under_way[0]["share"] == 0.5)
    # Until then it is shown as it is.
    assert running.answer(film) == (source, None, None)
    running.go.set()
    await until(lambda: running.made)
    assert running.made == [(film, ours)] and lines(ours) == BOTH
    assert running.answer(film) == (source, None, name)
    assert chinese.choice(running.file(film)) == {"kind": "sidecar", "label": name[10:-4], "name": name} != own
    assert theirs is None or lines(theirs) == CHINESE
    # Nobody else was asked for one, and nobody is again.
    events.changed("catalog")
    await at_rest(running)
    assert running.asked == [("dialogue", film.name)] and running.own == [theirs or 3]
    # There was Chinese to choose all the time.
    assert chinese.since([running.file(film)]) == {str(film): 0}


@OWN
async def test_the_films_own_is_shown_again_without_ours(home, source, name):
    film, _ = with_chinese(home, source)
    ours, own = film.with_name(name), chinese.choice(home.file(film))
    async with at_work(home):
        events.changed("catalog")
        await until(lambda: home.made)
        await at_rest(home)
        # One that is only gone is made again.
        ours.unlink()
        assert home.answer(film) == (source, None, None)
        events.changed("catalog")
        await until(lambda: len(home.made) == 2)
        await at_rest(home)
        ours.unlink()
        chinese.refuse(ours)
        events.changed("catalog")
        await at_rest(home)
    async with at_work(home):
        await at_rest(home)
    assert home.answer(film) == (source, None, None) and chinese.choice(home.file(film)) == own
    assert len(home.made) == 2 and not ours.exists() and chinese.under_way == []


@pytest.mark.parametrize(
    ("said", "asked"),
    [
        # It has both languages already.
        (Dialogue(WORDS, WORDS, "eng", own=[Cue(1, 3, line) for line in BOTH]), ["dialogue"]),
        # There is nothing in it.
        (Dialogue(WORDS, WORDS, "eng"), ["dialogue"]),
        # Nobody knows the film's words.
        (Dialogue(ALONE, None, "eng", own=ALONE), ["dialogue", "words"]),
    ],
)
async def test_what_stays_as_it_is_is_read_once(home, caplog, said, asked):
    caplog.set_level("INFO")
    film, _ = with_chinese(home, "embedded")
    home.said[film.name] = said
    for _ in range(2):
        async with at_work(home):
            events.changed("catalog")
            await until(lambda: f"{film.name}: its own stays as it is" in caplog.text)
            await at_rest(home)
    assert home.answer(film) == ("embedded", None, None) and home.made == []
    assert [whom for whom, _ in home.asked] == asked and chinese.under_way == []


async def test_pictures_and_files_with_both_languages_are_not_even_looked_into(running):
    pictures = running.film("Pictures.2020.mkv", track(2, "eng"), track(3, "chi", codec="hdmv_pgs_subtitle"))
    both = running.film("Both.2020/Both.2020.mkv", track(2, "eng"))
    theirs = both.with_name("Both.2020.zh-en.srt")
    theirs.write_text(srt(*BOTH))
    events.changed("catalog")
    await until(lambda: str(theirs) in chinese.records())
    await at_rest(running)
    assert running.asked == [] == running.made and chinese.under_way == []
    assert running.answer(pictures) == ("embedded", None, None) and running.answer(both) == ("supplied", None, None)


async def test_of_several_files_one_with_both_languages_is_shown(running):
    film = running.film("Film.2020/Film.2020.mkv", track(2, "eng"))
    film.with_name("Film.2020.chs.srt").write_text(cues.srt(ALONE))
    both = film.with_name("Film.2020.srt")
    both.write_text(srt(*BOTH))
    events.changed("catalog")
    await until(lambda: str(both) in chinese.records())
    await at_rest(running)
    assert chinese.choice(running.file(film)) == {"kind": "sidecar", "label": "", "name": both.name}
    assert running.asked == [] == running.made


async def test_a_track_that_does_not_say_so_can_be_in_chinese(running):
    films = [running.film(f"{name}.2020.mkv", track(2), track(3), age=age) for age, name in enumerate(("One", "Two"))]
    for film, own in zip(films, (ALONE, [Cue(1, 3, line) for line in BOTH]), strict=True):
        running.said[film.name] = Dialogue(WORDS, WORDS, "eng", chinese=3, own=own)
    events.changed("catalog")
    await until(lambda: running.answer(films[1]) == ("embedded", None, None))
    await at_rest(running)
    assert running.answer(films[0]) == ("embedded", None, "One.2020.zh.srt")
    assert lines(films[0].with_name("One.2020.zh.srt")) == BOTH
    assert chinese.choice(running.file(films[1])) == {"kind": "stream", "index": 3, "language": None}
    assert [whom for whom, _ in running.asked] == ["dialogue"] * 2 and chinese.under_way == []


async def test_what_the_films_own_passes_over_is_translated(running):
    film, _ = with_chinese(running, "embedded")
    running.said[film.name] = Dialogue(WORDS, WORDS, "eng", own=[ALONE[0], ALONE[2]])
    events.changed("catalog")
    await until(lambda: running.made)
    assert [told.given for told in running.told] == [{0: CHINESE[0], 2: CHINESE[2]}]
    # It is still the film's own.
    assert lines(running.made[0][1]) == BOTH and running.answer(film) == ("embedded", None, "Film.2020.zh.srt")


async def test_the_films_words_can_be_known_elsewhere(running):
    film, _ = with_chinese(running, "embedded")
    other = running.film("Other.2020.mkv", age=10)
    both = running.film("Both.2020.mkv", age=20)
    pictures = [Cue(word.start, word.end, "") for word in WORDS]
    running.said[film.name] = Dialogue(pictures, None, "eng", own=ALONE)
    running.words[film.name] = running.words[other.name] = fansubs.Away("No answer")
    for name in (other.name, both.name):
        running.said[name] = Dialogue(pictures, None, "eng")
    running.fansubs[other.name] = Fansub(ALONE, "霧港字幕组")
    # This one has them already.
    running.fansubs[both.name] = Fansub(
        [Cue(word.start, word.end, line) for word, line in zip(WORDS, BOTH, strict=True)], None
    )
    events.changed("catalog")
    await until(lambda: running.made)
    await at_rest(running)
    assert running.made == [(both, both.with_name("Both.2020.zh.srt"))] and lines(running.made[0][1]) == BOTH
    assert [Path(item["path"]) for item in chinese.under_way] == [film, other]
    assert running.answer(film) == ("embedded", None, None) and running.answer(other) is None
    running.words[film.name] = running.words[other.name] = WORDS
    running.clock += 600
    await until(lambda: len(running.made) == 3)
    assert [lines(subtitle) for _, subtitle in running.made[1:]] == [BOTH, BOTH]
    assert running.answer(film) == ("embedded", None, "Film.2020.zh.srt")
    assert running.answer(other) == ("fansub", "霧港字幕组", "Other.2020.zh.srt")
    assert running.asked.count(("words", both.name)) == 0


async def test_a_fansubs_stays_in_chinese_when_nobody_knows_the_films_words(running):
    film = running.film("Film.2020.mkv")
    running.said[film.name] = Dialogue([Cue(1, 3, "")], None, "eng")
    running.fansubs[film.name] = Fansub(ALONE, "霧港字幕组")
    events.changed("catalog")
    await until(lambda: running.made)
    assert lines(running.made[0][1]) == CHINESE and running.told == []
    assert [whom for whom, _ in running.asked] == ["dialogue", "fansubs", "words"]


async def test_the_films_words_can_come_later(running):
    film, _ = with_chinese(running, "embedded")
    running.said[film.name] = Dialogue(ALONE, None, "eng", own=ALONE)
    events.changed("catalog")
    await until(lambda: running.asked[1:])
    await at_rest(running)
    assert running.made == [] and chinese.under_way == []
    running.said.clear()
    running.clock += 100
    english = film.with_name("Film.2020.en.srt")
    english.write_text(srt("Hello"))
    os.utime(english, (running.clock - 50, running.clock - 50))
    events.changed("catalog")
    await until(lambda: running.answer(film) == ("embedded", None, "Film.2020.zh.srt"))


async def test_a_file_that_somebody_adds_goes_before_what_was_found(running):
    film = running.film("Film.2020/Film.2020.mkv")
    running.fansubs[film.name] = Fansub([Cue(1, 9, "看不懂")], "霧港字幕组")
    events.changed("catalog")
    await until(lambda: running.made)
    assert running.answer(film)[0] == "fansub" and chinese.since([running.file(film)])[str(film)] > 0
    theirs = film.with_name("Film.2020.chs.srt")
    for number, line in enumerate(("自己做的", "又改了一次")):
        await at_rest(running)
        theirs.write_text(srt(line))
        os.utime(theirs, (number + 1, number + 1))
        running.said[film.name] = Dialogue(WORDS, WORDS, "eng", own=[Cue(1, 9, line)])
        assert chinese.choice(running.file(film))["name"] == theirs.name
        events.changed("catalog")
        await until(lambda number=number: len(running.made) == number + 2)
        # Ours is of the present one, in the place of the one before.
        assert running.answer(film) == ("supplied", None, "Film.2020.zh.srt")
        assert lines(film.with_name("Film.2020.zh.srt"))[0].startswith(line)
    assert running.own == [None, theirs, theirs] and chinese.since([running.file(film)]) == {str(film): 0}
    assert sorted(path.name for path in film.parent.iterdir()) == [theirs.name, film.name, "Film.2020.zh.srt"]
    # Without theirs it is still what they gave.
    theirs.unlink()
    events.changed("catalog")
    await at_rest(running)
    assert running.answer(film) == ("supplied", None, "Film.2020.zh.srt") and len(running.made) == 3


async def test_chinese_that_comes_meanwhile_is_taken(running):
    film = running.film("Film.2020/Film.2020.mkv")
    running.go.clear()
    events.changed("catalog")
    await until(lambda: running.asked)
    theirs = film.with_name("Film.2020.chs.srt")
    theirs.write_text(cues.srt(ALONE))
    events.changed("catalog")
    await until(lambda: len(running.asked) == 2)
    running.go.set()
    await until(lambda: running.answer(film) == ("supplied", None, "Film.2020.zh.srt"))
    assert running.own == [None, theirs] and running.asked == [("dialogue", film.name)] * 2


async def test_a_film_whose_own_can_not_be_completed_still_has_it(running, caplog):
    film, _ = with_chinese(running, "embedded")
    running.said[film.name] = ZeroDivisionError()
    events.changed("catalog")
    await until(lambda: "making its subtitle failed" in caplog.text and chinese.under_way == [])
    assert running.answer(film) == ("embedded", None, None)
    running.said.clear()
    events.changed("catalog")
    await at_rest(running)
    assert running.made == []
    running.clock += 86400
    await until(lambda: running.answer(film) == ("embedded", None, "Film.2020.zh.srt"))


# ---------- the order, and what the phones hear ----------


async def test_the_newest_title_comes_first_and_one_at_a_time(running):
    running.go.clear()
    running.film("Old.2020.mkv", age=100)
    for episode in (2, 1, 3):
        running.film(f"Show.S01/Show.S01E0{episode}.mkv", age=50)
    events.changed("catalog")
    await until(lambda: running.asked)
    names = [f"Show.S01E0{episode}.mkv" for episode in (1, 2, 3)] + ["Old.2020.mkv"]
    assert [Path(item["path"]).name for item in chinese.under_way] == names
    assert [item["titleId"] for item in chinese.under_way] == ["Show.S01"] * 3 + ["Old.2020.mkv"]
    # One that comes meanwhile is the next.
    running.film("New.2020.mkv", age=10)
    events.changed("catalog")
    await until(lambda: len(chinese.under_way) == 5)
    assert [Path(item["path"]).name for item in chinese.under_way][:2] == ["Show.S01E01.mkv", "New.2020.mkv"]
    assert running.asked == [("dialogue", "Show.S01E01.mkv")]
    running.go.set()
    await until(lambda: len(running.made) == 5)
    assert [video.name for video, _ in running.made] == [names[0], "New.2020.mkv", *names[1:]]
    await until(lambda: chinese.under_way == [])


async def test_the_phones_hear_of_every_stage_and_now_and_then_how_far_it_is(home, monkeypatch):
    monkeypatch.setattr(chinese, "LOOK", 0.02)
    film, other = home.film("Film.2020.mkv"), home.film("Old.2020.mkv", age=10)
    # Each stage goes on once the phones have heard of it.
    heard, go_on = [], asyncio.Semaphore(0)

    async def listen():
        async for name in events.listen():
            if name == "subtitles":
                heard.append([(item["stage"], item["share"]) for item in chinese.under_way])

    async def of(video, media, subtitles, original, hear, own):
        for step in range(200):
            hear(step / 200)
            await asyncio.sleep(0.0005)
        await go_on.acquire()
        return Dialogue(WORDS, WORDS, "eng")

    async def find(film, dialogue, hear):
        hear(0.5)
        await go_on.acquire()

    async def translate(film, language, lines, given, hear):
        await asyncio.to_thread(hear, 1 / 3)
        await go_on.acquire()
        return dict(enumerate(CHINESE)), "Opus 5.6"

    async def made(video, subtitle):
        home.made.append((video, subtitle))

    monkeypatch.setattr("dialogue.of", of)
    monkeypatch.setattr("fansubs.find", find)
    monkeypatch.setattr("translator.translate", translate)
    listening = asyncio.create_task(listen())
    await until(lambda: heard == [[]])
    began = time.monotonic()
    working = asyncio.create_task(chinese.keep_up(library.scan, made))
    await until(lambda: heard[-1] == [("finding", 0.796), ("waiting", 0)])
    assert chinese.under_way == [
        {"path": str(film), "titleId": film.name, "stage": "finding", "share": 0.796},
        {"path": str(other), "titleId": other.name, "stage": "waiting", "share": 0},
    ]
    # It took 200 steps to get there, and there is one word about them at every look.
    assert len(heard) <= 3 + (time.monotonic() - began) / chinese.LOOK
    go_on.release()
    await until(lambda: heard[-1] == [("finding", 0.9), ("waiting", 0)])
    go_on.release()
    await until(lambda: heard[-1] == [("translating", 0.333), ("waiting", 0)])
    assert [("translating", 0), ("waiting", 0)] in heard
    # The end of this one, and all of the other.
    for _ in range(4):
        go_on.release()
    await until(lambda: heard[-1] == [])
    assert [video for video, _ in home.made] == [film, other]
    for task in (listening, working):
        task.cancel()
    await asyncio.gather(listening, working, return_exceptions=True)


# ---------- when one goes ----------


async def test_a_translation_takes_the_place_of_a_fansubs_and_nothing_that_of_a_translation(running):
    film = running.film("Film.2020/Film.2020.mkv")
    running.fansubs["Film.2020.mkv"] = Fansub([Cue(1, 9, "看不懂")], "霧港字幕组")
    events.changed("catalog")
    await until(lambda: running.made)
    subtitle = running.made[0][1]
    for source in ("fansub", "translated"):
        await at_rest(running)
        assert running.answer(film)[0] == source
        subtitle.unlink()
        chinese.refuse(subtitle)
        events.changed("catalog")
        await until(lambda: subtitle.exists() or running.answer(film) is None)
        await at_rest(running)
    assert running.answer(film) is None and not subtitle.exists() and chinese.under_way == []
    assert [whom for whom, _ in running.asked] == ["dialogue", "fansubs", "dialogue", "translator"]
    # Another file of the name counts anew.
    film.write_bytes(b"in a better quality")
    probed(film)
    events.changed("catalog")
    await until(lambda: running.answer(film) and running.answer(film)[0] == "fansub")
    # And one that has gone altogether has left nothing.
    chinese.forget([str(film)])
    assert str(film) not in chinese.records()


async def test_one_that_is_gone_by_itself_is_made_again(running):
    film = running.film("Film.2020/Film.2020.mkv")
    events.changed("catalog")
    await until(lambda: running.made)
    await at_rest(running)
    running.made[0][1].unlink()
    assert running.answer(film) is None
    events.changed("catalog")
    await until(lambda: len(running.made) == 2)
    assert running.answer(film) == ("translated", "Opus 5.6", "Film.2020.zh.srt")


async def test_one_that_somebody_puts_in_its_place_is_theirs(running):
    film = running.film("Film.2020/Film.2020.mkv")
    events.changed("catalog")
    await until(lambda: running.made)
    await at_rest(running)
    subtitle = running.made[0][1]
    os.utime(subtitle, (1, 1))
    subtitle.write_text(srt("自己做的\nMade by myself"))
    assert running.answer(film) == ("supplied", None, None)
    events.changed("catalog")
    await at_rest(running)
    # Whoever deletes that one has nothing against the one made here.
    subtitle.unlink()
    chinese.refuse(subtitle)
    events.changed("catalog")
    await until(lambda: running.answer(film) == ("translated", "Opus 5.6", "Film.2020.zh.srt"))


async def test_what_is_there_already_is_never_replaced(running, caplog):
    films = [running.film(f"{name}.2020/{name}.2020.mkv", age=age) for age, name in enumerate(("One", "Two"))]
    taken = [films[0].with_name("One.2020.zh.srt")]
    taken += [films[1].with_name(f"Two.2020.{label}.srt") for label in ("zh", "zh-Hans")]
    for path in taken:
        path.symlink_to(running.root.parent / "elsewhere.srt")
    events.changed("catalog")
    await until(lambda: running.answer(films[1]) == (None, None, "The subtitle could not be made"))
    assert running.answer(films[0]) == ("translated", "Opus 5.6", "One.2020.zh-Hans.srt")
    assert all(path.is_symlink() for path in taken) and "FileExistsError" in caplog.text
    assert not [path for path in running.root.rglob(".*")]


@pytest.mark.parametrize("happens", ["deleted", "replaced", "supplied"])
async def test_a_film_that_changes_meanwhile_ends_the_work(running, caplog, happens):
    film = running.film("Film.2020/Film.2020.mkv")
    running.go.clear()
    events.changed("catalog")
    await until(lambda: running.asked)
    if happens == "deleted":
        film.unlink()
    elif happens == "replaced":
        film.write_bytes(b"in a better quality")
        probed(film)
    else:
        (film.parent / "Film.2020.chs.srt").write_text(srt("你好\nHello"))
    events.changed("catalog")
    expected = [("dialogue", film.name)] * (2 if happens == "replaced" else 1)
    await until(lambda: running.asked == expected and (happens == "replaced" or chinese.under_way == []))
    running.go.set()
    await at_rest(running)
    assert len(running.made) == (happens == "replaced")
    assert not [record for record in caplog.records if record.levelname != "INFO"]


async def test_a_film_that_goes_without_a_word_ends_the_work_too(running, caplog):
    film = running.film("Film.2020/Film.2020.mkv")
    running.said[film.name] = FileNotFoundError(film)
    running.go.clear()
    events.changed("catalog")
    await until(lambda: running.asked)
    film.unlink()
    running.go.set()
    await until(lambda: chinese.under_way == [])
    assert chinese.records() == {} and not [record for record in caplog.records if record.levelname != "INFO"]


async def test_the_work_ends_with_the_service(home):
    home.film("Film.2020.mkv")
    home.go.clear()
    task = asyncio.create_task(chinese.keep_up(library.scan, None))
    await until(lambda: home.asked)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert asyncio.all_tasks() == {asyncio.current_task()}


# ---------- when it does not work ----------


async def test_whoever_does_not_answer_is_asked_again_and_the_others_go_on(running, caplog):
    caplog.set_level("INFO")
    first = running.film("First.2020.mkv")
    second = running.film("Second.2020.mkv", age=10)
    third = running.film("Third.2020.mkv", age=20)
    away = translator.Away("The model stopped answering")
    away.lines = {0: CHINESE[0]}
    running.translated["First"] = away
    running.fansubs[second.name] = fansubs.Away("No answer")
    events.changed("catalog")
    await until(lambda: running.answer(third))
    await at_rest(running)
    waiting = [{"path": str(path), "titleId": path.name, "stage": "waiting", "share": 0} for path in (first, second)]
    assert chinese.under_way == waiting and running.answer(first) is None
    assert "First.2020.mkv: put off until" in caplog.text and "The model stopped answering" in caplog.text
    # Not before ten minutes, and then with all that is known of it by now.
    running.clock += 590
    await at_rest(running)
    running.asked.clear()
    running.translated.clear()
    running.fansubs.clear()
    running.clock += 10
    await until(lambda: running.answer(first) and running.answer(second))
    assert running.asked == [("translator", "First"), ("fansubs", second.name), ("translator", "Second")]
    assert [told.given for told in running.told] == [{}, {}, {0: CHINESE[0]}, {}]
    text = [cue.text for cue in cues.read(first.with_name("First.2020.zh.srt").read_bytes())]
    assert text == [f"{chinese}\n{word.text}" for chinese, word in zip(CHINESE, WORDS, strict=True)]


async def test_a_library_that_never_answers_does_not_keep_a_film_from_being_translated(running, caplog):
    caplog.set_level("INFO")
    film = running.film("Film.2020.mkv")
    running.fansubs[film.name] = fansubs.Away("No answer")
    events.changed("catalog")
    for _ in range(2):
        await until(lambda: chinese.under_way and chinese.under_way[0]["stage"] == "waiting")
        await at_rest(running)
        assert running.answer(film) is None
        running.clock += 600
    await until(lambda: running.made)
    assert running.answer(film) == ("translated", "Opus 5.6", "Film.2020.zh.srt")
    assert running.asked == [("dialogue", film.name), *[("fansubs", film.name)] * 3, ("translator", "Film")]
    assert "Film.2020.mkv: no fansub's is to be had" in caplog.text


async def test_a_translator_with_nothing_to_give_is_left_alone_for_longer(running):
    film = running.film("Film.2020.mkv")
    running.translated["Film"] = translator.Away("Claude's allowance is used up", running.clock + 5000)
    events.changed("catalog")
    await until(lambda: running.told and chinese.under_way[0]["stage"] == "waiting")
    running.translated.clear()
    running.clock += 4990
    await at_rest(running)
    assert len(running.asked) == 3 and chinese.under_way[0]["stage"] == "waiting"
    running.clock += 10
    await until(lambda: running.answer(film))
    assert running.asked[3:] == [("translator", "Film")]


async def test_lines_the_model_leaves_out_every_time_hold_nobody_up_for_ever(running):
    films = [running.film(f"{name}.2020.mkv", age=age) for age, name in enumerate(("Nearly", "Hardly"))]
    many = [Cue(at, at + 1, f"Line {at}.") for at in range(20)]
    for film, count in zip(films, (19, 18), strict=True):
        running.said[film.name] = Dialogue(many, many, "eng")
        away = translator.Away("The model gave no Chinese for some of the lines")
        away.by, away.lines = "Opus 5.6", {number: f"第{number}行" for number in range(count)}
        running.translated[film.name.split(".")[0]] = away
    events.changed("catalog")
    await until(lambda: len(running.told) == 2)
    for away in running.translated.values():
        away.lines = {}
    # It gets further once, and then it costs a film's reading each time and brings nothing: that is done less and less.
    for tries, minutes in ((2, 10), (3, 20), (4, 40)):
        await at_rest(running)
        running.clock += minutes * 60 - 10
        await at_rest(running)
        assert len(running.told) == 2 * (tries - 1) and running.made == []
        running.clock += 10
        await until(lambda tries=tries: len(running.told) == 2 * tries)
    # What little is missing in the first one is there in the film's own words.
    await until(lambda: running.made)
    assert running.answer(films[0]) == ("translated", "Opus 5.6", "Nearly.2020.zh.srt")
    text = [cue.text for cue in cues.read(running.made[0][1].read_bytes())]
    assert len(text) == 20 and text[18:] == ["第18行\nLine 18.", "Line 19."]
    await at_rest(running)
    assert [Path(item["path"]) for item in chinese.under_way] == films[1:]


async def test_a_film_without_any_is_tried_again_a_day_later_and_then_two(running):
    film = running.film("Film.2020.mkv")
    running.said[film.name] = Dialogue(None, None, None)
    events.changed("catalog")
    none = (None, None, "There is nothing to translate it from")
    await until(lambda: running.answer(film) == none)
    for tries, days in ((2, 1), (3, 2), (4, 4)):
        running.clock += days * 86400 - 10
        await at_rest(running)
        assert len(running.asked) == 3 * (tries - 1) and chinese.under_way == []
        running.clock += 10
        await until(lambda tries=tries: len(running.asked) == 3 * tries)
        await until(lambda: chinese.under_way == [])
        # Until something else is known it stays as it was.
        assert running.answer(film) == none
    running.said.clear()
    running.clock += 8 * 86400
    await until(lambda: running.answer(film) == ("translated", "Opus 5.6", "Film.2020.zh.srt"))
    assert chinese.records()[str(film)]["tries"] == 0


async def test_a_subtitle_that_comes_may_be_what_was_missing(running):
    film = running.film("Film.2020/Film.2020.mkv")
    running.said[film.name] = Dialogue(None, None, None)
    events.changed("catalog")
    await until(lambda: running.answer(film))
    running.clock += 100
    subtitle = film.parent / "Film.2020.en.srt"
    subtitle.write_text(srt("Hello"))
    os.utime(subtitle, (running.clock - 50, running.clock - 50))
    events.changed("catalog")
    await until(lambda: len(running.asked) == 6)
    await at_rest(running)
    events.changed("catalog")
    await at_rest(running)
    assert len(running.asked) == 6


async def test_a_subtitle_that_comes_while_a_film_waits_is_read(running):
    film = running.film("Film.2020/Film.2020.mkv")
    running.said[film.name] = Dialogue(None, None, "eng")
    running.fansubs[film.name] = fansubs.Away("No answer")
    events.changed("catalog")
    await until(lambda: len(running.asked) == 2 and chinese.under_way[0]["stage"] == "waiting")
    running.said.clear()
    running.fansubs.clear()
    (film.parent / "Film.2020.en.srt").write_text(srt("Hello"))
    events.changed("catalog")
    await until(lambda: running.answer(film) == ("translated", "Opus 5.6", "Film.2020.zh.srt"))


async def test_a_disk_that_is_full_leaves_nothing_behind(running, monkeypatch, caplog):
    film = running.film("Film.2020/Film.2020.mkv")
    monkeypatch.setattr("os.link", lambda *paths: (_ for _ in ()).throw(OSError("No space left on device")))
    events.changed("catalog")
    await until(lambda: running.answer(film) == (None, None, "The subtitle could not be made"))
    assert [path.name for path in film.parent.iterdir()] == [film.name] and "No space left on device" in caplog.text


async def test_what_nobody_expected_is_logged_and_does_not_stop_the_others(running, caplog):
    first, second = running.film("First.2020.mkv"), running.film("Second.2020.mkv", age=10)
    running.said[first.name] = ZeroDivisionError()
    events.changed("catalog")
    await until(lambda: running.answer(second))
    assert running.answer(first) == (None, None, "The subtitle could not be made")
    assert "First.2020.mkv: making its subtitle failed" in caplog.text and "ZeroDivisionError" in caplog.text
    # Not before the next day.
    events.changed("catalog")
    await at_rest(running)
    assert running.asked.count(("dialogue", first.name)) == 1


async def test_a_scan_that_fails_is_not_the_end(home, caplog):
    film = home.film("Film.2020.mkv")
    scans = iter([OSError("no disk")])

    def scan():
        if (error := next(scans, None)) is not None:
            raise error
        return library.scan()

    async def made(video, subtitle):
        raise RuntimeError("no TV")

    task = asyncio.create_task(chinese.keep_up(scan, made))
    await until(lambda: home.answer(film))
    home.film("New.2020.mkv")
    events.changed("catalog")
    await until(lambda: len([name for whom, name in home.asked if whom == "translator"]) == 2)
    assert "no disk" in caplog.text and "no TV" in caplog.text
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
