import asyncio
import time
from pathlib import Path


class LoopLocal:
    """An asyncio primitive created lazily for the running event loop (they are bound to the loop
    they are first used in; the server has one loop, but tests and scripts start several)."""

    def __init__(self, factory) -> None:
        self._factory = factory
        self._loop: asyncio.AbstractEventLoop | None = None
        self._value = None

    def get(self):
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop, self._value = loop, self._factory()
        return self._value


class GlobalRateLimit:
    """At most one request per `interval` seconds to one site, across everything that talks to it.

    The timestamp of the last request lives in a file, so a script on the host and the container (and
    two processes in general) wait for each other. Within a process the lock makes the wait
    exclusive: without it, searches running at the same time all read the same timestamp, slept the
    same remaining time and then fired together - measured 2026-10-15, two of three concurrent
    waiters left at the same instant.
    """

    def __init__(self, file: Path, interval: float) -> None:
        self.file = file
        self.interval = interval
        self._lock = LoopLocal(asyncio.Lock)

    async def wait(self) -> None:
        async with self._lock.get():
            try:
                last_request_at = float(self.file.read_text())
            except (FileNotFoundError, ValueError):
                last_request_at = 0.0

            elapsed = time.time() - last_request_at
            if elapsed < self.interval:
                await asyncio.sleep(self.interval - elapsed)

            self.file.write_text(str(time.time()))
