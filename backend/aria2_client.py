"""aria2's JSON-RPC."""

import base64

import httpx

import config

_KEYS = [
    "gid",
    "status",
    "totalLength",
    "completedLength",
    "downloadSpeed",
    "files",
    "infoHash",
    "bittorrent",
    "followedBy",
    "errorCode",
    "errorMessage",
]


class Aria2Away(RuntimeError):
    """aria2 does not answer."""


class Aria2Refused(RuntimeError):
    """aria2 would not, in its own words."""


class Aria2:
    def __init__(self):
        self.url = config.ARIA2_RPC_URL
        self.token = f"token:{config.ARIA2_TOKEN}"
        self._client = httpx.AsyncClient(timeout=10)

    async def close(self):
        await self._client.aclose()

    async def _post(self, method, params):
        payload = {"jsonrpc": "2.0", "id": "ic", "method": method, "params": params}
        try:
            # What it refuses comes as a 400 that says why.
            answer = (await self._client.post(self.url, json=payload)).json()
        except (httpx.HTTPError, ValueError) as error:
            raise Aria2Away(repr(error)) from error
        if "error" in answer:
            raise Aria2Refused(answer["error"]["message"])
        return answer["result"]

    async def _call(self, method, *params):
        return await self._post(method, [self.token, *params])

    async def add_uri(self, uri):
        return await self._call("aria2.addUri", [uri])

    async def add_torrent(self, torrent):
        return await self._call("aria2.addTorrent", base64.b64encode(torrent).decode())

    async def pause(self, gid):
        await self._call("aria2.pause", gid)

    async def unpause(self, gid):
        await self._call("aria2.unpause", gid)

    async def status(self, gid):
        return (await self._call("aria2.tellStatus", gid, ["status"]))["status"]

    async def force_remove(self, gid):
        await self._call("aria2.forceRemove", gid)

    async def forget(self, gid):
        """Takes a download that has ended off the list."""
        await self._call("aria2.removeDownloadResult", gid)

    async def downloads(self):
        """Everything it has on its list, the newest hundred of those that have ended."""
        calls = [("aria2.tellActive", []), ("aria2.tellWaiting", [0, 1000]), ("aria2.tellStopped", [-1, 100])]
        answers = await self._post(
            "system.multicall",
            [[{"methodName": method, "params": [self.token, *params, _KEYS]} for method, params in calls]],
        )
        for answer in answers:
            if isinstance(answer, dict):
                raise Aria2Refused(answer["message"])
        return [download for (part,) in answers for download in part]
