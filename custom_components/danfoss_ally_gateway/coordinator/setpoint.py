"""Setpoint coordination delegate.

Manages setpoint synchronization across room TRVs:
- Manual dial change detection and forwarding
- Room-level setpoint writes
- Remote climate bidirectional sync with anti-echo
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN

from ..backend import DanfossBackend, TRVState
from ..const import (
    REMOTE_CLIMATE_SUPPRESS_SECONDS,
    SETPOINT_MATCH_TOLERANCE,
    SETPOINT_PENDING_TIMEOUT,
    SETPOINT_SOURCE_MANUAL,
    SETPOINT_TYPE_USER,
)

_LOGGER = logging.getLogger(__name__)


class SetpointDelegate:
    """Manages setpoint coordination for a room."""

    def __init__(
        self,
        hass,
        backend: DanfossBackend,
        room_name: str,
        trv_ids: list[str],
        remote_climate_id: str,
    ) -> None:
        self.hass = hass
        self._backend = backend
        self._room_name = room_name
        self._trv_ids = trv_ids
        self._remote_climate_id = remote_climate_id

        self._lock = asyncio.Lock()
        self._programmatic: bool = False
        self._remote_suppress_until: float = 0.0

        # Recent setpoint writes per TRV: [(value, expiry_monotonic), ...]
        # Used to recognise TRV confirmations of our own writes (which may
        # carry a stale/misleading setpoint_change_source = manual)
        self._recent_writes: dict[str, list[tuple[float, float]]] = {}

    @property
    def is_programmatic(self) -> bool:
        """Return True if a programmatic setpoint write is in progress."""
        return self._programmatic

    def is_remote_suppressed(self) -> bool:
        """Return True if remote climate events should be ignored (anti-echo)."""
        return time.monotonic() < self._remote_suppress_until

    def _record_write(self, trv_id: str, value: float) -> None:
        """Remember that `value` was sent to `trv_id`."""
        self._recent_writes.setdefault(trv_id, []).append(
            (value, time.monotonic() + SETPOINT_PENDING_TIMEOUT)
        )
        _LOGGER.debug("Recorded write %s -> %.1f", trv_id, value)

    def _store_writes(self, trv_id: str, entries: list[tuple[float, float]]) -> None:
        if entries:
            self._recent_writes[trv_id] = entries
        else:
            self._recent_writes.pop(trv_id, None)

    def consume_own_echo(self, trv_id: str, value: float) -> bool:
        """Return True if `value` confirms a recent write to `trv_id`.

        A matching entry is consumed so each write matches one confirmation.
        Expired entries are pruned.
        """
        now = time.monotonic()
        entries = [e for e in self._recent_writes.get(trv_id, []) if e[1] > now]
        for i, (written, _expiry) in enumerate(entries):
            if abs(written - value) < SETPOINT_MATCH_TOLERANCE:
                del entries[i]
                self._store_writes(trv_id, entries)
                return True
        self._store_writes(trv_id, entries)
        return False

    async def async_check_manual_change(
        self,
        trv_id: str,
        old_state: TRVState,
        new_state: TRVState,
    ) -> float | None:
        """Check if a TRV's setpoint changed due to manual dial turn.

        Returns the new setpoint if forwarded, None otherwise.
        """
        new_setpoint = new_state.occupied_heating_setpoint
        old_setpoint = old_state.occupied_heating_setpoint

        if new_setpoint is None or new_setpoint == old_setpoint:
            return None

        if new_state.setpoint_change_source != SETPOINT_SOURCE_MANUAL:
            return None

        _LOGGER.info(
            "Manual setpoint change on %s in room '%s': %.1f → %.1f°C",
            trv_id,
            self._room_name,
            old_setpoint or 0,
            new_setpoint,
        )

        # Forward to other TRVs.  The _programmatic guard is checked inside
        # the lock so that a second manual change arriving while the first is
        # still being forwarded will wait and re-evaluate rather than being
        # silently dropped.
        if len(self._trv_ids) > 1:
            async with self._lock:
                if self._programmatic:
                    return None
                self._programmatic = True
                try:
                    for other_trv in self._trv_ids:
                        if other_trv == trv_id:
                            continue
                        self._record_write(other_trv, new_setpoint)
                        try:
                            await self._backend.async_send_setpoint_command(
                                other_trv, new_setpoint, SETPOINT_TYPE_USER
                            )
                        except Exception:  # noqa: BLE001
                            _LOGGER.exception(
                                "Failed to forward setpoint to TRV %s", other_trv
                            )
                finally:
                    self._programmatic = False

        # Sync to remote climate
        await self._async_sync_remote_climate(new_setpoint)

        return new_setpoint

    async def async_set_room_temperature(self, temperature: float) -> None:
        """Set target temperature for the entire room."""
        _LOGGER.debug(
            "Setting room '%s' temperature to %.1f°C", self._room_name, temperature
        )
        await self._async_write_setpoint(self._trv_ids, temperature)
        await self._async_sync_remote_climate(temperature)

    async def async_resend_setpoint(
        self, trv_ids: list[str], temperature: float
    ) -> None:
        """Re-send the room setpoint to TRVs that did not reach it."""
        _LOGGER.debug(
            "Re-sending %.1f°C to %s in room '%s'",
            temperature,
            trv_ids,
            self._room_name,
        )
        await self._async_write_setpoint(trv_ids, temperature)

    async def _async_write_setpoint(
        self, trv_ids: list[str], temperature: float
    ) -> None:
        """Write OccupiedHeatingSetpoint to given TRVs."""
        async with self._lock:
            self._programmatic = True
            try:
                for trv_id in trv_ids:
                    self._record_write(trv_id, temperature)
                    try:
                        await self._backend.async_set_occupied_heating_setpoint(
                            trv_id, temperature
                        )
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception("Failed to set setpoint on TRV %s", trv_id)
            finally:
                self._programmatic = False

    # ── Remote climate helpers ────────────────────────────────────────

    @staticmethod
    def extract_remote_setpoint(state) -> float | None:
        """Extract heating setpoint from a climate entity state."""
        attrs = state.attributes

        target_temp_low = attrs.get("target_temp_low")
        if target_temp_low is not None:
            try:
                return float(target_temp_low)
            except (ValueError, TypeError):
                pass

        temperature = attrs.get("temperature")
        if temperature is not None:
            try:
                return float(temperature)
            except (ValueError, TypeError):
                pass

        return None

    async def _async_sync_remote_climate(self, temperature: float) -> None:
        """Sync setpoint to the remote climate entity."""
        if not self._remote_climate_id:
            return

        remote_state = self.hass.states.get(self._remote_climate_id)
        if remote_state is None or remote_state.state in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        ):
            return

        self._remote_suppress_until = time.monotonic() + REMOTE_CLIMATE_SUPPRESS_SECONDS

        service_data: dict[str, Any] = {"entity_id": self._remote_climate_id}

        target_temp_low = remote_state.attributes.get("target_temp_low")
        if target_temp_low is not None:
            target_temp_high = remote_state.attributes.get("target_temp_high")
            service_data["target_temp_low"] = temperature
            if target_temp_high is not None:
                service_data["target_temp_high"] = target_temp_high
        else:
            service_data["temperature"] = temperature

        _LOGGER.debug(
            "Syncing setpoint %.1f°C to remote climate %s in room '%s'",
            temperature,
            self._remote_climate_id,
            self._room_name,
        )

        try:
            await self.hass.services.async_call(
                "climate", "set_temperature", service_data
            )
        except Exception:  # noqa: BLE001
            _LOGGER.exception(
                "Failed to sync setpoint to remote climate %s in room '%s'",
                self._remote_climate_id,
                self._room_name,
            )
