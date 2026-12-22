import hashlib
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from fastapi import HTTPException, Request

import config

# Interlace's name among the services a device key can be granted (Incandenza docs/devices.md).
SERVICE = "media"


@dataclass(frozen=True)
class Device:
    """`name` is also the id its records are kept under; `person` is whose key it is, None for a machine's."""

    name: str
    admin: bool
    services: frozenset[str] = frozenset()
    person: str | None = None

    @property
    def granted(self) -> bool:
        return self.admin or SERVICE in self.services


class DeviceRegistry:
    def __init__(self, path: Path):
        self.path = path
        self._mtime_ns: int | None = None
        self._devices: dict[str, Device] = {}
        self._lock = Lock()
        self.reload()

    def reload(self) -> None:
        with self._lock:
            try:
                with self.path.open("rb") as source:
                    mtime_ns = os.fstat(source.fileno()).st_mtime_ns
                    if mtime_ns == self._mtime_ns:
                        return
                    entries = tomllib.load(source).get("device", [])
                if not isinstance(entries, list):
                    raise ValueError("Invalid device registry")
                devices = {}
                for entry in entries:
                    if not isinstance(entry, dict):
                        raise ValueError("Invalid device entry")
                    name, admin, digest = entry.get("name"), entry.get("admin"), entry.get("sha256")
                    services, person = entry.get("services", []), entry.get("person")
                    if (
                        not isinstance(services, list)
                        or len(set(map(str, services))) != len(services)
                        or not all(
                            isinstance(service, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,31}", service)
                            for service in services
                        )
                    ):
                        raise ValueError("Invalid device entry")
                    if (
                        not isinstance(name, str)
                        or not name
                        or not isinstance(admin, bool)
                        or not isinstance(digest, str)
                        or len(digest) != 64
                        or any(character not in "0123456789abcdef" for character in digest)
                        or not (person is None or isinstance(person, str) and person.strip())
                    ):
                        raise ValueError("Invalid device entry")
                    devices[digest] = Device(name=name, admin=admin, services=frozenset(services), person=person)
            except (OSError, ValueError):
                self._devices = {}
                self._mtime_ns = None
                return
            self._devices = devices
            self._mtime_ns = mtime_ns

    def verify(self, key: str) -> Device | None:
        self.reload()
        return self._devices.get(hashlib.sha256(key.encode()).hexdigest())

    def people(self) -> dict[str, str]:
        """Who has a DVD shelf: the id and the name of every person granted this service, in registry order."""
        self.reload()
        return {device.name: device.person for device in self._devices.values() if device.person and device.granted}


registry = DeviceRegistry(config.INCANDENZA_DEVICES)


def require_device(request: Request) -> Device:
    scheme, _, key = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and key:
        device = registry.verify(key)
        if device is not None:
            if not device.granted:
                raise HTTPException(status_code=403, detail="service not granted")
            return device
    raise HTTPException(status_code=401, detail="device key required")
