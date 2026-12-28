#!/usr/bin/env python3
"""Checks for the coordinator / media player logic against real Home Assistant classes.

Needs the ``homeassistant`` package installed.  Run: ``python3 test_coordinator.py``.
A fake API client stands in for the piano, nothing touches the network.
"""

from __future__ import annotations

import asyncio
import pathlib
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

from custom_components.qrs_pno3 import coordinator as cmod  # noqa: E402
from custom_components.qrs_pno3.api import PnoCommandError, PnoConnectionError  # noqa: E402
from custom_components.qrs_pno3.coordinator import PnoCoordinator  # noqa: E402
from custom_components.qrs_pno3.library import Track  # noqa: E402
from custom_components.qrs_pno3.media_player import PnoMediaPlayer  # noqa: E402
from homeassistant.components.media_player import MediaPlayerState  # noqa: E402
from homeassistant.exceptions import ServiceValidationError  # noqa: E402
from homeassistant.helpers.update_coordinator import UpdateFailed  # noqa: E402

OPEN = Track(1, 1, "/media/microsdp1/801341/01.qrs", "Open", "A", "", "")
LOCKED = Track(2, 1, "/media/microsdp1/802017/01.qrs", "Shut", "B", "", "", locked=True)


class FakeApi:
    host = "192.0.2.1"

    def __init__(self):
        self.mode, self.state, self.pos, self.status = 10, 0, 0, 0
        self.down = self.sticky = False
        self.calls = []

    async def async_quick_state(self, *_a):
        if self.down:
            raise PnoConnectionError("down")
        pb = {
            "currentPlayerState": self.state,
            "currentTrackProgrssMs": self.pos,
            "currentMusicId": 1,
            "currentStatus": self.status,
            "currentPowerOn": True,
        }
        return pb, {85: self.mode}, "1", "1"

    async def async_all_params(self):
        return {47: 50, 85: self.mode}, {("801341", 1)}

    async def async_playback_mode(self):
        return self.mode

    async def async_set_playback_mode(self, mode):
        self.calls.append(("mode", mode))
        if not self.sticky:
            self.mode = mode

    async def async_stop(self):
        self.calls.append(("stop",))

    async def async_play(self):
        self.calls.append(("play",))

    async def async_play_song(self, lid, mid):
        self.calls.append(("song", lid, mid))


class FakeLibrary:
    def __init__(self):
        self.released, self.current = None, OPEN

    async def async_set_released(self, released):
        self.released = released

    async def async_get_track(self, _mid):
        return self.current

    async def async_stats(self):
        return {"songs": 2, "unlocked": 1}


async def main() -> None:
    fails = 0

    def check(name, cond):
        nonlocal fails
        fails += not cond
        print(f"  {'ok  ' if cond else 'FAIL'} {name}")

    clock = [1000.0]
    fake_time = SimpleNamespace(monotonic=lambda: clock[0])
    entry = SimpleNamespace(options={}, entry_id="x", title="PNO3")
    api, lib = FakeApi(), FakeLibrary()

    async def no_sleep(_s):
        return None

    with (
        patch.object(cmod, "time", fake_time),
        patch.object(cmod.asyncio, "sleep", no_sleep),
        patch.object(cmod.DataUpdateCoordinator, "__init__", lambda self, *a, **k: None),
        patch.object(PnoCoordinator, "_schedule_library_sync", lambda *a: None),
    ):
        c = PnoCoordinator(None, entry, api, lib)
        c.data = None

        async def poll():
            c.data = await c._async_update_data()
            return c.data

        await poll()
        check("unlocked list handed to the library", lib.released == {("801341", 1)})
        check("status okay", c.data.player_status == "Okay")

        api.down = True
        clock[0] += 60
        check("a missed poll keeps the last state", (await poll()) is c.data)
        clock[0] += 61
        try:
            await poll()
            check("offline after the grace period", False)
        except UpdateFailed:
            check("offline after the grace period", True)
        api.down = False
        await poll()

        mp = PnoMediaPlayer(c)
        api.state = 1
        await poll()
        check("fresh play reads playing", mp.state == MediaPlayerState.PLAYING)
        for _ in range(8):
            clock[0] += 2
            api.pos += 2000
            await poll()
        check("advancing song stays playing", mp.state == MediaPlayerState.PLAYING)
        for _ in range(6):
            clock[0] += 2
            await poll()
        check("frozen song is not reported as playing", mp.state == MediaPlayerState.BUFFERING)
        api.pos += 2000
        await poll()
        check("recovers when it advances", mp.state == MediaPlayerState.PLAYING)
        api.state, api.status = 0, 9
        await poll()
        check("error text exposed", c.data.player_status == "Song not unlocked")

        api.calls.clear()
        await c.async_play_track(OPEN)
        check("normal mode: just plays", api.calls == [("song", 1, 1)])
        api.calls.clear()
        api.mode = 29
        await c.async_play_track(OPEN)
        check("mode 29: reset first, then play", api.calls == [("mode", 10), ("song", 1, 1)])
        api.calls.clear()
        api.mode, api.state = 29, 2
        await poll()
        await c.async_resume()
        check("resume: stop, reset, play", api.calls == [("stop",), ("mode", 10), ("play",)])
        api.calls.clear()
        api.mode, api.sticky = 29, True
        try:
            await c.async_play_track(OPEN)
            check("refuses to play silently", False)
        except PnoCommandError:
            check("refuses to play silently", ("song", 1, 1) not in api.calls)
        api.mode, api.sticky = 10, False

        for name, call in (
            ("play", lambda: c.async_play_track(LOCKED)),
            ("resume", c.async_resume),
        ):
            api.calls.clear()
            lib.current = LOCKED
            await poll()
            try:
                await call()
                check(f"locked song refused on {name}", False)
            except ServiceValidationError as err:
                check(f"locked song refused on {name}: {err}", not api.calls)

    print("FAILED" if fails else "all passed")
    sys.exit(bool(fails))


asyncio.run(main())
