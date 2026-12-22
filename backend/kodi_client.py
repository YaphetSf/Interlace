import asyncio
from pathlib import Path

import httpx

import config
from stream_relay import (
    fork_relay,
    relay_paused,
    relay_playback_url,
    relay_stream_info,
    relay_token_from_url,
    release_relay,
    toggle_relay,
)

PLAYER_PROPS = [
    "percentage",
    "time",
    "totaltime",
    "speed",
    "audiostreams",
    "currentaudiostream",
    "videostreams",
    "currentvideostream",
    "subtitles",
    "currentsubtitle",
    "subtitleenabled",
]

ITEM_PROPS = ["title", "art", "file", "season", "episode", "showtitle"]


def _secs(t):
    if not t:
        return 0
    return t.get("hours", 0) * 3600 + t.get("minutes", 0) * 60 + t.get("seconds", 0)


class Kodi:
    def __init__(self):
        self.url = config.KODI_RPC_URL
        self.auth = (config.KODI_USER, config.KODI_PASS)
        self._client = httpx.AsyncClient(timeout=10, auth=self.auth)
        # Serializes relay restarts so rapid seeks can't fork multiple
        # competing ffmpeg pipes for the same playback.
        self._relay_restart_lock = asyncio.Lock()

    async def close(self):
        await self._client.aclose()

    async def _call(self, method, params=None):
        payload = {"jsonrpc": "2.0", "id": "ic", "method": method, "params": params or {}}
        r = await self._client.post(self.url, json=payload)
        r.raise_for_status()
        data = r.json()
        if "error" in data:
            raise RuntimeError(data["error"].get("message", "kodi error"))
        return data.get("result")

    async def _active_player(self):
        players = await self._call("Player.GetActivePlayers") or []
        for p in players:
            if p.get("type") in ("video", "audio"):
                return p["playerid"]
        return players[0]["playerid"] if players else None

    async def play_file(self, path):
        # Some Kodi builds (seen on v21/Omega) reject the documented
        # {"item": {"file": ...}} form with "Invalid params", and the
        # {"item": {"path": <file>}} form treats the file as a directory
        # (GetDirectory error) so nothing plays. The reliable path: load the
        # file's folder into the video playlist, then open it at the file's
        # position. Siblings stay queued after it (handy for episodes), except
        # those of a loose file, which are other titles.
        parent = path.rsplit("/", 1)[0] + "/" if "/" in path else path
        loose = Path(path).parent == config.DOWNLOAD_DIR.resolve()
        base = path.rsplit("/", 1)[-1]
        await self._call("Playlist.Clear", {"playlistid": 1})
        await self._call(
            "Playlist.Add",
            {"playlistid": 1, "item": {"file": path} if loose else {"directory": parent, "media": "video"}},
        )
        listing = await self._call("Playlist.GetItems", {"playlistid": 1, "properties": ["file"]}) or {}
        entries = listing.get("items") or []
        position = next(
            (i for i, it in enumerate(entries) if it.get("file") == path),
            None,
        )
        if position is None:
            position = next(
                (i for i, it in enumerate(entries) if it.get("label") == base),
                None,
            )
        if position is None:
            raise RuntimeError(f"file not found in folder listing: {path}")
        return await self._call(
            "Player.Open", {"item": {"playlistid": 1, "position": position}}
        )

    async def play_stream(self, url):
        await self._call("Playlist.Clear", {"playlistid": 1})
        await self._call(
            "Playlist.Add",
            {"playlistid": 1, "item": {"file": url}},
        )
        return await self._call(
            "Player.Open", {"item": {"playlistid": 1, "position": 0}}
        )

    async def now_playing(self):
        app = await self._call("Application.GetProperties", {"properties": ["volume", "muted"]})
        pid = await self._active_player()
        if pid is None:
            return {"active": False, "volume": app.get("volume"), "muted": app.get("muted")}
        props = await self._call(
            "Player.GetProperties", {"playerid": pid, "properties": PLAYER_PROPS}
        )
        item = (await self._call("Player.GetItem", {"playerid": pid, "properties": ITEM_PROPS})).get("item", {})
        file = item.get("file", "")
        relay_token = relay_token_from_url(file)
        time_secs = _secs(props.get("time"))
        total_secs = _secs(props.get("totaltime"))
        percentage = props.get("percentage", 0)
        if relay_token:
            # The relay is a live ffmpeg pipe, so Kodi only knows the time
            # elapsed since the pipe (re)started and no duration. Reconstruct
            # the absolute position from the relay's start offset and the
            # duration yt-dlp reported.
            info = relay_stream_info(relay_token) or {}
            time_secs += int(float(info.get("start_offset") or 0))
            duration = float(info.get("duration") or 0)
            if duration > 0:
                total_secs = int(duration)
                percentage = min(100.0, time_secs / duration * 100)
        return {
            "active": True,
            "playerid": pid,
            "title": item.get("title") or item.get("label") or "",
            "file": file,
            "percentage": percentage,
            "time": time_secs,
            "totaltime": total_secs,
            "speed": 0 if relay_token and relay_paused(relay_token) else props.get("speed", 0),
            "audiostreams": props.get("audiostreams", []),
            "currentaudiostream": props.get("currentaudiostream", {}),
            "videostreams": props.get("videostreams", []),
            "currentvideostream": props.get("currentvideostream", {}),
            "subtitles": props.get("subtitles", []),
            "currentsubtitle": props.get("currentsubtitle", {}),
            "subtitleenabled": props.get("subtitleenabled", False),
            "volume": app.get("volume"),
            "muted": app.get("muted"),
        }

    async def play_pause(self):
        pid = await self._active_player()
        if pid is None:
            return None
        relay_token = await self._relay_token_for_player(pid)
        if relay_token:
            return {"paused": toggle_relay(relay_token)}
        return await self._call("Player.PlayPause", {"playerid": pid})

    async def stop(self):
        pid = await self._active_player()
        if pid is None:
            return None
        relay_token = await self._relay_token_for_player(pid)
        result = await self._call("Player.Stop", {"playerid": pid})
        if relay_token:
            release_relay(relay_token)
        return result

    async def _relay_token_for_player(self, pid):
        item = (await self._call("Player.GetItem", {"playerid": pid, "properties": ["file"]})).get("item", {})
        return relay_token_from_url(item.get("file", ""))

    async def _relay_restart_at(self, token, seconds):
        # The relay pipe itself can't seek; start a fresh ffmpeg at the target
        # offset and point Kodi at the new relay URL.
        async with self._relay_restart_lock:
            info = relay_stream_info(token)
            if info is None:
                # A concurrent seek already replaced this relay; ignore.
                return {"superseded": True}
            duration = float(info.get("duration") or 0)
            if duration > 0:
                seconds = min(seconds, max(0.0, duration - 5))
            seconds = max(0.0, seconds)
            new_token = fork_relay(token, seconds)
            await self.play_stream(relay_playback_url(new_token))
            release_relay(token)
            return {"seconds": int(seconds)}

    async def seek(self, percentage):
        pid = await self._active_player()
        if pid is None:
            return None
        token = await self._relay_token_for_player(pid)
        if token:
            duration = float((relay_stream_info(token) or {}).get("duration") or 0)
            if duration <= 0:
                raise RuntimeError("stream duration is unknown; cannot seek this stream")
            return await self._relay_restart_at(token, duration * float(percentage) / 100.0)
        return await self._call(
            "Player.Seek", {"playerid": pid, "value": {"percentage": float(percentage)}}
        )

    async def skip(self, seconds):
        # Relative seek: Kodi jumps `seconds` from its own current position, so
        # the result is accurate regardless of how stale the caller's clock is.
        pid = await self._active_player()
        if pid is None:
            return None
        token = await self._relay_token_for_player(pid)
        if token:
            props = await self._call("Player.GetProperties", {"playerid": pid, "properties": ["time"]})
            offset = float((relay_stream_info(token) or {}).get("start_offset") or 0)
            return await self._relay_restart_at(token, offset + _secs(props.get("time")) + int(seconds))
        return await self._call(
            "Player.Seek", {"playerid": pid, "value": {"seconds": int(seconds)}}
        )

    async def set_audio(self, index):
        pid = await self._active_player()
        if pid is None:
            return None
        return await self._call("Player.SetAudioStream", {"playerid": pid, "stream": int(index)})

    async def set_video(self, index):
        pid = await self._active_player()
        if pid is None:
            return None
        return await self._call("Player.SetVideoStream", {"playerid": pid, "stream": int(index)})

    async def set_subtitle(self, value):
        pid = await self._active_player()
        if pid is None:
            return None
        if isinstance(value, str) and value.isdigit():
            value = int(value)
        params = {"playerid": pid, "subtitle": value}
        if isinstance(value, int):
            params["enable"] = True
        return await self._call("Player.SetSubtitle", params)

    async def playing_file(self):
        pid = await self._active_player()
        if pid is None:
            return None
        item = (await self._call("Player.GetItem", {"playerid": pid, "properties": ["file"]})).get("item", {})
        return item.get("file") or None

    async def add_subtitle(self, video_path, subtitle_path):
        pid = await self._active_player()
        if pid is None:
            return False
        item = (await self._call("Player.GetItem", {"playerid": pid, "properties": ["file"]})).get("item", {})
        if item.get("file") != video_path:
            return False
        await self._call("Player.AddSubtitle", {"playerid": pid, "subtitle": subtitle_path})
        return True

    async def set_volume(self, level):
        return await self._call("Application.SetVolume", {"volume": int(level)})

    async def set_mute(self, muted):
        return await self._call("Application.SetMute", {"mute": bool(muted)})

    async def exec_action(self, action):
        return await self._call("Input.ExecuteAction", {"action": action})
