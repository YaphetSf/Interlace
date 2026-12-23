"""An aria2 that answers as 1.37 does, its refusals included."""

import json
import re
from pathlib import Path
from urllib.parse import unquote

import httpx

SPEED = 100


class Refusal(Exception):
    pass


class FakeAria2:
    def __init__(self, root: Path):
        self.root = root
        # In the order they came, those that have ended in the order they did.
        self.queue: list[dict] = []
        self.ended: list[dict] = []
        self.calls: list[str] = []
        # How often an active download is still seen after it was told to go.
        self.closing = 0

    def add(self, gid: str, status: str, files: dict[str, tuple[int, int]], **known) -> dict:
        """`files` are how much of each has arrived and its length, by its name below the downloads folder."""
        download = {
            "gid": gid,
            "status": status,
            "totalLength": str(sum(length for _, length in files.values())),
            "completedLength": str(sum(arrived for arrived, _ in files.values())),
            "downloadSpeed": str(SPEED),
            "files": [
                {"path": str(self.root / name) if name else "", "completedLength": str(arrived), "length": str(length),
                 "uris": [{"uri": f"https://example.com/{name}", "status": "used"}]}
                for name, (arrived, length) in files.items()
            ],
        } | known  # fmt: skip
        (self.queue if status in ("active", "waiting", "paused") else self.ended).append(download)
        return download

    def torrent(self, gid: str, status: str, name: str, info_hash: str, files: dict, **known) -> dict:
        names = {f"{name}/{file}": size for file, size in files.items()}
        return self.add(gid, status, names, infoHash=info_hash, bittorrent={"info": {"name": name}}, **known)

    def lookup(self, gid: str, status: str = "active", name: str = "Some.Film.2020", **known) -> dict:
        """What a magnet link is until others have said what it stands for."""
        download = self.add(gid, status, {"": (0, 0)}, infoHash="ab" * 20, bittorrent={"announceList": []}, **known)
        download["files"][0] |= {"path": f"[METADATA]{name}", "uris": []}
        return download

    def answer(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        try:
            return httpx.Response(200, json={"id": "ic", "jsonrpc": "2.0", "result": self._call(body)})
        except Refusal as refusal:
            error = {"code": 1, "message": str(refusal)}
            return httpx.Response(400, json={"id": "ic", "jsonrpc": "2.0", "error": error})

    def _call(self, body: dict):
        if body["method"] == "system.multicall":
            calls = [{"method": call["methodName"], "params": call["params"]} for call in body["params"][0]]
            return [[self._call(call)] for call in calls]
        method = body["method"].removeprefix("aria2.")
        self.calls.append(method)
        token, *params = body["params"]
        assert token.startswith("token:")
        return getattr(self, method)(*params)

    def _find(self, gid: str) -> dict:
        for download in self.queue + self.ended:
            if download["gid"] == gid:
                return download
        raise Refusal(f"GID {gid} is not found")

    def _told(self, downloads: list[dict], keys: list[str]) -> list[dict]:
        return [{key: download[key] for key in keys if key in download} for download in downloads]

    def tellActive(self, keys):
        return self._told([download for download in self.queue if download["status"] == "active"], keys)

    def tellWaiting(self, offset, number, keys):
        waiting = [download for download in self.queue if download["status"] != "active"]
        return self._told(waiting[offset : offset + number], keys)

    def tellStopped(self, offset, number, keys):
        assert offset == -1, "Counted from the end, the newest comes first"
        return self._told(self.ended[::-1][:number], keys)

    def tellStatus(self, gid, keys):
        download = self._find(gid)
        if download in self.queue and "leaves" in download:
            download["leaves"] -= 1
            if download["leaves"] < 0:
                self.queue.remove(download)
                self.ended.append(download)
                download |= {"status": "removed", "errorCode": "31", "errorMessage": ""}
        return self._told([download], keys)[0]

    def addUri(self, uris):
        gid = f"link{len(self.queue)}"
        if uris[0].startswith("magnet:"):
            name = re.search(r"[?&]dn=([^&]*)", uris[0])
            self.lookup(gid, name=unquote(name[1]) if name else "ab" * 20)
        elif uris[0].startswith("http"):
            download = self.add(gid, "active", {"": (0, 0)})
            download["files"][0]["uris"] = [{"uri": uris[0], "status": "used"}]
        else:
            raise Refusal("No URI to download.")
        return gid

    def addTorrent(self, torrent):
        self.torrent("new", "active", "Paris.Texas.1984.1080p", "cd" * 20, {"Paris.Texas.mkv": (0, 1000)})
        return "new"

    def pause(self, gid):
        download = self._find(gid)
        if download["status"] not in ("active", "waiting"):
            raise Refusal(f"GID#{gid} cannot be paused now")
        download["status"] = "paused"
        return gid

    def unpause(self, gid):
        download = self._find(gid)
        if download["status"] != "paused":
            raise Refusal(f"GID#{gid} cannot be unpaused now")
        download["status"] = "waiting"
        return gid

    def forceRemove(self, gid):
        download = self._find(gid)
        if download not in self.queue:
            raise Refusal(f"Active Download not found for GID#{gid}")
        if download["status"] == "active":
            download["leaves"] = self.closing
        else:
            self.queue.remove(download)
        return gid

    def removeDownloadResult(self, gid):
        download = self._find(gid)
        if download not in self.ended:
            raise Refusal(f"Could not remove download result of GID#{gid}")
        self.ended.remove(download)
        return "OK"
