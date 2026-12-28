"""Polling coordinator for the QRS PNO3."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import PnoApiClient, PnoCommandError, PnoConnectionError
from .const import (
    DEFAULT_IDLE_INTERVAL,
    DEFAULT_PARAMS_INTERVAL,
    DEFAULT_PLAYING_INTERVAL,
    DOMAIN,
    MODE_NORMAL,
    MODE_SETTLE_S,
    OFFLINE_GRACE_S,
    OPT_IDLE_INTERVAL,
    OPT_PARAMS_INTERVAL,
    OPT_PLAYING_INTERVAL,
    PARAM_PLAYBACK_MODE,
    PLAYER_STATUS,
    STALL_S,
    STATE_PAUSED,
    STATE_PLAYING,
    STATE_STOPPED,
)
from .library import PnoLibrary, Track

_LOGGER = logging.getLogger(__name__)

# re-stamp the media position only when it is this far off the extrapolation
POSITION_DRIFT_MS = 2000


@dataclass(slots=True)
class PnoData:
    """Everything the entities render from one poll cycle."""

    playback: dict[str, Any]
    params: dict[int, Any]
    track: Track | None
    updated_at: datetime
    library_stats: dict[str, Any] = field(default_factory=dict)
    # media position snapshot: only re-stamped when the player state changes or
    # playback drifts from what HA would extrapolate, so an idle or paused piano
    # (or one playing steadily) doesn't push a state change on every poll
    position_ms: int | None = None
    position_at: datetime | None = None
    # the controller says "playing" but the song position is frozen
    stalled: bool = False

    # convenience -----------------------------------------------------
    @property
    def player_state(self) -> int:
        return int(self.playback.get("currentPlayerState", 0) or 0)

    @property
    def is_playing(self) -> bool:
        return self.player_state == STATE_PLAYING

    @property
    def is_paused(self) -> bool:
        return self.player_state == STATE_PAUSED

    @property
    def player_status(self) -> str:
        """The controller's own status text, "Okay" when nothing is wrong."""
        code = int(self.playback.get("currentStatus", 0) or 0)
        return PLAYER_STATUS.get(code, f"Error {code}")

    @property
    def power_on(self) -> bool:
        return bool(self.playback.get("currentPowerOn"))


class PnoCoordinator(DataUpdateCoordinator[PnoData]):
    """Owns the API client + library and drives adaptive polling."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api: PnoApiClient,
        library: PnoLibrary,
    ) -> None:
        self.api = api
        self.library = library
        self.entry = entry
        self._sys_state = "0"
        self._sys_settings = "0"
        self._params: dict[int, Any] = {}
        self._params_ts = 0.0
        self._last_lib_version: Any = None
        self._last_tag_version: Any = None
        self._syncing = False
        self._pos: tuple[int, int | None, datetime | None] = (-1, None, None)
        self._last_contact = 0.0
        self._released: set[tuple[str, int]] | None = None
        # (track, position) last seen while playing, and since when
        self._progress: tuple[Any, Any] | None = None
        self._progress_since = 0.0
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=self._opt(OPT_IDLE_INTERVAL, DEFAULT_IDLE_INTERVAL)),
        )

    # -- options ----------------------------------------------------
    def _opt(self, key: str, default: int) -> int:
        try:
            return int(self.entry.options.get(key, default))
        except (TypeError, ValueError):
            return default

    @property
    def _params_interval(self) -> int:
        return self._opt(OPT_PARAMS_INTERVAL, DEFAULT_PARAMS_INTERVAL)

    # -- polling --------------------------------------------------
    async def _async_update_data(self) -> PnoData:
        try:
            (
                playback,
                deltas,
                self._sys_state,
                self._sys_settings,
            ) = await self.api.async_quick_state(self._sys_state, self._sys_settings)
        except PnoConnectionError as err:
            # the piano's Wi-Fi drops for seconds to a minute or two at a time
            if self.data and time.monotonic() - self._last_contact < OFFLINE_GRACE_S:
                _LOGGER.debug("poll missed, keeping the last state: %s", err)
                return self.data
            raise UpdateFailed(str(err)) from err

        self._last_contact = time.monotonic()
        self._params.update(deltas)

        # master volume et al. are not in the quick delta stream - refresh the
        # full param table on a slow cadence (and once on first run).
        now = time.monotonic()
        refresh_stats = False
        if self._params_interval and (now - self._params_ts) >= self._params_interval:
            try:
                params, released = await self.api.async_all_params()
            except PnoConnectionError as err:  # non-fatal
                _LOGGER.debug("param refresh failed: %s", err)
            else:
                self._params.update(params)
                self._params_ts = now
                if released is not None and released != self._released:
                    await self.library.async_set_released(released)
                    self._released = released
                    refresh_stats = True

        # kick a library sync if the controller bumped its versions
        lib_v = playback.get("libraryVersion")
        tag_v = playback.get("tagVersion")
        if (lib_v, tag_v) != (self._last_lib_version, self._last_tag_version):
            self._last_lib_version, self._last_tag_version = lib_v, tag_v
            self._schedule_library_sync(lib_v, tag_v)

        track: Track | None = None
        music_id = playback.get("currentMusicId")
        if music_id is not None:
            track = await self.library.async_get_track(int(music_id))

        stats = self.data.library_stats if self.data else {}
        if not stats or refresh_stats:
            try:
                stats = await self.library.async_stats()
            except Exception as err:
                _LOGGER.debug("library stats unavailable: %s", err)
                stats = {}

        # adaptive interval
        if int(playback.get("currentPlayerState", 0) or 0) in (STATE_PLAYING, STATE_PAUSED):
            interval = self._opt(OPT_PLAYING_INTERVAL, DEFAULT_PLAYING_INTERVAL)
        elif playback.get("currentPowerOn"):
            interval = max(5, self._opt(OPT_IDLE_INTERVAL, DEFAULT_IDLE_INTERVAL) // 3)
        else:
            interval = self._opt(OPT_IDLE_INTERVAL, DEFAULT_IDLE_INTERVAL)
        self.update_interval = timedelta(seconds=interval)

        now_dt = dt_util.utcnow()
        position_ms, position_at = self._position_snapshot(playback, now_dt)

        return PnoData(
            playback=playback,
            params=dict(self._params),
            track=track,
            updated_at=now_dt,
            library_stats=stats,
            position_ms=position_ms,
            position_at=position_at,
            stalled=self._is_stalled(playback),
        )

    def _is_stalled(self, playback: dict[str, Any]) -> bool:
        if int(playback.get("currentPlayerState", 0) or 0) != STATE_PLAYING:
            self._progress = None
            return False
        progress = (playback.get("currentMusicId"), playback.get("currentTrackProgrssMs"))
        if progress != self._progress:
            self._progress = progress
            self._progress_since = time.monotonic()
        return time.monotonic() - self._progress_since >= STALL_S

    def _position_snapshot(
        self, playback: dict[str, Any], now: datetime
    ) -> tuple[int | None, datetime | None]:
        state = int(playback.get("currentPlayerState", 0) or 0)
        ms = playback.get("currentTrackProgrssMs")
        ms = int(ms) if ms is not None and ms >= 0 else None
        last_state, last_ms, last_at = self._pos
        if state == last_state and last_at is not None and (ms is None) == (last_ms is None):
            if ms is None:
                return last_ms, last_at
            expected = last_ms
            if state == STATE_PLAYING:
                expected += int((now - last_at).total_seconds() * 1000)
            if abs(ms - expected) <= POSITION_DRIFT_MS:
                return last_ms, last_at
        self._pos = (state, ms, now)
        return ms, now

    # -- playback -----------------------------------------------
    async def _async_ensure_normal_mode(self) -> None:
        """Route songs to the keys before playing, as the QRS web app always does.

        Without this the controller "plays" silently whenever a web-app
        calibration, practice or record screen was the last thing used.
        """
        mode = await self.api.async_playback_mode()
        if mode is None or mode == MODE_NORMAL:
            return
        _LOGGER.info("Playback mode is %s, switching to %s", mode, MODE_NORMAL)
        if self.data and self.data.player_state != STATE_STOPPED:
            await self.api.async_stop()
        await self.api.async_set_playback_mode(MODE_NORMAL)
        await asyncio.sleep(MODE_SETTLE_S)
        mode = await self.api.async_playback_mode()
        if mode != MODE_NORMAL:
            raise PnoCommandError(f"the piano stayed in playback mode {mode}, keys would be silent")
        self.set_param_cache(PARAM_PLAYBACK_MODE, MODE_NORMAL)

    @staticmethod
    def _check_unlocked(track: Track | None) -> None:
        if track and track.locked:
            raise ServiceValidationError(
                f"{track.display} is not unlocked on this piano "
                "(it would stop after a 90 second preview)"
            )

    async def async_play_track(self, track: Track) -> None:
        self._check_unlocked(track)
        await self._async_ensure_normal_mode()
        await self.api.async_play_song(track.library_id, track.music_id)

    async def async_resume(self) -> None:
        self._check_unlocked(self.data.track if self.data else None)
        await self._async_ensure_normal_mode()
        await self.api.async_play()

    # -- library sync ------------------------------------------
    def _schedule_library_sync(self, lib_v: Any, tag_v: Any) -> None:
        if self._syncing:
            return
        self._syncing = True

        async def _run() -> None:
            try:
                await self.library.async_sync_if_changed(lib_v, tag_v)
                stats = await self.library.async_stats()
                if self.data:
                    self.data.library_stats = stats
            except Exception:
                _LOGGER.exception("PNO3 library sync failed")
            finally:
                self._syncing = False

        self.entry.async_create_background_task(self.hass, _run(), "qrs_pno3 library sync")

    async def async_refresh_library(self) -> dict[str, Any]:
        """Force a full rebuild - used by the ``refresh_library`` service/button."""
        self._syncing = True
        try:
            await self.library.async_rebuild()
            stats = await self.library.async_stats()
        finally:
            self._syncing = False
        if self.data:
            self.data.library_stats = stats
        await self.async_request_refresh()
        return stats

    # -- helpers for entities --------------------------------
    def param(self, param_id: int, default: Any = None) -> Any:
        return self._params.get(param_id, default)

    def set_param_cache(self, param_id: int, value: Any) -> None:
        """Optimistically record a value we just wrote, until the next refresh."""
        self._params[param_id] = value
        if self.data:
            self.data.params[param_id] = value
