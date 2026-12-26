"""Kodi for the tests: its JSON-RPC over TCP as Kodi 21.3 speaks it, with a queue, and a clock that a test moves.

It announces what it does back to back with its answers and without separators. What it does was seen on the real one:
- An opened file is announced with OnPlay and counts as playing at its place at once; the picture moves with OnAVStart.
- Opening a file over another announces no stop for the one before, and until the picture moves the time is still that
  one's. What was opened in between is opened first, and one that is gone by then ends the last one too.
- When a file ends the next one of the queue is announced milliseconds later. One that can't be opened ends the queue.
- A stop while it still opens a file is answered at once, and done a moment later.
- A web address that is opened by itself plays as music, through the queue as a video.
- What has no known length can't be paused.
- An address it has played before it takes from its database, spoilt.
- A file begins with the subtitle it was last shown with. Which one that is Kodi says a second later; until then it names
  the one of the file before it, even when there are none. One it is told to show it names a moment later. It announces
  neither.
- It lists a file's folder when it opens the file, and any folder it is to find music in. What came into one after that it
  takes for missing. A subtitle like that is in its list all the same, and it shows none.
- A subtitle file that is deleted stays in its list, and one it is given again keeps its number there.
- Another speed it takes only while it syncs playback to the display and does not pause, and not for a moment after its
  sound was opened again, which puts it back to 1. So does the next file.
"""

import asyncio
import contextlib
import json
import re
from collections.abc import Iterable
from pathlib import Path

import kodi_client
from kodi_client import as_seconds, as_time

_INVALID = {"code": -32602, "message": "Invalid params."}
_FAILED = {"code": -32100, "message": "Failed to execute method."}
_NOTHING = {"index": 0, "language": "", "name": ""}
_LANGUAGES = {"en": "eng", "zh": "chi"}


class _Error(Exception):
    pass


async def until(condition, seconds: float = 3):
    """Waits for something to become true, and gives what it became."""
    async with asyncio.timeout(seconds):
        while not (value := condition()):
            await asyncio.sleep(0.005)
    return value


class FakeKodi:
    def __init__(self):
        # What can be played and how long it is, what can't be opened though it is there, and what subtitles Kodi finds.
        # Of an address only what is before the headers counts.
        self.films: dict[str, float] = {}
        self.broken: set[str] = set()
        self.subtitles: dict[str, list[dict]] = {}
        # The number of each subtitle file it was given.
        self._given: dict[str, int] = {}
        # Whether a file waits for `begin()` before its picture moves.
        self.slow = False
        # How many times more each of these methods fails, and how long each takes to answer.
        self.refuse: dict[str, int] = {}
        self.takes: dict[str, float] = {}
        # Whether it hangs: it takes everything and answers nothing.
        self.frozen = False
        self.queue: list[str] = []
        self.played: set[str] = set()
        self.position = -1
        self.player = 1
        self.file: str | None = None
        self.time = 0.0
        # What was opened and waits, and where the last of it begins.
        self._waiting: list[str] = []
        self._place = 0.0
        self.speed = 0
        # How fast it runs when it runs, whether it may be told to, and how often it refuses to after its sound was opened.
        self.tempo = 1.0
        self.syncs = False
        self.settling = 0
        # The subtitle on the screen, the one it says is there, and the last one of each file.
        self.shown: int | None = None
        self.named: int | None = None
        self.remembered: dict[str, int | None] = {}
        # What was in each folder when it last listed it.
        self._listed: dict[Path, set[Path]] = {}
        self.volume, self.muted = 50, False
        # What it was asked to do, without the questions.
        self.calls: list[tuple[str, dict]] = []
        # What it is about to announce.
        self._said: list[dict] = []
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    # ---------- the server ----------

    async def start(self, port: int = 0) -> int:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", port)
        return self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        if self._server:
            self._server.close()
            for writer in list(self._writers):
                writer.close()
            await self._server.wait_closed()
            self._server = None

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        with contextlib.suppress(ConnectionError):
            async for request in kodi_client.messages(reader):
                if self.frozen:
                    continue
                try:
                    answer = {"result": self._answer(request["method"], request.get("params") or {})}
                except _Error as error:
                    answer = {"error": error.args[0]}
                if wait := self.takes.get(request["method"]):
                    await asyncio.sleep(wait)
                self._send({"jsonrpc": "2.0", "id": request["id"]} | answer, [writer])
                self._flush()
        self._writers.discard(writer)
        writer.close()

    def _send(self, message: dict, writers: Iterable[asyncio.StreamWriter]) -> None:
        for writer in writers:
            writer.write(json.dumps(message, separators=(",", ":")).encode())

    def _answer(self, method: str, params: dict):
        if not method.startswith(("Player.Get", "Playlist.Get", "Application.Get", "Settings.Get", "XBMC.Get", "JSONRPC.")):
            self.calls.append((method, params))
        if self.refuse.get(method, 0):
            self.refuse[method] -= 1
            raise _Error(_FAILED)
        return getattr(self, "_" + method.replace(".", "_"))(**params)

    def _announce(self, name: str, **data) -> None:
        self._said.append({"jsonrpc": "2.0", "method": name, "params": {"sender": "xbmc", "data": data}})

    def _flush(self) -> None:
        for announcement in self._said:
            self._send(announcement, self._writers)
        self._said.clear()

    # ---------- somebody at the TV ----------

    def begin(self, at: float | None = None) -> None:
        """The picture moves, from where the file was to begin or from elsewhere."""
        if any(file.partition("|")[0] not in self.films for file in self._waiting):
            self.stop()
            return
        self._waiting.clear()
        self.time = self._place if at is None else at
        self._announce("Player.OnAVStart", player={"playerid": self.player, "speed": 1})
        self._announce("Player.OnAVChange", player={"playerid": self.player, "speed": 1})
        self._flush()

    def settle(self) -> None:
        """A second into the file it says which subtitle it shows."""
        self.named = self.shown

    def end(self) -> None:
        """The file is over, and the next in the queue begins."""
        self._stop(end=True)
        if self.position + 1 < len(self.queue):
            self._open(self.position + 1)
        self._flush()

    def put_on(self, file: str, at: float = 0) -> None:
        """Somebody picks a file at the TV."""
        self.queue = [file]
        self._open(0, at)
        self._flush()

    def pause(self) -> None:
        self._Player_PlayPause(self.player, False)
        self._flush()

    def stop(self) -> None:
        self._stop(end=False)
        self._flush()

    def seek(self, seconds: float) -> None:
        self._Player_Seek(self.player, {"time": as_time(seconds)})
        self._flush()

    def turn(self, volume: int) -> None:
        self._Application_SetVolume(volume)
        self._flush()

    # ---------- what plays ----------

    def _open(self, position: int, at: float = 0) -> None:
        if not self.slow or self.file is None:
            self.time = at
        self.position, self.file, self.speed, self._place = position, self.queue[position], 1, at
        self.tempo = 1.0
        self.shown = self.remembered.get(self.file)
        self._list(Path(self.file).parent)
        self.played.add(self.file)
        self._announce("Player.OnPlay", player={"playerid": self.player, "speed": 1})
        if self.file.partition("|")[0] in self.broken:
            self._stop(end=False)
        elif self.slow:
            self._waiting.append(self.file)
        else:
            self._announce("Player.OnAVChange", player={"playerid": self.player, "speed": 1})
            self._announce("Player.OnAVStart", player={"playerid": self.player, "speed": 1})
            self._announce("Player.OnAVChange", player={"playerid": self.player, "speed": 1})

    def _stop(self, end: bool) -> None:
        self.file, self.speed = None, 0
        self._waiting.clear()
        self._announce("Player.OnStop", end=end, item={"type": "unknown"})

    def _list(self, folder: Path) -> None:
        self._listed[folder] = set(folder.glob("*"))

    def _finds(self, path: Path) -> bool:
        return path in self._listed[path.parent] if path.parent in self._listed else path.exists()

    def _length(self) -> float:
        return self.films.get(self.file.partition("|")[0], 0) if self.file else 0

    def _need(self, playerid: int) -> None:
        if self.file is None or playerid != self.player:
            raise _Error(_FAILED)

    # ---------- the methods ----------

    def _JSONRPC_Ping(self):
        return "pong"

    def _Application_GetProperties(self, properties):
        return {"volume": self.volume, "muted": self.muted}

    def _Application_SetVolume(self, volume):
        self.volume = volume
        self._announce("Application.OnVolumeChanged", volume=float(volume), muted=self.muted)
        return volume

    def _Application_SetMute(self, mute):
        self.muted = mute
        self._announce("Application.OnVolumeChanged", volume=float(self.volume), muted=mute)
        return mute

    def _Player_GetActivePlayers(self):
        if self.file is None:
            return []
        return [{"playerid": self.player, "playertype": "internal", "type": "video" if self.player else "audio"}]

    def _Player_GetItem(self, playerid, properties):
        name = Path(self.file).name if self.file else ""
        return {"item": {"file": self.file or "", "label": name, "title": "", "type": "unknown"}}

    def _Player_GetProperties(self, playerid, properties):
        listed, named = self.subtitles.get(self.file, []), {}
        if self.named is not None:
            named = listed[self.named] if self.named < len(listed) else _NOTHING | {"index": self.named}
        known = {
            "time": as_time(self.time),
            "totaltime": as_time(self._length()),
            "speed": self.speed,
            "position": self.position,
            "subtitles": listed,
            "currentsubtitle": named,
            "subtitleenabled": self.named is not None,
            "audiostreams": [{"index": 0, "language": "eng", "name": "Stereo"}],
            "currentaudiostream": {"index": 0, "language": "eng", "name": "Stereo"},
            "videostreams": [],
            "currentvideostream": {},
        }
        return {name: known[name] for name in properties}

    def _Player_Open(self, item, options=None):
        if "file" in item:
            file = item["file"]
            if file.startswith("/") and not self._finds(Path(file)):
                raise _Error(_INVALID)
            self.player, self.queue = 0 if "://" in file else 1, [file]
            self._open(0, as_seconds((options or {}).get("resume", as_time(0))))
        else:
            if item["position"] >= len(self.queue):
                raise _Error(_INVALID)
            self.player = item["playlistid"]
            self._open(item["position"])
        return "OK"

    def _Player_Stop(self, playerid):
        if self.file is not None:
            self._need(playerid)
            if self._waiting:
                self._announce("Player.OnAVChange", player={"playerid": self.player, "speed": 1})
                asyncio.get_running_loop().call_later(0.1, self.stop)
            else:
                self._stop(end=False)
        return "OK"

    def _Player_PlayPause(self, playerid, play):
        self._need(playerid)
        if not self._length():
            raise _Error(_FAILED)
        if self.speed != play:
            self.speed = int(play)
            name = "Player.OnResume" if play else "Player.OnPause"
            self._announce(name, player={"playerid": self.player, "speed": self.speed})
        return {"speed": self.speed}

    def _Player_SetTempo(self, playerid, tempo):
        self._need(playerid)
        # It takes a whole number for no number at all.
        if not isinstance(tempo, float):
            raise _Error(_INVALID)
        if self.settling or not self.syncs or not self.speed or not self._length():
            self.settling = max(self.settling - 1, 0)
            raise _Error(_FAILED)
        if 0.75 < tempo < 1.55:
            self.tempo = tempo
        self._announce("Player.OnSpeedChanged", player={"playerid": self.player, "speed": 1})
        return {"tempo": self.tempo}

    def _Player_SetAudioStream(self, playerid, stream):
        self._need(playerid)
        self.tempo, self.settling = 1.0, 1
        self._announce("Player.OnAVChange", player={"playerid": self.player, "speed": self.speed})
        return "OK"

    def _Settings_GetSettingValue(self, setting):
        return {"value": self.syncs}

    def _Settings_SetSettingValue(self, setting, value):
        self.syncs = value
        if not value:
            self.tempo = 1.0
        return True

    def _XBMC_GetInfoLabels(self, labels):
        return {"Player.PlaySpeed": f"{self.speed * self.tempo:.2f}" if self.file else ""}

    def _Player_Seek(self, playerid, value):
        self._need(playerid)
        self.time = self._place = min(as_seconds(value["time"]), self._length() - 1)
        self._announce("Player.OnSeek", player={"playerid": self.player, "speed": self.speed, "time": as_time(self.time)})
        self._announce("Player.OnAVChange", player={"playerid": self.player, "speed": self.speed})
        return {"time": as_time(self.time), "percentage": 0, "totaltime": as_time(self._length())}

    def _Player_SetSubtitle(self, playerid, subtitle, enable=False):
        self._need(playerid)
        if subtitle != "off" and subtitle not in range(len(self.subtitles.get(self.file, []))):
            raise _Error(_INVALID)
        self._show(None if subtitle == "off" else subtitle)
        return "OK"

    def _Player_AddSubtitle(self, playerid, subtitle):
        self._need(playerid)
        listed = self.subtitles.setdefault(self.file, [])
        # It reads the name, behind that of the video, for the language.
        words = re.split(r"[ .-]+", Path(subtitle).stem.removeprefix(Path(self.file).stem).lstrip(" .-"))
        language = next((_LANGUAGES[word] for word in words if word in _LANGUAGES), "")
        name = " ".join([*(word for word in words if word not in _LANGUAGES), "(External)"])
        number = self._given.setdefault(subtitle, len(listed))
        listed[number:number + 1] = [{"index": number, "language": language, "name": name}]
        self._show(number if self._finds(Path(subtitle)) else None)
        return "OK"

    def _show(self, subtitle: int | None) -> None:
        self.shown = self.remembered[self.file] = subtitle
        asyncio.get_running_loop().call_later(0.01, self.settle)

    def _Playlist_Clear(self, playlistid):
        self.queue, self.position = [], -1
        return "OK"

    def _Playlist_Add(self, playlistid, item):
        entries = item if isinstance(item, list) else [item]
        if playlistid == kodi_client.MUSIC:
            for entry in entries:
                self._list(Path(entry["directory"]))
            raise _Error(_INVALID)
        files = [entry["file"] for entry in entries]
        found = [file for file in files if "://" in file or self._finds(Path(file))]
        if not found:
            raise _Error(_INVALID)
        self.queue += [file.replace("|", "/|") if "://" in file and file in self.played else file for file in found]
        return "OK"

    def _Playlist_Remove(self, playlistid, position):
        if position == self.position or position >= len(self.queue):
            raise _Error(_INVALID)
        del self.queue[position]
        return "OK"

    def _Playlist_GetItems(self, playlistid, properties):
        items = [{"file": file, "label": Path(file).name, "title": "", "type": "unknown"} for file in self.queue]
        return {"items": items} if items else {}

    def _Input_ExecuteAction(self, action):
        return "OK"
