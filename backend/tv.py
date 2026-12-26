"""What is on the TV, who is watching it, and the bookmarks that move with it.

Kodi tells what it does as it does it, and is asked every 10 s besides; everybody else is answered from what is known
here. One opening of a title with the people watching it is a sitting. It goes on through the title's next files, over
the moment between two of them and over a restart of this service.
"""

import asyncio
import contextlib
import json
import logging
import math
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool

import bookmarks
import events
import library
import playlist
import subtitles
import tv_subtitles
from kodi_client import VIDEO, Kodi, KodiAway, KodiRefused, as_seconds, as_time
from stream_relay import Relay
from stream_resolver import Video, kodi_address, resolve_stream
from tv_subtitles import Subtitle

logger = logging.getLogger("interlace.tv")

# Seconds between two looks at Kodi while something is on, and between two tries to bring a file to its place.
LOOK = 10
RETRY = 1
# Seconds Kodi may take to start a file, and a sitting waits for the title's next one.
WAIT = 30
# Seconds after which whoever starts something gets an answer, whether it plays yet or not: the phones wait for 30.
ANSWER = 28
# Seconds in which one file follows another before nothing is on.
GAP = 3
# How many seconds from its place a file counts as there.
NEAR = 2
# Seconds the sound takes to begin again, those of a file that run at the ordinary speed before the next one opens, and
# those before them for which another speed is not worth it any more.
SOUND = 1.2
END = 2
SHORT = 5

# Kodi changes the speed only while it syncs playback to the display, and then stretches the sound of what it opens. The
# clock of a film that is opened like that is the display's. So this is off when a film begins, which leaves it Kodi's
# own clock, is on while one runs faster or slower, and only the sound is opened again.
_STRETCHES = "videoplayer.usedisplayasclock"

# As slow and as fast as Kodi plays with sound.
SLOWEST, FASTEST = 0.8, 1.5
_STREAMS = ["audiostreams", "currentaudiostream", "videostreams", "currentvideostream"]
_PROPERTIES = ["time", "totaltime", "speed", "position", "subtitles", "currentsubtitle", "subtitleenabled", *_STREAMS]


class NotNow(RuntimeError):
    """What was asked for doesn't fit what is on, in a sentence for a person."""


class CalledOff(NotNow):
    """A later start or a stop came before this one was done."""


@dataclass
class _Film:
    """What is on, as Kodi had it at `read`."""

    file: str
    title: str
    time: float = 0
    total: float = 0
    speed: float = 1
    # Kodi's numbers for its player and for the file's place in the queue.
    player: int = VIDEO
    position: int = 0
    streams: dict = field(default_factory=dict)
    # The subtitles as Kodi lists them and as they are offered, and the number of the one that is shown.
    listed: list[dict] = field(default_factory=list)
    subtitles: list[Subtitle] = field(default_factory=list)
    subtitle: int | None = None
    # The subtitle files deleted since it was opened, by path, each with Kodi's number for it.
    gone: dict[str, int | None] = field(default_factory=dict)
    read: float = field(default_factory=monotonic)


@dataclass
class _Web:
    """A web video, which Kodi knows by its address alone."""

    address: str
    video: Video
    relay: Relay | None = None


@dataclass
class _Sitting:
    people: list[str]
    title: str
    file: str
    # A new one for each file; the bookmarks tell by it whose place this sitting has moved.
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    # Whether it ends with this file.
    last: bool = False


@contextlib.contextmanager
def _logged() -> Iterator[None]:
    """What goes wrong while Kodi is followed is not the end of following it."""
    try:
        yield
    except (KodiAway, KodiRefused) as error:
        # The next look may find it.
        logger.warning("Kodi: %s", error)
    except Exception:
        logger.exception("Lost track of the TV")


class TV:
    def __init__(self, kodi: Kodi):
        self._kodi = kodi
        # One thing at a time: a command, or something Kodi said.
        self._turn = asyncio.Lock()
        self._task: asyncio.Task | None = None
        # The start under way, which can take a web video half a minute.
        self._starting: asyncio.Task | None = None
        # Whether it is known what Kodi does: it is asked once it is there.
        self._found = False
        self._volume: int | None = None
        self._muted: bool | None = None
        self._on: _Film | None = None
        # Whether the picture moves yet: Kodi counts a file as playing before it does.
        self._moving = False
        # What Kodi was sent and has not started, and whether it does.
        self._awaited: str | None = None
        self._outcome: asyncio.Future[bool] | None = None
        # The phones hear of it once it plays, and until then of no gap. A jump in a relay is nothing new to them.
        self._known = True
        # Where the file is on its way to. Until it is there that is where it stands, and no bookmark moves.
        self._target: float | None = None
        # Until when Kodi may name the subtitle before the one it was told to show.
        self._settled = 0.0
        # How fast it was asked to run, also after this file, and whether Kodi's setting for that is on.
        self._tempo = 1.0
        self._stretches = False
        self._web: _Web | None = None
        # The relay that is on, and those before it until it is: Kodi may still open one of them on its way, and ends
        # when it finds it gone.
        self._relays: list[Relay] = []
        self._playlist: playlist.Playlist | None = None
        # The catalog the playlist was read from.
        self._revision = 0
        self._sitting: _Sitting | None = None
        self._saved: tuple | None = None
        # What is to be done at which time, whatever Kodi says until then: "look", "reach" for the place a file has to
        # get to, "sound" when it can be stretched and "pace" when that has to end, "gone" when nothing is on, "over"
        # when the sitting is.
        self._due: dict[str, float] = {}
        # What the phones were last told, and when.
        self._told: tuple[dict, float] = ({}, 0)

    def start(self) -> None:
        self._task = asyncio.create_task(self._follow())

    async def close(self) -> None:
        """The sitting is kept, and goes on after a restart."""
        self._call_off()
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        await self._lose()

    @property
    def _relay(self) -> Relay | None:
        return self._web.relay if self._web else None

    @property
    def busy(self) -> bool:
        """Whether something is on or on its way."""
        return self._on is not None or (self._starting is not None and not self._starting.done())

    # ---------- what the phones are told ----------

    def state(self) -> dict:
        """What GET /api/player answers."""
        away = self._kodi.away or not self._found
        on = self._on if self._known and not away else None
        state = {
            "active": on is not None,
            "away": away,
            "volume": self._volume,
            "muted": self._muted,
            "people": [],
        }
        if on is None:
            return state
        position = self._position()
        shown = next((subtitle.shown for subtitle in on.subtitles if subtitle.shown["index"] == on.subtitle), {})
        sitting, web = self._sitting, "://" in on.file
        return state | {
            "playerid": on.player,
            "title": on.title,
            # The headers behind an address can have cookies in them.
            "file": on.file.partition("|")[0] if web else on.file,
            "source": "web" if web else "file",
            "quality": self._web.video.quality if self._web else None,
            "time": round(position, 3),
            "totaltime": round(on.total, 3),
            "percentage": round(position / on.total * 100, 3) if on.total else 0,
            "speed": on.speed,
            "tempo": self._tempo,
            **on.streams,
            "subtitles": [subtitle.shown for subtitle in on.subtitles],
            "currentsubtitle": shown,
            "subtitleenabled": bool(shown),
            "last": sitting is not None and sitting.last,
            "next": self._playlist.next if sitting and self._playlist and not sitting.last else None,
            "people": list(sitting.people) if sitting else [],
        }

    def _position(self) -> float:
        return self._target if self._target is not None else self._clock()

    def _clock(self) -> float:
        on = self._on
        return min(max(on.time + (monotonic() - on.read) * on.speed * self._moving, 0), on.total or math.inf)

    def _tell(self) -> None:
        """Tells the phones when the TV does something else than they reckon with; they run the clock themselves."""
        if not self._known:
            return
        state, now = self.state(), monotonic()
        told, at = self._told
        reckoned = told.get("time", 0) + (now - at) * told.get("speed", 0)
        clock = {"time": 0, "percentage": 0}
        if told | clock != state | clock or abs(state.get("time", 0) - reckoned) > 1:
            self._told = state, now
            events.changed("player")

    # ---------- commands ----------

    @contextlib.asynccontextmanager
    async def _command(self) -> AsyncIterator[None]:
        async with self._turn:
            try:
                yield
            finally:
                self._tell()
                # Wakes the follower, for what is due may be another by now.
                self._kodi.heard.put_nowait(("command", {}))

    def _need(self) -> _Film:
        if self._kodi.away:
            raise KodiAway("Kodi isn't running")
        if self._on is None:
            raise NotNow("Nothing is playing")
        return self._on

    async def play(self, people: Sequence[str], video: Path, position: float | None = None) -> None:
        """Plays a library file for these people, from `position` or where they are in it."""
        await self._start(self._play(people, video, position))

    async def _play(self, people: Sequence[str], video: Path, position: float | None) -> None:
        by = asyncio.get_running_loop().time() + ANSWER
        async with self._command():
            await self._save(at_rest=True)
            if position is None:
                position = await run_in_threadpool(bookmarks.place, people, video)
            following = await run_in_threadpool(playlist.of, video)
            # Kodi's queue begins with it, and gets the rest once it plays: a file that doesn't open is not to be
            # followed by the next.
            await self._kodi.look_for(str(video))
            await self._stretch(False)
            self._tempo = 1.0
            await self._kodi.call("Player.Open", item={"file": str(video)}, options={"resume": as_time(position)})
            self._sitting = _Sitting(list(people), library.title_of(str(video)), str(video))
            self._playlist, self._revision = following, events.revision
            media = following and following.file["media"]
            self._expect(_Film(str(video), video.name, position, media["duration"] if media else 0))
            self._target = position
            await self._keep()
        await self._begins(by)

    async def stream(self, url: str, quality: str) -> Video:
        """Plays what a web address gives."""
        return await self._start(self._stream(url, quality))

    async def _stream(self, url: str, quality: str) -> Video:
        by = asyncio.get_running_loop().time() + ANSWER
        video = await resolve_stream(url, quality)
        if len(video.inputs) == 1:
            await self._open(_Web(kodi_address(video.inputs[0]), video))
        else:
            await self._open_relay(Relay(video))
        await self._begins(by)
        return video

    async def _open_relay(self, relay: Relay) -> None:
        await relay.open()
        try:
            await self._open(_Web(relay.url, relay.video, relay))
        except BaseException:
            await relay.close()
            raise

    async def _open(self, web: _Web) -> None:
        async with self._command():
            await self._save(at_rest=True)
            await self._stretch(False)
            # Through the queue, since Kodi takes an address it is sent alone for music.
            await self._kodi.call("Playlist.Clear", playlistid=VIDEO)
            await self._kodi.call("Playlist.Add", playlistid=VIDEO, item={"file": web.address})
            await self._kodi.call("Player.Open", item={"playlistid": VIDEO, "position": 0})
            jumps = self._web is not None and self._web.video is web.video
            await self._end()
            self._playlist = None
            film = _Film(web.address, web.video.title, web.relay.start if web.relay else 0, web.video.duration)
            if jumps:
                film.speed = self._on.speed
            else:
                self._tempo = 1.0
            self._expect(film, web, jumps and self._known)

    async def _start(self, opening: Coroutine):
        async with self._turn:
            starting = self._set_off(opening)
        return await self._outcome_of(starting)

    def _set_off(self, opening: Coroutine) -> asyncio.Task:
        """Does one start at a time: a later one or a stop calls it off. That takes the turn, so that none is called off
        while it tells Kodi."""
        self._call_off()
        self._starting = asyncio.create_task(opening)
        return self._starting

    async def _outcome_of(self, starting: asyncio.Task):
        try:
            return await starting
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise CalledOff("Called off") from None

    def _call_off(self) -> None:
        if self._starting:
            self._starting.cancel()
        if self._relay:
            # Only a jump would have taken it there.
            self._target = None

    def _expect(self, film: _Film, web: _Web | None = None, known: bool = False) -> None:
        """Kodi was sent this and says when it has it on."""
        self._web = web
        if self._relay:
            self._relays.append(self._relay)
        self._on, self._awaited, self._target, self._moving = film, film.file, None, False
        self._outcome, self._known = asyncio.get_running_loop().create_future(), known
        # Whoever sent it waits for word of it, even when it is what was on before.
        self._told = {}, 0
        self._due = {"gone": monotonic() + WAIT, "over": monotonic() + WAIT}

    def _settle(self, plays: bool) -> None:
        """What Kodi was sent is on, or will not be."""
        self._awaited, self._known = None, True
        if self._outcome and not self._outcome.done():
            self._outcome.set_result(plays)

    async def _begins(self, by: float) -> None:
        """Waits for what was sent to play, so that whoever sent it hears when it doesn't."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout_at(by):
                if not await self._outcome:
                    raise KodiRefused("Player.Open", "it does not play")

    async def stop(self) -> None:
        """Stops what is on, and what is on its way there."""
        async with self._command():
            self._call_off()
            await self._save(at_rest=True)
            player = self._on.player if self._on else VIDEO
            await self._clear()
            await self._end()
            await self._kodi.call("Player.Stop", playerid=player)
            # What it was still opening is there for a moment longer, and is not to be taken for something new.
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(GAP):
                    while await self._read():
                        await asyncio.sleep(0.05)

    async def leave(self, path: Path) -> None:
        """Takes what is on off the TV when it plays from this file or folder, which is about to go."""
        if self._on and path in (Path(self._on.file), *Path(self._on.file).parents):
            with contextlib.suppress(KodiAway, KodiRefused):
                await self.stop()

    async def leave_subtitle(self, path: Path) -> None:
        """Goes on without a subtitle file, which is about to be deleted. Kodi lists it until the film is opened again."""
        async with self._command():
            on = self._on
            subtitle = next((item for item in on.subtitles if item.path == str(path)), None) if on else None
            if subtitle is None:
                return
            number = subtitle.shown["index"]
            if on.subtitle == number:
                with contextlib.suppress(KodiAway, KodiRefused):
                    await self._show(None)
            on.gone[subtitle.path] = number if subtitle.listed else None
            on.subtitles.remove(subtitle)

    async def added(self, video: Path, subtitle: Path) -> None:
        """Shows the Chinese subtitle just made for a video if that is on, unless somebody watching has chosen another
        one or none."""
        async with self._command():
            on = self._on
            # What has yet to begin gets it then.
            if on is None or on.file != str(video) or not self._moving:
                return
            # One of a name that was deleted is under its number again.
            on.gone.pop(str(subtitle), None)
            with _logged():
                await self._read_again()
                choice = await self._choice()
                shown = tv_subtitles.counterpart(choice, on.subtitles) if choice and choice["kind"] != "off" else None
                if shown and shown.path == str(subtitle):
                    # Kodi has to load it even if it lists one of that name, which is the one that was deleted.
                    await self._show(replace(shown, listed=False))

    async def watch(self, people: Sequence[str]) -> None:
        """Who is watching from now on. They can come in halfway through a file that nobody was."""
        async with self._command():
            on = self._need()
            if self._sitting:
                await self._save()
                self._sitting.people = list(people)
            else:
                if (title := library.title_of(on.file)) is None:
                    raise NotNow("Only what is in the library keeps a place")
                self._sitting = _Sitting(list(people), title, on.file)
                await self._line_up()
            self._saved = None
            await self._save(at_rest=True)
            await self._keep()

    async def stop_after_this(self, last: bool) -> None:
        async with self._command():
            self._need()
            if self._sitting is None:
                raise NotNow("Nobody is watching this")
            self._sitting.last = last
            await self._keep()
            await self._line_up()

    async def pause(self, paused: bool) -> None:
        async with self._command():
            on = self._need()
            if self._awaited:
                # There is nothing to pause yet. It will stand still as soon as it is there.
                on.speed = 0 if paused else 1
                return
            # Kodi's own rule.
            if not on.total:
                raise NotNow("This video can't pause")
            await self._kodi.call("Player.PlayPause", playerid=on.player, play=not paused)
            await self._look()

    async def run_at(self, tempo: float) -> None:
        """Runs what is on faster or slower, and what follows it by itself."""
        async with self._command():
            if not self._need().total:
                raise NotNow("This video can't change its speed")
            # Kodi counts in hundredths.
            self._tempo = round(tempo, 2)
            await self._keep_pace()

    async def _keep_pace(self) -> None:
        """Brings Kodi to the speed that was asked for. It forgets it with every file, and when the sound is opened
        again, and takes none while it is paused."""
        on = self._on
        if on is None or self._awaited or not self._moving:
            if on is None:
                await self._stretch(False)
            return
        # Paused, or somebody at the TV winds it on or back.
        if not SLOWEST <= on.speed <= FASTEST:
            return
        left = on.total - self._clock() - END
        tempo = self._tempo if left > (0 if self._stretches else SHORT) else 1.0
        if on.speed != tempo:
            if not self._stretches:
                await self._stretch(True)
                if "index" in (sound := on.streams["currentaudiostream"]):
                    await self._kodi.call("Player.SetAudioStream", playerid=on.player, stream=sound["index"])
                self._due["sound"] = monotonic() + SOUND
                return
            if self._due.get("sound", 0) > monotonic():
                return
            try:
                await self._kodi.call("Player.SetTempo", playerid=on.player, tempo=float(tempo))
            except KodiRefused:
                # The sound is not there yet.
                self._due["sound"] = monotonic() + RETRY
                return
            await self._look()
        if tempo != 1:
            self._due["pace"] = monotonic() + left / tempo
        else:
            await self._stretch(False)

    async def _stretch(self, on: bool) -> None:
        for name in ("sound", "pace"):
            self._due.pop(name, None)
        if self._stretches != on:
            await self._kodi.call("Settings.SetSettingValue", setting=_STRETCHES, value=on)
            self._stretches = on

    async def seek(self, percentage: float) -> None:
        on = self._need()
        if not on.total:
            raise NotNow("This video can't jump")
        await self._go(lambda: on.total * percentage / 100)

    async def skip(self, seconds: float) -> None:
        self._need()
        await self._go(lambda: self._position() + seconds)

    async def _go(self, where: Callable[[], float]) -> None:
        async with self._command():
            on = self._need()
            if not on.total and (self._relay or not self._awaited):
                raise NotNow("This video can't jump")
            second = max(where(), 0)
            if not self._relay:
                self._target = second
                if not self._awaited:
                    try:
                        await self._seek()
                    finally:
                        self._target = None
                return
            # A relay is not to be sought in: one that begins there takes its place. Until it does that is where the
            # video stands, for the phones and for the next jump.
            second = min(second, max(on.total - 5, 0))
            starting = self._set_off(self._open_relay(Relay(self._relay.video, second)))
            self._target = second
        try:
            with contextlib.suppress(CalledOff):
                await self._outcome_of(starting)
        except Exception:
            # The one before still plays.
            self._target = None
            self._tell()
            raise

    async def _seek(self) -> None:
        answer = await self._kodi.call("Player.Seek", playerid=self._on.player, value={"time": as_time(self._target)})
        self._on.time, self._on.read = as_seconds(answer["time"]), monotonic()

    async def audio(self, index: int) -> None:
        async with self._command():
            await self._kodi.call("Player.SetAudioStream", playerid=self._need().player, stream=index)
            await self._look()

    async def picture(self, index: int) -> None:
        async with self._command():
            await self._kodi.call("Player.SetVideoStream", playerid=self._need().player, stream=index)
            await self._look()

    async def subtitle(self, value: int | str) -> None:
        """Shows a subtitle, by its number or as off, on, next or previous, and keeps it for everyone watching."""
        async with self._command():
            on = self._need()
            offered = {subtitle.shown["index"]: subtitle for subtitle in on.subtitles}
            if value in ("on", "next", "previous") and offered:
                # Counted here: Kodi takes a moment to say what it has come to.
                numbers = list(offered)
                place = numbers.index(on.subtitle) if on.subtitle in offered else -1
                place = {"on": max(place, 0), "next": place + 1, "previous": max(place, 0) - 1}[value]
                value = numbers[place % len(numbers)]
            if value != "off" and value not in offered:
                raise NotNow("There is no such subtitle")
            chosen = offered.get(value)
            await self._show(chosen)
            await self._choose(chosen.choice if chosen else {"kind": "off"})

    async def _choose(self, choice: dict | None) -> None:
        """Keeps a subtitle for everyone watching, when it is one that can be found again."""
        for person in self._sitting.people if self._sitting and choice else []:
            await run_in_threadpool(bookmarks.save_subtitle_choice, person, Path(self._on.file), choice)

    async def _show(self, subtitle: Subtitle | None) -> None:
        on = self._on
        index = subtitle.shown["index"] if subtitle else None
        if subtitle is None:
            await self._kodi.call("Player.SetSubtitle", playerid=on.player, subtitle="off")
        elif subtitle.listed:
            await self._kodi.call("Player.SetSubtitle", playerid=on.player, subtitle=index, enable=True)
        else:
            await self._kodi.load_subtitle(on.player, subtitle.path)
        on.subtitle = index
        # Kodi takes up to a second to load one, and to say so.
        self._settled = self._due["look"] = monotonic() + RETRY

    async def volume(self, level: int) -> None:
        async with self._command():
            self._volume = await self._kodi.call("Application.SetVolume", volume=level)

    async def mute(self, muted: bool) -> None:
        async with self._command():
            self._muted = await self._kodi.call("Application.SetMute", mute=muted)

    async def delay(self, action: str, steps: int) -> None:
        """Moves the sound or the subtitles; Kodi knows only steps."""
        async with self._command():
            self._need()
            for _ in range(steps):
                await self._kodi.call("Input.ExecuteAction", action=action)

    # ---------- following Kodi ----------

    async def _follow(self) -> None:
        while True:
            wait = max(min(self._due.values()) - monotonic(), 0) if self._due else None
            try:
                async with asyncio.timeout(wait):
                    heard = await self._kodi.heard.get()
            except TimeoutError:
                heard = None
            async with self._turn:
                with _logged():
                    await (self._hear(*heard) if heard else self._do_due())
                with _logged():
                    await self._keep_pace()
                with _logged():
                    self._tell()

    async def _hear(self, name: str, data: dict) -> None:
        match name:
            case "connected":
                await self._pick_up()
            case "lost":
                await self._lose()
            case "Application.OnVolumeChanged":
                self._volume, self._muted = round(data["volume"]), data["muted"]
            case "Player.OnPlay":
                self._moving = False
                await self._look(again=True)
            case "Player.OnAVStart":
                await self._started()
            case "Player.OnStop":
                await self._stopped(data.get("end", False))
            case "Player.OnPause":
                if await self._look():
                    await self._save(at_rest=True)
            case "Player.OnResume" | "Player.OnSpeedChanged" | "Player.OnAVChange":
                await self._look()
            case "subtitle":
                await self._sent(data["path"])
            case "Player.OnSeek" if not self._awaited:
                # Somebody at the TV knows better where to go. Where it went may be old news by now, so Kodi is asked.
                self._target = None
                if await self._look():
                    await self._save(at_rest=self._on.speed == 0)

    async def _sent(self, path: str) -> None:
        """A phone sent a subtitle, and Kodi is loading it. It is as good as picked."""
        if self._on:
            # One of a name that was deleted is under its number again.
            self._on.gone.pop(path, None)
        await self._line_up()
        file = self._playlist.file if self._playlist else {"subtitles": []}
        await self._choose(next((tv_subtitles.kept(sent) for sent in file["subtitles"] if sent["path"] == path), None))
        # That takes up to a second, and Kodi doesn't say when it is done.
        self._due["look"] = monotonic() + RETRY

    async def _do_due(self) -> None:
        now = monotonic()
        for name in list(self._due):
            if self._due.get(name, math.inf) > now:
                continue
            del self._due[name]
            match name:
                case "look":
                    if await self._look():
                        await self._save()
                        if self._revision != events.revision:
                            await self._line_up()
                case "reach":
                    if await self._look():
                        await self._reach()
                case "gone":
                    await self._clear()
                    self._moving = True
                    await self._look()
                case "over":
                    await self._end()

    async def _pick_up(self) -> None:
        """Goes on from before the connection, or this service, broke off."""
        application = await self._kodi.call("Application.GetProperties", properties=["volume", "muted"])
        self._volume, self._muted = application["volume"], application["muted"]
        self._stretches = (await self._kodi.call("Settings.GetSettingValue", setting=_STRETCHES))["value"]
        if kept := await run_in_threadpool(bookmarks.kept_sitting):
            self._sitting = _Sitting(
                json.loads(kept["people"]), kept["title_id"], kept["file"], kept["sitting"], bool(kept["last"])
            )
            self._due["over"] = monotonic() + WAIT
        self._moving = True
        try:
            if await self._look():
                if SLOWEST <= self._on.speed <= FASTEST:
                    self._tempo = self._on.speed
                await self._line_up()
        finally:
            self._found = True

    async def _lose(self) -> None:
        """Forgets what is on, but for the sitting's row: with it `_pick_up` goes on."""
        self._found = False
        await self._save(at_rest=True)
        await self._clear()
        self._due.clear()
        self._sitting = self._volume = self._muted = None
        self._stretches = False

    async def _look(self, again: bool = False, moves: bool = False) -> bool:
        """Asks Kodi what is on; false while that is nothing, or not yet what it was sent. `again` is for a file
        that begins anew, `moves` for one whose picture does."""
        self._due["look"] = min(self._due.get("look", math.inf), monotonic() + LOOK)
        settling = monotonic() < self._settled
        found = await self._read()
        if found is None or self._awaited not in (None, found.file):
            if self._on is None:
                del self._due["look"]
            elif not self._awaited:
                # Between two files. If there is no second, Kodi says so.
                self._due.setdefault("gone", monotonic() + GAP)
                self._due.setdefault("over", monotonic() + WAIT)
            return False
        if not self._awaited:
            self._due.pop("gone", None)
        elif not moves:
            # Until then Kodi can still give the time of what was on before.
            found.time, found.speed = self._on.time, self._on.speed
        if self._on and self._on.file == found.file and (not again or self._awaited):
            if settling and found.listed == self._on.listed:
                found.subtitle = self._on.subtitle
            found.gone = self._on.gone
            self._on = found
        else:
            await self._meet(found)
        file = self._playlist.file if self._playlist else None
        found.subtitles = tv_subtitles.offered(found.listed, file, found.gone)
        return True

    async def _read(self) -> _Film | None:
        players = await self._kodi.call("Player.GetActivePlayers")
        player = next((player["playerid"] for player in players if player["type"] in ("video", "audio")), None)
        if player is None:
            return None
        try:
            item = await self._kodi.call("Player.GetItem", playerid=player, properties=["title", "file"])
            properties = await self._kodi.call("Player.GetProperties", playerid=player, properties=_PROPERTIES)
            # Of a speed between two whole ones only the skin is told.
            labels = await self._kodi.call("XBMC.GetInfoLabels", labels=["Player.PlaySpeed"])
        except KodiRefused:
            return None  # gone since the first question
        item = item["item"]
        if not (file := item.get("file")):
            return None
        web = self._web if self._web and self._web.address == file else None
        listed = properties["subtitles"]
        # At the beginning Kodi can still name the one that was shown in the file before.
        subtitle = properties["currentsubtitle"].get("index") if properties["subtitleenabled"] else None
        # For an address Kodi has no better name than all of it.
        name = urlsplit(file).hostname if "://" in file else item.get("label")
        return _Film(
            file=file,
            title=web.video.title if web else item.get("title") or name or "",
            time=as_seconds(properties["time"]) + self._offset(file),
            # The length Kodi has for a relay is what is left from its beginning.
            total=web.video.duration if web and self._relay else as_seconds(properties["totaltime"]),
            speed=float(labels["Player.PlaySpeed"] or 1) if properties["speed"] == 1 else properties["speed"],
            player=player,
            position=properties["position"],
            streams={name: properties[name] for name in _STREAMS},
            listed=listed,
            subtitles=tv_subtitles.offered(listed, None),
            subtitle=subtitle if subtitle in range(len(listed)) else None,
        )

    def _offset(self, file: str) -> float:
        """Where in the video Kodi's clock begins: that of a relay begins with the relay."""
        return self._relay.start if self._relay and self._relay.url == file else 0

    async def _meet(self, film: _Film) -> None:
        """Another file is on. The sitting goes on with it when it is of its title, else it is over."""
        file, sitting = film.file, self._sitting
        title, revision, target = library.title_of(file), events.revision, None
        following = await run_in_threadpool(playlist.of, Path(file)) if title else None
        theirs = sitting is not None and sitting.title == title
        # One that runs already when Kodi is found, and is the sitting's, is only picked up.
        begins = theirs and not (self._moving and sitting.file == file)
        if begins and not self._moving:
            target = await run_in_threadpool(bookmarks.place, sitting.people, Path(file))
        self._on, self._playlist, self._revision, self._target = film, following, revision, target
        if self._web and self._web.address != file:
            self._web = None
            await self._let_go()
        if not theirs:
            self._tempo = 1.0
            await self._end()
            return
        self._due.pop("over", None)
        if begins:
            sitting.file, sitting.id, sitting.last = file, str(uuid.uuid4()), False
            await self._keep()

    async def _started(self) -> None:
        """The picture moves."""
        paused = self._awaited is not None and self._on.speed == 0
        if not await self._look(moves=True):
            return
        self._settle(True)
        self._moving = True
        for name in ("gone", "over"):
            self._due.pop(name, None)
        await self._let_go()
        await self._reach()
        await self._line_up()
        await self._show_choice()
        # Without a choice Kodi says which subtitle it shows after a second, and only when asked.
        self._due["look"] = monotonic() + RETRY
        if paused:
            await self._kodi.call("Player.PlayPause", playerid=self._on.player, play=False)
            self._on.speed = 0

    async def _reach(self) -> None:
        """Brings the file to where it has to go. A relay gets there by the next one."""
        if self._target is None or self._relay:
            return
        if abs(self._clock() - self._target) > NEAR:
            try:
                await self._seek()
            except KodiRefused as error:
                logger.warning("%s; trying again", error)
                self._due["reach"] = monotonic() + RETRY
                return
        self._target = None

    async def _stopped(self, ended: bool) -> None:
        now = monotonic()
        if self._awaited:
            # What was on before it, or Kodi can't play it. That shows in a moment.
            self._due["gone"] = self._due["over"] = min(self._due.get("gone", math.inf), now + GAP)
        elif self._on:
            await self._save(at_rest=True)
            if self._sitting and self._sitting.last:
                await self._end()
            self._due["over"] = now + WAIT
            if ended and self._sitting and self._playlist and self._playlist.after:
                self._on.time, self._moving = self._clock(), False
                self._due["gone"] = now + GAP
            else:
                await self._clear()

    async def _read_again(self) -> None:
        """Takes the file and what follows it from the catalog when that has changed: one more may have arrived, or one
        be gone, and so with its subtitles."""
        on = self._on
        if self._revision != events.revision and library.title_of(on.file):
            self._revision = events.revision
            self._playlist = await run_in_threadpool(playlist.of, Path(on.file))
        on.subtitles = tv_subtitles.offered(on.listed, self._playlist and self._playlist.file, on.gone)

    async def _line_up(self) -> None:
        """Has Kodi's queue hold what follows this file, and nothing else."""
        sitting, on = self._sitting, self._on
        if on is None or self._awaited:
            return
        await self._read_again()
        if sitting is None:
            return
        wanted = self._playlist.after if self._playlist and not sitting.last else []
        queue = await self._kodi.call("Playlist.GetItems", playlistid=VIDEO, properties=["file"])
        files = [item["file"] for item in queue.get("items", [])]
        here = on.position
        if files[here : here + 1] != [on.file] or files[here + 1 :] == wanted:
            return
        for position in reversed(range(here + 1, len(files))):
            await self._kodi.call("Playlist.Remove", playlistid=VIDEO, position=position)
        if wanted:
            await self._kodi.look_for(*wanted)
            await self._kodi.call("Playlist.Add", playlistid=VIDEO, item=[{"file": path} for path in wanted])

    async def _choice(self) -> dict | None:
        """The subtitle the people watching chose in this file or, before it, in another of its title, else its Chinese
        one."""
        if self._playlist is None:
            return None
        people = self._sitting.people if self._sitting else []
        return await run_in_threadpool(subtitles.choice, people, Path(self._on.file))

    async def _show_choice(self) -> None:
        """Shows it whatever Kodi shows of its own accord, which it does not say for a second."""
        choice = await self._choice()
        if choice and choice["kind"] == "off":
            await self._show(None)
        elif choice and (subtitle := tv_subtitles.counterpart(choice, self._on.subtitles)):
            await self._show(subtitle)

    # ---------- the sitting ----------

    async def _save(self, at_rest: bool = False) -> None:
        """Moves the bookmarks of whoever is watching to where the file is. The phones' catalogs hear of it when a
        file is begun and when it comes to rest, not every 10 s."""
        sitting, on = self._sitting, self._on
        if sitting is None or on is None or self._awaited or self._target is not None or not on.total:
            return
        position = self._clock()
        saved, before = (sitting.id, round(position)), self._saved
        # Paused, it stays where it was.
        if saved != before:
            await run_in_threadpool(
                bookmarks.save_progress, sitting.people, Path(on.file), position, on.total, sitting.id, "tv"
            )
            self._saved = saved
        if at_rest or before is None or before[0] != sitting.id:
            events.changed("catalog")

    async def _keep(self) -> None:
        sitting = self._sitting
        await run_in_threadpool(
            bookmarks.keep_sitting, sitting.people, sitting.title, sitting.file, sitting.id, sitting.last
        )

    async def _end(self) -> None:
        """Nobody is watching any more."""
        self._due.pop("over", None)
        if self._sitting:
            self._sitting = None
            await run_in_threadpool(bookmarks.drop_sitting)

    async def _clear(self) -> None:
        """Nothing is on any more."""
        self._settle(False)
        self._on = self._target = self._playlist = self._web = None
        for name in ("look", "reach", "gone"):
            self._due.pop(name, None)
        await self._let_go()

    async def _let_go(self) -> None:
        """Closes the relays that are not on any more."""
        for relay in [relay for relay in self._relays if relay is not self._relay]:
            self._relays.remove(relay)
            await relay.close()
