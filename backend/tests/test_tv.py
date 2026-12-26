"""What plays on the TV, who is watching it, and what counts for them, against a Kodi that behaves like one."""

import asyncio
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

import bookmarks
import chinese
import config
import events
import kodi_client
import stream_relay
import tv as following
from kodi_client import Kodi, KodiAway, KodiRefused
from stream_relay import StreamRelayError
from stream_resolver import Input, Video
from tv import TV, CalledOff, NotNow

from .conftest import probed, subtitled, track, write_registry
from .fake_kodi import FakeKodi, until

BOTH = ["ann", "ben"]


def near(seconds):
    return pytest.approx(seconds, abs=0.7)


@pytest.fixture
def home(monkeypatch, tmp_path, device_registry):
    """A show of three episodes in two seasons and a film, 100 s each."""
    root = (tmp_path / "films").resolve()
    names = {
        "first": "Show.S01-S02/S01/Show.S01E01.mkv",
        "second": "Show.S01-S02/S01/Show.S01E02.mkv",
        "third": "Show.S01-S02/S02/Show.S02E01.mkv",
        "film": "Film (2020)/Film (2020).mkv",
    }
    for name in names.values():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(b"video")
    monkeypatch.setattr(config, "DOWNLOAD_DIR", root)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr("media.probe", lambda *args, **kwargs: None)
    write_registry(device_registry.path, [("a", "ann", True), ("b", "ben", False)], {"ann": "Ann", "ben": "Ben"})
    return SimpleNamespace(root=root, **{key: root / name for key, name in names.items()})


@pytest.fixture
async def kodi(monkeypatch, home):
    monkeypatch.setattr(kodi_client, "AGAIN", 0.02)
    monkeypatch.setattr(kodi_client, "ANSWER", 0.3)
    for name, seconds in {"LOOK": 0.05, "RETRY": 0.02, "WAIT": 0.5, "GAP": 0.2, "ANSWER": 2, "SOUND": 0.05}.items():
        monkeypatch.setattr(following, name, seconds)
    kodi = FakeKodi()
    kodi.films = {str(path): 100 for path in home.root.rglob("*.mkv")}
    monkeypatch.setattr(kodi_client, "PORT", await kodi.start())
    yield kodi
    await kodi.close()


@asynccontextmanager
async def following_kodi():
    line = Kodi()
    tv = TV(line)
    line.start()
    tv.start()
    try:
        yield tv
    finally:
        await tv.close()
        await line.close()


@pytest.fixture
async def tv(kodi):
    async with following_kodi() as tv:
        await until(lambda: tv.state()["volume"] is not None)
        yield tv


@pytest.fixture
async def told(tv):
    """What the phones were told, one after the other."""
    states = []

    async def listen():
        async for name in events.listen():
            if name == "player":
                states.append(tv.state())

    task = asyncio.create_task(listen())
    await until(lambda: states)
    yield states
    task.cancel()


def place(person, video):
    mark = bookmarks.progress(video).get(person)
    return mark and mark["position"]


async def begun(tv):
    """It is on, and has got to where it had to."""
    await until(lambda: tv.state()["active"] and tv._target is None)


async def under_way(kodi, tv, start):
    """Sends something to a Kodi that takes its time; `kodi.begin()` has it play."""
    kodi.slow = True
    start = asyncio.create_task(start)
    await until(lambda: tv._awaited)
    return start


async def watched_to(tv, kodi, seconds):
    await begun(tv)
    kodi.time = seconds
    await until(lambda: tv.state().get("time") == near(seconds))
    file = tv.state()["file"]
    for person in tv.state()["people"]:
        await until(lambda person=person: place(person, file) == near(seconds))


def asked(kodi, *methods):
    return [params for method, params in kodi.calls if method in methods]


# ---------- the sitting ----------


async def test_the_bookmarks_go_on_into_the_next_episode(home, kodi, tv, told):
    await tv.play(BOTH, home.first)
    await watched_to(tv, kodi, 95)
    kodi.end()
    await until(lambda: tv.state()["file"] == str(home.second))
    assert tv.state()["people"] == BOTH
    await watched_to(tv, kodi, 20)
    assert [place(person, home.first) for person in BOTH] == [near(95)] * 2
    assert [place(person, home.second) for person in BOTH] == [near(20)] * 2
    # The phones saw no moment without a film in between.
    begun = next(index for index, state in enumerate(told) if state["active"])
    assert all(state["active"] for state in told[begun:])


async def test_the_end_shows_once_no_file_follows(home, kodi, tv):
    await tv.play(BOTH, home.first)
    await until(lambda: len(kodi.queue) == 3)
    kodi.refuse = {"Playlist.Add": 100}
    del kodi.queue[1:]
    await watched_to(tv, kodi, 95)
    kodi.end()
    await asyncio.sleep(0.1)
    assert tv.state()["active"] and tv.state()["time"] == near(95)
    await until(lambda: not tv.state()["active"])


async def test_another_title_is_not_theirs(home, kodi, tv):
    await tv.play(BOTH, home.first)
    await watched_to(tv, kodi, 30)
    kodi.put_on(str(home.film))
    await until(lambda: tv.state()["file"] == str(home.film))
    kodi.time = 60
    await until(lambda: tv.state()["time"] == near(60))
    assert tv.state()["people"] == [] and bookmarks.kept_sitting() is None
    await asyncio.sleep(0.1)
    assert bookmarks.progress(home.film) == {} and place("ann", home.first) == near(30)


async def test_they_can_go_on_at_the_tv_for_a_while_after_a_stop(home, kodi, tv):
    await tv.play(BOTH, home.first)
    await watched_to(tv, kodi, 30)
    kodi.stop()
    await until(lambda: not tv.state()["active"])
    kodi.put_on(str(home.second))
    await until(lambda: tv.state().get("file") == str(home.second))
    assert tv.state()["people"] == BOTH
    kodi.stop()
    await until(lambda: bookmarks.kept_sitting() is None)
    kodi.put_on(str(home.second))
    await until(lambda: tv.state().get("file") == str(home.second))
    assert tv.state()["people"] == []


async def test_the_phones_hear_where_a_film_was_left(home, kodi, tv):
    await tv.play(BOTH, home.first)
    await watched_to(tv, kodi, 30)
    before = events.revision
    await tv.play(BOTH, home.film)
    assert events.revision > before
    await watched_to(tv, kodi, 40)
    before = events.revision
    await tv.stop()
    assert events.revision > before


async def test_it_starts_where_the_one_behind_is(home, kodi, tv):
    bookmarks.save_progress(["ann"], home.first, 60, 100)
    bookmarks.save_progress(["ben"], home.first, 20, 100)
    bookmarks.save_progress(["ann"], home.second, 30, 100)
    await tv.play(BOTH, home.first)
    assert asked(kodi, "Player.Open") == [
        {"item": {"file": str(home.first)}, "options": {"resume": kodi_client.as_time(20)}}
    ]
    await watched_to(tv, kodi, 95)
    kodi.end()
    await until(lambda: tv.state()["file"] == str(home.second))
    await begun(tv)
    kodi.time = 10
    # Ben had not begun the second one, so it starts over, and Ann's place in it waits.
    await until(lambda: place("ben", home.second) == near(10))
    assert place("ann", home.second) == 30 and asked(kodi, "Player.Seek") == []
    assert bookmarks.company("ben", "Show.S01-S02", "tv") == BOTH


async def test_a_given_place_is_for_the_first_file(home, kodi, tv):
    bookmarks.save_progress(["ann"], home.first, 60, 100)
    bookmarks.save_progress(["ann"], home.second, 30, 100)
    await tv.play(["ann"], home.first, 0)
    await watched_to(tv, kodi, 5)
    kodi.end()
    await until(lambda: tv.state()["file"] == str(home.second))
    # It is there at once for the phones, though Kodi has to be brought there.
    assert tv.state()["time"] == near(30)
    await until(lambda: kodi.time == 30)
    await until(lambda: place("ann", home.second) == near(30))
    assert place("ann", home.first) == near(5)


async def test_a_finished_file_starts_over(home, kodi, tv):
    bookmarks.save_progress(["ann"], home.first, 100, 100)
    await tv.play(["ann"], home.first)
    assert asked(kodi, "Player.Open")[0]["options"] == {"resume": kodi_client.as_time(0)}


async def test_a_place_that_is_not_reached_yet_puts_nobody_back(home, kodi, tv):
    bookmarks.save_progress(["ann"], home.first, 40, 100)
    kodi.refuse = {"Player.Seek": 2}
    start = await under_way(kodi, tv, tv.play(["ann"], home.first))
    # Kodi begins it at the start all the same, and refuses to go there twice.
    kodi.begin(3)
    await start
    await until(lambda: kodi.refuse["Player.Seek"] == 1)
    kodi.time = 5
    await asyncio.sleep(0.005)
    assert place("ann", home.first) == 40 and tv.state()["time"] == 40
    await until(lambda: kodi.time == 40)
    await watched_to(tv, kodi, 41)


async def test_a_restart_goes_on_with_the_sitting(home, kodi):
    kodi.queue, kodi.position, kodi.file, kodi.speed = [str(home.first), str(home.second)], 1, str(home.second), 1
    bookmarks.keep_sitting(BOTH, "Show.S01-S02", str(home.second), "one", False)
    async with following_kodi() as tv:
        await until(lambda: tv.state().get("people") == BOTH)
        await watched_to(tv, kodi, 20)
        # The queue goes on after what is on.
        await until(lambda: kodi.queue == [str(home.first), str(home.second), str(home.third)])
    # It is kept when this service ends, and dropped when something else is on once it is back.
    assert bookmarks.kept_sitting()["file"] == str(home.second)
    kodi.queue, kodi.position, kodi.file = [str(home.film)], 0, str(home.film)
    async with following_kodi() as tv:
        await until(lambda: tv.state()["active"] and bookmarks.kept_sitting() is None)
        assert tv.state()["people"] == []


async def test_a_new_play_ends_the_sitting_before_it(home, kodi, tv):
    await tv.play(BOTH, home.first)
    await watched_to(tv, kodi, 30)
    await tv.play(["ann"], home.first, 50)
    await watched_to(tv, kodi, 55)
    assert (place("ann", home.first), place("ben", home.first)) == (near(55), near(30))
    assert tv.state()["people"] == ["ann"]


async def test_what_is_deleted_leaves_the_tv(home, kodi, tv):
    await tv.play(BOTH, home.first)
    await watched_to(tv, kodi, 30)
    await tv.leave(home.film)
    assert kodi.file == str(home.first)
    await tv.leave(home.root / "Show.S01-S02")
    assert kodi.file is None and not tv.state()["active"] and bookmarks.kept_sitting() is None


async def test_who_is_watching_changes_while_it_plays(home, kodi, tv):
    await tv.play(BOTH, home.first)
    await watched_to(tv, kodi, 30)
    await tv.watch(["ann"])
    await watched_to(tv, kodi, 40)
    assert (place("ann", home.first), place("ben", home.first)) == (near(40), near(30))
    # And somebody can join what was put on at the TV.
    kodi.put_on(str(home.film), 25)
    await until(lambda: tv.state()["file"] == str(home.film))
    await tv.watch(["ben"])
    assert tv.state()["people"] == ["ben"]
    await until(lambda: place("ben", home.film) == near(25))
    assert place("ann", home.film) is None


async def test_only_what_is_on_has_people(home, kodi, tv):
    with pytest.raises(NotNow, match="Nothing is playing"):
        await tv.watch(["ann"])
    kodi.films["/elsewhere/Film.mkv"] = 100
    kodi.put_on("/elsewhere/Film.mkv")
    await until(lambda: tv.state()["active"])
    with pytest.raises(NotNow, match="Only what is in the library keeps a place"):
        await tv.watch(["ann"])


# ---------- what follows ----------


async def test_the_queue_is_what_follows_in_the_title(home, kodi, tv):
    await tv.play(BOTH, home.second)
    await until(lambda: kodi.queue == [str(home.second), str(home.third)])
    assert tv.state()["next"] == {
        "path": str(home.third), "title": "Show", "season": 2, "episode": 1, "episodeTitle": None,
    }  # fmt: skip


async def test_what_arrives_while_it_plays_joins_in_and_can_be_played(home, kodi, tv):
    await tv.play(BOTH, home.first)
    await until(lambda: len(kodi.queue) == 3)
    late = beside(home.first, "Show.S01E03.mkv")
    kodi.films[str(late)] = 100
    events.changed("catalog")
    await until(lambda: kodi.queue == [str(path) for path in (home.first, home.second, late, home.third)])
    another = beside(home.first, "Show.S01E04.mkv")
    kodi.films[str(another)] = 100
    await tv.play(BOTH, another)
    assert kodi.file == str(another)


async def test_stopping_after_this_file(home, kodi, tv):
    await tv.play(BOTH, home.first)
    await until(lambda: len(kodi.queue) == 3)
    await tv.stop_after_this(True)
    assert kodi.queue == [str(home.first)] and tv.state()["last"] and tv.state()["next"] is None
    await tv.stop_after_this(False)
    assert len(kodi.queue) == 3 and not tv.state()["last"] and tv.state()["next"]["path"] == str(home.second)
    await tv.stop_after_this(True)
    await watched_to(tv, kodi, 95)
    kodi.end()
    await until(lambda: not tv.state()["active"])
    assert kodi.file is None and bookmarks.kept_sitting() is None
    # It was for that evening.
    await tv.play(BOTH, home.first)
    assert not tv.state()["last"]


async def test_a_file_that_does_not_open_is_not_followed_by_the_next(home, kodi, tv, told):
    kodi.broken.add(str(home.first))
    with pytest.raises(KodiRefused, match="does not play"):
        await tv.play(BOTH, home.first)
    await until(lambda: bookmarks.kept_sitting() is None)
    assert kodi.file is None and bookmarks.progress(home.first) == {}
    assert not any(state["active"] for state in told)


async def test_a_file_that_is_gone_is_refused(home, tv):
    home.first.unlink()
    with pytest.raises(KodiRefused):
        await tv.play(BOTH, home.first)
    assert not tv.state()["active"]


# ---------- live ----------


async def test_a_start_is_told_when_it_plays(home, kodi, tv, told):
    await tv.play(BOTH, home.first)
    await watched_to(tv, kodi, 30)
    told.clear()
    start = await under_way(kodi, tv, tv.play(["ann"], home.film, 20))
    await asyncio.sleep(0.1)
    # Whoever sent it is still waiting, nobody saw the film before it go, and whoever asks is told the truth.
    assert not start.done() and told == [] and not tv.state()["active"] and tv.busy
    kodi.begin()
    await start
    await until(lambda: told)
    assert told[0]["file"] == str(home.film) and told[0]["time"] == near(20) and told[0]["people"] == ["ann"]


async def test_one_word_it_stumbles_over_is_not_the_last_it_hears(kodi, tv):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(events, "changed", None)
        kodi.turn(30)
        await until(lambda: tv.state()["volume"] == 30)
    kodi.turn(31)
    await until(lambda: tv.state()["volume"] == 31)


async def test_the_same_film_from_the_same_place_is_told_too(home, kodi, tv, told):
    await tv.play(BOTH, home.first)
    await begun(tv)
    await asyncio.sleep(0.1)
    told.clear()
    await tv.play(BOTH, home.first)
    await asyncio.sleep(0.1)
    assert [state["file"] for state in told[:1]] == [str(home.first)]


async def test_one_that_takes_too_long_is_answered(home, kodi, tv, monkeypatch):
    monkeypatch.setattr(following, "ANSWER", 0.05)
    await (await under_way(kodi, tv, tv.play(BOTH, home.film)))
    kodi.begin()
    await until(lambda: tv.state()["active"])


async def test_the_phones_hear_what_is_done_at_the_tv(home, kodi, tv, told):
    await tv.play(BOTH, home.film)
    await watched_to(tv, kodi, 30)
    await asyncio.sleep(0.1)
    for act, value in (
        (kodi.pause, {"speed": 0}),
        (lambda: kodi.seek(70), {"time": 70}),
        (lambda: kodi.turn(80), {"volume": 80}),
    ):
        told.clear()
        act()
        await until(lambda value=value: told and told[-1].items() >= value.items())
        await asyncio.sleep(0.12)
        assert len(told) == 1
    assert place("ann", home.film) == near(70)


async def test_time_that_runs_as_it_should_is_no_news(home, kodi, tv, told):
    await tv.play(BOTH, home.film)
    await asyncio.sleep(0.1)
    told.clear()
    for _ in range(4):
        await asyncio.sleep(0.05)
        kodi.time += 0.05
    assert told == []


async def test_kodi_goes_and_comes(home, kodi, tv, told):
    await tv.play(BOTH, home.first)
    await watched_to(tv, kodi, 30)
    await kodi.close()
    await until(lambda: told[-1]["away"])
    assert not told[-1]["active"] and told[-1]["people"] == []
    with pytest.raises(KodiAway):
        await tv.play(BOTH, home.first)
    kodi.file = None
    await kodi.start(kodi_client.PORT)
    await until(lambda: not told[-1]["away"])


async def test_a_kodi_that_hangs_is_away_until_it_answers(kodi, tv):
    kodi.frozen = True
    with pytest.raises(KodiAway):
        await tv.volume(30)
    await until(lambda: tv.state()["away"])
    kodi.frozen = False
    await until(lambda: not tv.state()["away"])


# ---------- what the remote does ----------


async def test_pausing_says_which(home, kodi, tv):
    await tv.play(BOTH, home.film)
    await watched_to(tv, kodi, 30)
    for _ in range(2):
        await tv.pause(True)
        assert kodi.speed == 0 and tv.state()["speed"] == 0
    assert place("ann", home.film) == near(30)
    await tv.pause(False)
    assert kodi.speed == 1 and tv.state()["speed"] == 1


async def test_jumps(home, kodi, tv):
    with pytest.raises(NotNow, match="Nothing is playing"):
        await tv.skip(10)
    await tv.play(BOTH, home.film)
    await begun(tv)
    await tv.seek(50)
    assert kodi.time == 50 and tv.state()["time"] == near(50)
    await tv.skip(15)
    await tv.skip(-5)
    assert kodi.time == near(60)
    kodi.refuse = {"Player.Seek": 1}
    with pytest.raises(KodiRefused):
        await tv.skip(15)
    assert tv.state()["time"] == near(60)
    await tv.skip(-300)
    assert kodi.time == 0


async def test_a_jump_before_the_picture_moves_counts(home, kodi, tv):
    start = await under_way(kodi, tv, tv.play(BOTH, home.film))
    await tv.skip(40)
    assert asked(kodi, "Player.Seek") == []
    kodi.begin()
    await start
    assert tv.state()["time"] == near(40)
    await until(lambda: kodi.time == 40)


async def test_sound_and_timing(home, kodi, tv):
    await tv.volume(70)
    await tv.mute(True)
    assert (kodi.volume, kodi.muted) == (70, True)
    assert (tv.state()["volume"], tv.state()["muted"]) == (70, True)
    await tv.play(BOTH, home.film)
    await tv.delay("audiodelayplus", 3)
    assert asked(kodi, "Input.ExecuteAction") == [{"action": "audiodelayplus"}] * 3


async def test_it_runs_faster_and_so_does_what_follows(home, kodi, tv):
    await tv.play(BOTH, home.first)
    assert (tv.state()["tempo"], kodi.syncs) == (1, False)
    await tv.run_at(1.5)
    # The phones have it at once. Kodi takes it when the sound is there again.
    assert tv.state()["tempo"] == 1.5
    await until(lambda: tv.state()["speed"] == 1.5)
    assert (kodi.tempo, kodi.syncs) == (1.5, True)
    assert asked(kodi, "Player.SetAudioStream") == [{"playerid": 1, "stream": 0}]
    # From one speed to another the sound goes on.
    await tv.run_at(1.25)
    await until(lambda: tv.state()["speed"] == 1.25)
    assert len(asked(kodi, "Player.SetAudioStream")) == 1
    # A file ends at the ordinary speed, so that the next one is opened on Kodi's own clock.
    kodi.time = 99
    await until(lambda: not kodi.syncs)
    assert (kodi.tempo, tv.state()["tempo"]) == (1, 1.25)
    # Kodi's clock may lag behind what was reckoned.
    kodi.time = 97
    await asyncio.sleep(0.2)
    assert not kodi.syncs
    kodi.end()
    assert kodi.file == str(home.second)
    await until(lambda: tv.state()["speed"] == 1.25 and tv.state()["file"] == str(home.second))
    assert kodi.tempo == 1.25
    # And back, which leaves Kodi as it was.
    await tv.run_at(1)
    await until(lambda: tv.state()["speed"] == 1)
    assert (kodi.tempo, kodi.syncs) == (1, False)


async def test_a_pause_keeps_the_speed_and_a_new_start_does_not(home, kodi, tv):
    await tv.play(BOTH, home.film)
    await tv.run_at(1.5)
    await until(lambda: kodi.tempo == 1.5)
    await tv.pause(True)
    assert (tv.state()["speed"], tv.state()["tempo"]) == (0, 1.5)
    await tv.run_at(0.8)
    assert kodi.tempo == 1.5
    await tv.pause(False)
    await until(lambda: tv.state()["speed"] == 0.8)
    await tv.play(BOTH, home.first)
    assert (tv.state()["tempo"], kodi.tempo, kodi.syncs) == (1, 1, False)


async def test_another_sound_track_runs_as_fast(home, kodi, tv):
    await tv.play(BOTH, home.film)
    await tv.run_at(1.5)
    await until(lambda: kodi.tempo == 1.5)
    await tv.audio(0)
    await until(lambda: kodi.tempo == 1.5 and tv.state()["speed"] == 1.5)


async def test_a_restart_finds_the_speed_and_a_stop_lets_go_of_it(home, kodi):
    async with following_kodi() as tv:
        await until(lambda: tv.state()["volume"] is not None)
        await tv.play(BOTH, home.film)
        await tv.run_at(1.5)
        await until(lambda: kodi.tempo == 1.5)
    async with following_kodi() as tv:
        await until(lambda: tv.state()["active"])
        assert (tv.state()["tempo"], tv.state()["speed"]) == (1.5, 1.5)
        await tv.stop()
        await until(lambda: not kodi.syncs)


async def test_what_has_no_end_has_no_speed(home, kodi, tv):
    kodi.films[str(home.film)] = 0
    kodi.put_on(str(home.film))
    await until(lambda: tv.state()["active"])
    with pytest.raises(NotNow):
        await tv.run_at(1.5)


async def test_stop_ends_the_sitting(home, kodi, tv):
    await tv.play(BOTH, home.first)
    await watched_to(tv, kodi, 30)
    await tv.stop()
    assert kodi.file is None and not tv.state()["active"] and bookmarks.kept_sitting() is None
    await tv.stop()


# ---------- subtitles ----------


ENGLISH = {"index": 0, "language": "eng", "name": "(External)"}


def chosen(person, video):
    """What somebody chose, whatever there is in Chinese."""
    return bookmarks.subtitle_choice([person], video, [])


def beside(video, name):
    path = video.parent / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("1\n")
    return path


async def test_the_subtitles_kodi_has_not_found_are_offered_too(home, kodi, tv):
    beside(home.first, "Show.S01E01.en.srt")
    loaded = beside(home.first, "Show.S01E01.Signs_and_songs.srt")
    kodi.subtitles[str(home.first)] = [ENGLISH]
    await tv.play(["ann"], home.first)
    await until(lambda: len(tv.state()["subtitles"]) == 2)
    assert [subtitle["name"] for subtitle in tv.state()["subtitles"]] == ["", "Signs_and_songs"]
    await tv.subtitle(1)
    assert asked(kodi, "Player.AddSubtitle") == [{"playerid": 1, "subtitle": str(loaded)}]
    await until(lambda: kodi.named == 1)
    await asyncio.sleep(0.05)
    state = tv.state()
    assert [subtitle["name"] for subtitle in state["subtitles"]] == ["", "Signs_and_songs"]
    assert state["currentsubtitle"]["index"] == 1 and state["subtitleenabled"]
    with pytest.raises(NotNow, match="There is no such subtitle"):
        await tv.subtitle(5)


async def test_a_chosen_subtitle_stays_on_for_the_next_episode(home, kodi, tv):
    for video in (home.first, home.second):
        beside(video, f"{video.stem}.en.srt")
        kodi.subtitles[str(video)] = [ENGLISH]
    await tv.play(BOTH, home.first)
    await until(lambda: tv.state()["subtitles"] and len(kodi.queue) == 3)
    await tv.subtitle(0)
    for person in BOTH:
        assert chosen(person, home.first) == {"kind": "sidecar", "label": "en", "name": "Show.S01E01.en.srt"}
    kodi.end()
    await until(lambda: kodi.file == str(home.second) and kodi.shown == 0 and tv.state()["subtitleenabled"])
    assert tv.state()["file"] == str(home.second)
    await tv.subtitle("off")
    assert kodi.shown is None and chosen("ben", home.second) == {"kind": "off"}


async def test_each_has_their_own_subtitle_whatever_kodi_shows_by_itself(home, kodi, tv, told):
    kodi.subtitles[str(home.film)] = [ENGLISH, ENGLISH | {"index": 1}]
    beside(home.film, "Film (2020).en.srt")
    beside(home.film, "Film (2020).zh.srt")
    await tv.play(["ann"], home.film)
    await tv.subtitle(1)
    await tv.play(["ben"], home.film)
    await tv.subtitle("off")
    # Without a choice it is Kodi's, which it says when it has begun.
    kodi.remembered[str(home.film)] = 0
    await tv.play(["cat"], home.film)
    assert kodi.shown == 0
    kodi.settle()
    await until(lambda: tv.state()["currentsubtitle"].get("index") == 0)
    await asyncio.sleep(0.05)
    for person, shown in (("ben", None), ("ann", 1), ("ben", None)):
        # Whoever watched before wanted another.
        kodi.remembered[str(home.film)] = 0
        told.clear()
        await tv.play([person], home.film)
        await until(lambda shown=shown: kodi.shown == shown)
        await asyncio.sleep(0.05)
        assert {state["currentsubtitle"].get("index") for state in told} == {shown}


async def test_one_a_phone_sent_is_the_one_chosen(monkeypatch, home, kodi, tv):
    # Kodi is asked because of it, not because it is time.
    monkeypatch.setattr(following, "LOOK", 10)
    kodi.subtitles[str(home.film)] = [ENGLISH]
    beside(home.film, "Film (2020).en.srt")
    await tv.play(["ben"], home.film)
    await tv.subtitle(0)
    sent = beside(home.film, "Film (2020).zh.srt")
    events.changed("catalog")
    assert await tv._kodi.add_subtitle(str(home.film), str(sent))
    await until(lambda: tv.state()["currentsubtitle"].get("index") == 1)
    assert [subtitle["language"] for subtitle in tv.state()["subtitles"]] == ["eng", "chi"]
    # Kodi can say that it shows it before the TV has heard who sent it.
    choice = {"kind": "sidecar", "label": "zh", "name": sent.name}
    await until(lambda: chosen("ben", home.film) == choice)


def numbers(tv):
    return [subtitle["index"] for subtitle in tv.state()["subtitles"]]


async def test_a_subtitle_that_is_deleted_leaves_the_tv(home, kodi, tv):
    kodi.subtitles[str(home.film)] = [ENGLISH, ENGLISH | {"index": 1, "language": "chi"}]
    english, chinese = (beside(home.film, f"Film (2020).{language}.srt") for language in ("en", "zh"))
    # Kodi does not look into that folder.
    beside(home.film, "Subs/2_Signs.srt")
    await tv.play(BOTH, home.film)
    await until(lambda: numbers(tv) == [0, 1, 2])
    await tv.subtitle(0)
    # Another film's is nothing to it.
    await tv.leave_subtitle(beside(home.first, "Show.S01E01.en.srt"))
    assert kodi.shown == 0 and numbers(tv) == [0, 1, 2]
    await tv.leave_subtitle(english)
    english.unlink()
    events.changed("catalog")
    assert kodi.shown is None and numbers(tv) == [1, 2] and not tv.state()["subtitleenabled"]
    # Nobody chose to have none.
    assert chosen("ann", home.film)["kind"] == "sidecar"
    await asyncio.sleep(0.1)
    assert numbers(tv) == [1, 2]
    with pytest.raises(NotNow, match="There is no such subtitle"):
        await tv.subtitle(0)
    for value, shown in (("next", 1), ("next", 2), ("next", 1), ("previous", 2)):
        await tv.subtitle(value)
        assert kodi.shown == shown and tv.state()["currentsubtitle"]["index"] == shown
    # The one that is shown stays when another goes.
    await tv.leave_subtitle(chinese)
    assert kodi.shown == 2 and numbers(tv) == [2] and tv.state()["currentsubtitle"]["name"] == "Signs"
    # Opened again, Kodi numbers what is there now.
    kodi.subtitles[str(home.film)] = [ENGLISH | {"language": "chi"}]
    await tv.play(BOTH, home.film)
    await until(lambda: numbers(tv) == [0, 1])


async def test_a_subtitle_sent_again_after_it_was_deleted_is_there_again(home, kodi, tv):
    await tv.play(BOTH, home.film)
    for _ in range(2):
        sent = beside(home.film, "Film (2020).en.srt")
        events.changed("catalog")
        assert await tv._kodi.add_subtitle(str(home.film), str(sent))
        await until(lambda: numbers(tv) == [0] and tv.state()["currentsubtitle"].get("index") == 0)
        await tv.leave_subtitle(sent)
        sent.unlink()
        events.changed("catalog")
        assert numbers(tv) == []


async def test_the_chinese_one_is_shown_until_somebody_chooses(home, kodi, tv):
    probed(home.film, track(2, "eng"), track(3, "chi"))
    kodi.subtitles[str(home.film)] = [ENGLISH | {"name": ""}, {"index": 1, "language": "chi", "name": ""}]
    await tv.play(["ann"], home.film)
    await until(lambda: kodi.shown == 1 and tv.state()["currentsubtitle"].get("language") == "chi")
    assert chosen("ann", home.film) is None
    await tv.subtitle(0)
    # What one of them chose goes before what the other did not.
    for people, shown in ((["ben"], 1), (["ben", "ann"], 0), (["ben"], 1)):
        await tv.play(people, home.film)
        await until(lambda shown=shown: kodi.shown == shown)
    # It is the same for somebody at the TV, of whom nothing is known.
    await tv.stop()
    kodi.remembered.clear()
    kodi.put_on(str(home.film))
    await until(lambda: kodi.shown == 1 and tv.state()["people"] == [])


@pytest.fixture
def earlier(monkeypatch):
    """What people choose is chosen a while ago."""
    clock = SimpleNamespace(time=lambda: time.time() - 100)
    monkeypatch.setattr(bookmarks, "time", clock)


async def test_one_that_is_made_for_what_is_on_is_shown(home, kodi, tv, earlier):
    probed(home.film)
    beside(home.film, "Film (2020).en.srt")
    kodi.subtitles[str(home.film)] = [ENGLISH]
    await tv.play(BOTH, home.film)
    # There was no other then.
    await tv.subtitle(0)
    before = chosen("ann", home.film)
    made = subtitled(home.film)
    events.changed("catalog")
    await tv.added(home.film, made)
    assert asked(kodi, "Player.AddSubtitle") == [{"playerid": 1, "subtitle": str(made)}]
    await until(lambda: kodi.named == 1 and tv.state()["currentsubtitle"].get("name") == "Opus 5.6")
    state = tv.state()
    assert [(one["language"], one["name"]) for one in state["subtitles"]] == [("eng", ""), ("chi", "Opus 5.6")]
    assert state["subtitleenabled"]
    # Nobody has chosen it.
    assert chosen("ann", home.film) == before
    # It is there for whoever watches the film from the beginning.
    kodi.remembered[str(home.film)] = 0
    await tv.play(BOTH, home.film)
    await until(lambda: kodi.shown == 1)


async def test_the_films_own_chinese_gives_way_to_the_one_with_both_languages(home, kodi, tv):
    probed(home.film, track(2, "chi"))
    kodi.subtitles[str(home.film)] = [{"index": 0, "language": "chi", "name": ""}]
    await tv.play(BOTH, home.film)
    await until(lambda: kodi.shown == 0 and tv.state()["currentsubtitle"].get("language") == "chi")
    made = subtitled(home.film, "embedded", None)
    events.changed("catalog")
    await tv.added(home.film, made)
    await until(lambda: kodi.named == 1 and tv.state()["currentsubtitle"].get("name") == "Bilingual")
    assert [(one["language"], one["name"]) for one in tv.state()["subtitles"]] == [("chi", ""), ("chi", "Bilingual")]
    # Whoever takes the film's own instead gets no other in its place.
    await tv.subtitle(0)
    await tv.added(home.film, made)
    assert len(asked(kodi, "Player.AddSubtitle")) == 1 and kodi.shown == 0


async def test_one_that_is_made_leaves_the_tv_alone_where_another_is_chosen(home, kodi, tv):
    for video in (home.first, home.second, home.film):
        probed(video)
    # The first episode had its Chinese one when they wanted none.
    subtitled(home.first)
    events.changed("catalog")
    await tv.play(BOTH, home.first)
    await until(lambda: kodi.shown == 0)
    await tv.subtitle("off")
    kodi.end()
    await until(lambda: tv.state().get("file") == str(home.second))
    await begun(tv)
    kodi.calls.clear()
    for video in (home.second, home.film):
        made = subtitled(video)
        events.changed("catalog")
        await tv.added(video, made)
    await until(lambda: [subtitle["name"] for subtitle in tv.state()["subtitles"]] == ["Opus 5.6"])
    await asyncio.sleep(0.05)
    assert asked(kodi, "Player.AddSubtitle") == [] and kodi.shown is None
    await tv.stop()
    await tv.added(home.film, made)
    assert asked(kodi, "Player.AddSubtitle") == []


async def test_one_that_is_made_while_the_film_begins_is_shown_with_it(home, kodi, tv):
    probed(home.film)
    start = await under_way(kodi, tv, tv.play(BOTH, home.film))
    made = subtitled(home.film)
    events.changed("catalog")
    await tv.added(home.film, made)
    assert asked(kodi, "Player.AddSubtitle") == []
    kodi.begin()
    await start
    await until(lambda: kodi.shown == 0)
    assert asked(kodi, "Player.AddSubtitle") == [{"playerid": 1, "subtitle": str(made)}]


async def test_a_translation_after_a_fansubs_was_deleted_is_loaded_under_the_same_name(home, kodi, tv):
    probed(home.film)
    await tv.play(BOTH, home.film)
    for source, by in (("fansub", "霧港字幕组"), ("translated", "Opus 5.6")):
        made = subtitled(home.film, source, by)
        events.changed("catalog")
        # Also when the TV has looked at the catalog by then.
        await until(lambda: tv._revision == events.revision)
        await tv.added(home.film, made)
        # Kodi says a moment later that it shows it.
        await until(lambda by=by: kodi.named == 0 and tv.state()["currentsubtitle"].get("name") == by)
        assert numbers(tv) == [0]
        await tv.leave_subtitle(made)
        made.unlink()
        chinese.refuse(made)
        events.changed("catalog")
        assert numbers(tv) == [] and kodi.shown is None
    assert asked(kodi, "Player.AddSubtitle") == [{"playerid": 1, "subtitle": str(made)}] * 2


async def test_a_kodi_that_does_not_load_it_is_no_harm(home, kodi, tv):
    probed(home.film)
    await tv.play(BOTH, home.film)
    kodi.refuse["Player.AddSubtitle"] = 1
    made = subtitled(home.film)
    events.changed("catalog")
    await tv.added(home.film, made)
    assert kodi.shown is None and tv.state()["active"]


async def test_what_kodi_shows_by_itself_it_says_a_second_later(monkeypatch, home, kodi, tv):
    monkeypatch.setattr(following, "LOOK", 10)
    monkeypatch.setattr(following, "RETRY", 0.1)
    kodi.subtitles[str(home.film)] = [ENGLISH]
    kodi.remembered[str(home.film)] = 0
    await tv.play(["ann"], home.film)
    await asyncio.sleep(0.05)
    assert not tv.state()["subtitleenabled"]
    kodi.settle()
    await until(lambda: tv.state()["subtitleenabled"])


async def test_the_next_subtitle_and_the_one_before(home, kodi, tv):
    kodi.subtitles[str(home.film)] = [ENGLISH, ENGLISH | {"index": 1}, ENGLISH | {"index": 2}]
    await tv.play(BOTH, home.film)
    for value, shown in (
        ("on", 0),
        ("next", 1),
        ("next", 2),
        ("next", 0),
        ("previous", 2),
        ("on", 2),
        ("off", None),
        ("next", 0),
    ):
        await tv.subtitle(value)
        assert kodi.shown == shown and tv.state()["currentsubtitle"].get("index") == shown
    await tv.subtitle("off")
    await tv.subtitle("previous")
    assert kodi.shown == 2
    await tv.play(BOTH, home.first)
    with pytest.raises(NotNow, match="There is no such subtitle"):
        await tv.subtitle("next")


async def test_a_film_without_subtitles_after_one_with_them(home, kodi, tv):
    kodi.subtitles[str(home.first)] = [ENGLISH, ENGLISH | {"index": 1}]
    await tv.play(BOTH, home.first)
    await tv.subtitle(1)
    await tv.play(BOTH, home.film)
    state = tv.state()
    assert state["file"] == str(home.film) and state["subtitles"] == [] == list(state["currentsubtitle"])
    assert not state["subtitleenabled"]
    await watched_to(tv, kodi, 30)


# ---------- web videos ----------


class FakeRelay:
    """A relay whose site answers, unless told otherwise."""

    refusing = False
    opened: list = []
    films: dict = {}
    # Whether the site sends the beginning.
    ready: asyncio.Event

    def __init__(self, video, start=0):
        self.video, self.start, self.closed = video, start, False
        self.url = f"http://127.0.0.1:8000/api/stream/relay/{id(self)}"

    async def open(self):
        await self.ready.wait()
        if FakeRelay.refusing:
            raise StreamRelayError("The site refused the video")
        self.opened.append(self)
        # It says how much is left.
        self.films[self.url] = self.video.duration and self.video.duration - self.start

    async def close(self):
        self.closed = True
        self.films.pop(self.url, None)


@pytest.fixture
def web(monkeypatch, kodi):
    """What the links give: `one` stream, or a picture and a sound that are `two`."""
    page = SimpleNamespace(
        one=Input("https://cdn.example/a.mp4", {"User-Agent": "yt"}), duration=600, wait=asyncio.Event()
    )
    page.wait.set()

    async def resolve(url, quality):
        await page.wait.wait()
        inputs = (page.one,) if url.endswith("one") else (page.one, page.one)
        return Video(f"The {url.rsplit('/')[-1]}", "Example", "1080p", page.duration, inputs)

    monkeypatch.setattr(following, "resolve_stream", resolve)
    monkeypatch.setattr(following, "Relay", FakeRelay)
    monkeypatch.setattr(FakeRelay, "opened", [])
    monkeypatch.setattr(FakeRelay, "refusing", False)
    monkeypatch.setattr(FakeRelay, "films", kodi.films)
    monkeypatch.setattr(FakeRelay, "ready", page.wait, raising=False)
    return page


async def test_a_web_video_has_its_name_and_quality(home, kodi, tv, web):
    await tv.play(BOTH, home.first)
    await watched_to(tv, kodi, 30)
    kodi.films["https://cdn.example/a.mp4"] = 600
    video = await tv.stream("https://site.example/one", "1080p")
    assert video.title == "The one" and kodi.player == 1
    assert kodi.file.startswith("https://cdn.example/a.mp4|User-Agent=yt&")
    expected = {"title": "The one", "source": "web", "quality": "1080p", "totaltime": 600, "people": [], "next": None}
    expected["file"] = "https://cdn.example/a.mp4"
    assert tv.state().items() >= expected.items()
    await until(lambda: tv.state()["speed"] == 1)
    assert tv.state().items() >= expected.items()
    assert place("ann", home.first) == near(30) and bookmarks.kept_sitting() is None
    await tv.play(BOTH, home.first)
    assert tv.state()["source"] == "file" and tv.state()["quality"] is None
    # And once more, which Kodi by itself makes a mess of.
    await tv.stream("https://site.example/one", "1080p")
    assert tv.state().items() >= expected.items()


async def test_a_relay_is_replaced_to_jump(kodi, tv, web):
    await tv.stream("https://site.example/two", "1080p")
    (first,) = FakeRelay.opened
    await begun(tv)
    kodi.time = 10
    await until(lambda: tv.state()["time"] == near(10))
    assert tv.state()["totaltime"] == 600
    kodi.slow = True
    await tv.skip(60)
    second = FakeRelay.opened[-1]
    assert second.start == near(70) and kodi.file == second.url
    # To the phones it is the same video, before Kodi has the new one and while it still gives the time of the old.
    await asyncio.sleep(0.05)
    assert kodi.time == 10
    assert tv.state().items() >= {"active": True, "title": "The two", "time": near(70)}.items()
    # The next jump goes on from there.
    await tv.skip(30)
    assert FakeRelay.opened[-1].start == near(100)
    # Kodi can still ask for all three.
    assert not first.closed and not second.closed
    kodi.begin()
    kodi.slow = False
    await until(lambda: tv._awaited is None)
    await until(lambda: [relay.closed for relay in FakeRelay.opened] == [True, True, False])
    kodi.time = 5
    await until(lambda: tv.state()["time"] == near(105))
    await tv.seek(50)
    assert FakeRelay.opened[-1].start == near(300)
    # The one that plays stays when the site refuses another.
    FakeRelay.refusing = True
    with pytest.raises(StreamRelayError):
        await tv.skip(30)
    assert tv.state()["time"] == near(300) and not FakeRelay.opened[-1].closed
    await tv.pause(True)
    await until(lambda: kodi.speed == 0)
    await tv.stop()
    assert FakeRelay.opened[-1].closed and not tv.state()["active"]


async def test_a_film_over_a_jump(home, kodi, tv, web):
    await tv.stream("https://site.example/two", "1080p")
    kodi.slow = True
    await tv.skip(60)
    start = asyncio.create_task(tv.play(BOTH, home.film))
    await until(lambda: kodi.file == str(home.film))
    kodi.begin()
    await start
    assert tv.state()["file"] == str(home.film)
    await until(lambda: [relay.closed for relay in FakeRelay.opened] == [True, True])


async def test_a_jump_while_kodi_is_told_of_the_one_before(kodi, tv, web, told):
    await tv.stream("https://site.example/two", "1080p")
    await begun(tv)
    told.clear()
    kodi.takes = {"Player.Open": 0.05}
    first = asyncio.create_task(tv.skip(60))
    await until(lambda: len(asked(kodi, "Player.Open")) == 2)
    await asyncio.gather(first, tv.skip(60))
    await until(lambda: not tv._awaited)
    assert kodi.file == FakeRelay.opened[-1].url and tv.state()["time"] == near(120)
    # The phones saw it go there step by step, and nothing else.
    assert {state["title"] for state in told} == {"The two"}
    times = [state["time"] for state in told]
    assert times == sorted(times)


async def test_a_relay_that_begins_while_the_next_is_fetched(kodi, tv, web):
    await tv.stream("https://site.example/two", "1080p")
    await begun(tv)
    kodi.slow = True
    await tv.skip(60)
    web.wait.clear()
    second = asyncio.create_task(tv.skip(60))
    await until(lambda: tv.state()["time"] == near(120))
    kodi.begin()
    await until(lambda: not tv._awaited)
    await asyncio.sleep(0.05)
    assert asked(kodi, "Player.Seek") == [] and tv.state()["time"] == near(120)
    # Something else is wanted instead, and is not to be had.
    third = asyncio.create_task(tv.stream("https://site.example/two", "1080p"))
    await second
    FakeRelay.refusing = True
    web.wait.set()
    with pytest.raises(StreamRelayError):
        await third
    assert tv.state()["time"] == near(60) and not FakeRelay.opened[-1].closed


async def test_a_paused_relay_stands_still_after_a_jump(kodi, tv, web):
    await tv.stream("https://site.example/two", "1080p")
    await tv.pause(True)
    kodi.slow = True
    for paused in (True, False, True):
        await tv.skip(30)
        assert tv.state()["speed"] == (0 if paused else 1)
        # Kodi has nothing to pause until the new one plays.
        await tv.pause(not paused)
        assert tv.state()["speed"] == (1 if paused else 0) and kodi.speed == 1
        kodi.begin()
        await until(lambda paused=paused: kodi.speed == (1 if paused else 0) and not tv._awaited)
        await until(lambda paused=paused: tv.state()["speed"] == (1 if paused else 0))


async def test_a_broadcast_without_an_end_neither_jumps_nor_pauses(kodi, tv, web):
    web.duration = 0
    await tv.stream("https://site.example/two", "1080p")
    for jump in (tv.seek, tv.skip):
        with pytest.raises(NotNow, match="This video can't jump"):
            await jump(50)
    with pytest.raises(NotNow, match="This video can't pause"):
        await tv.pause(True)


async def test_a_stop_calls_off_a_start(kodi, tv, web):
    web.wait.clear()
    start = asyncio.create_task(tv.stream("https://site.example/one", "1080p"))
    await until(lambda: tv.busy)
    await tv.stop()
    with pytest.raises(CalledOff, match="Called off"):
        await start
    assert kodi.file is None and asked(kodi, "Player.Open") == [] and not tv.busy


async def test_the_later_of_two_starts_wins(home, kodi, tv, web):
    web.wait.clear()
    start = asyncio.create_task(tv.stream("https://site.example/two", "1080p"))
    await until(lambda: tv.busy)
    await asyncio.gather(tv.play(["ann"], home.first), tv.play(["ben"], home.film), return_exceptions=True)
    with pytest.raises(CalledOff):
        await start
    await until(lambda: tv.state()["file"] == str(home.film))
    await asyncio.sleep(0.1)
    assert kodi.queue == [str(home.film)] and tv.state()["people"] == ["ben"]


async def test_a_relay_kodi_does_not_take_is_closed(kodi, tv, web):
    kodi.refuse = {"Player.Open": 1}
    with pytest.raises(KodiRefused):
        await tv.stream("https://site.example/two", "1080p")
    assert FakeRelay.opened[-1].closed and stream_relay.relays == {}


async def test_a_stop_calls_off_what_kodi_has_and_does_not_play_yet(home, kodi, tv, told):
    start = await under_way(kodi, tv, tv.play(BOTH, home.film))
    await tv.stop()
    with pytest.raises(CalledOff):
        await start
    assert kodi.file is None and not tv.busy and bookmarks.kept_sitting() is None
    await asyncio.sleep(0.05)
    assert not any(state["active"] for state in told)
    # What is started right after it is not what gets stopped.
    kodi.slow = False
    await tv.play(BOTH, home.first)
    await asyncio.sleep(0.15)
    assert kodi.file == str(home.first) and tv.state()["active"]


async def test_a_web_video_kodi_cannot_play(kodi, tv, web):
    kodi.broken.add("https://cdn.example/a.mp4")
    with pytest.raises(KodiRefused, match="does not play"):
        await tv.stream("https://site.example/one", "1080p")
    assert not tv.busy
