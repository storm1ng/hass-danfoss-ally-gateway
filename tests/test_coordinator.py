"""Tests for the RoomCoordinator."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from conftest import (
    advance_time,
    flush_setpoint_writes,
    make_subentry_data,
    make_trv_state,
    report_setpoint,
    setup_room,
)
from homeassistant.components.schedule.const import DATA_SCHEDULE
from homeassistant.const import (
    EVENT_STATE_CHANGED,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_capture_events

from custom_components.danfoss_ally_gateway.backend import ScheduleNotSupportedError
from custom_components.danfoss_ally_gateway.const import (
    CONF_TRV_ENTITIES,
    DEFAULT_AT_HOME_TEMP,
    DEFAULT_AWAY_TEMP,
    LOAD_BALANCE_DISABLED_VALUE,
    SCHEDULE_DOW_ALL,
    SCHEDULE_DOW_MONDAY,
    SCHEDULE_DOW_SUNDAY,
    SCHEDULE_DOW_TUESDAY,
    SCHEDULE_DOW_WEDNESDAY,
    SCHEDULE_MODE_MANUAL,
    SCHEDULE_MODE_SCHEDULE,
    SCHEDULE_MODE_SCHEDULE_PREHEAT,
    SETPOINT_PENDING_TIMEOUT,
    SETPOINT_SOURCE_MANUAL,
    SETPOINT_TYPE_USER,
    SETPOINT_WRITE_DEBOUNCE,
    WINDOW_OPEN_DETECTED,
    WINDOW_OPEN_EXTERNAL_OPEN,
)
from custom_components.danfoss_ally_gateway.coordinator import (
    RoomCoordinator,
    RoomState,
)
from custom_components.danfoss_ally_gateway.coordinator.covered_quirk import (
    STORAGE_KEY as COVERED_STORAGE_KEY,
)
from custom_components.danfoss_ally_gateway.coordinator.covered_quirk import (
    STORAGE_VERSION as COVERED_STORAGE_VERSION,
)
from custom_components.danfoss_ally_gateway.coordinator.setpoint import (
    SetpointDelegate,
)
from custom_components.danfoss_ally_gateway.schedule import (
    DaySchedule,
    ScheduleEvent,
    WeeklySchedule,
)

SCHEDULE_HELPER = "schedule.heating"
HOME_X100 = round(DEFAULT_AT_HOME_TEMP * 100)
AWAY_X100 = round(DEFAULT_AWAY_TEMP * 100)


def _monday_schedule() -> WeeklySchedule:
    ws = WeeklySchedule()
    ws.days[1] = DaySchedule(events=[ScheduleEvent(360, 21.0)])
    return ws


async def _programmed_room(hass, mock_backend, subentry_data, ws=None):
    """Room with a programmed schedule; backend mock reset afterwards."""
    coord = RoomCoordinator(hass, mock_backend, subentry_data)
    await coord.async_setup()
    await coord.async_program_schedule(ws or _monday_schedule())
    await hass.async_block_till_done()  # Let read-back verification finish
    for m in (
        mock_backend.async_clear_weekly_schedule,
        mock_backend.async_set_weekly_schedule,
        mock_backend.async_get_weekly_schedule,
        mock_backend.async_sync_time,
        mock_backend.async_set_programming_mode,
    ):
        m.reset_mock()
    return coord


def _set_calls_by_trv(mock_backend) -> dict[str, dict[int, list]]:
    """ "{trv_id: {day_of_week: transitions}} from async_set_weekly calls."""
    result: dict[str, dict[int, list]] = {}
    for c in mock_backend.async_set_weekly_schedule.call_args_list:
        result.setdefault(c.args[0], {})[c.kwargs["day_of_week"]] = c.kwargs[
            "transitions"
        ]
    return result


@pytest.fixture
async def schedule_helper(hass, freezer):
    """Real schedule helper: Mon + tue 06-08 at home.

    Time is frozen on Monday 2026-11-23 12:00, so the helper is off and its next_event is Tuesday 06:00
    """
    freezer.move_to(
        datetime(2026, 11, 23, 12, 0, tzinfo=dt_util.get_default_time_zone())
    )
    assert await async_setup_component(
        hass,
        "schedule",
        {
            "schedule": {
                "heating": {
                    "name": "Heating",
                    "monday": [{"from": "06:00", "to": "08:00"}],
                    "tuesday": [{"from": "06:00", "to": "08:00"}],
                }
            }
        },
    )
    await hass.async_block_till_done()
    entity = hass.data[DATA_SCHEDULE].component.get_entity(SCHEDULE_HELPER)
    yield entity
    await entity.async_remove()  # cancels the helper's update timer


# ── Setup / Teardown ──────────────────────────────────────────────────


class TestCoordinatorLifecycle:
    """Tests for coordinator setup and teardown."""

    async def test_setup_subscribes_to_trvs(self, hass, mock_backend, subentry_data):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()
        assert "trv_1" in mock_backend._subscribed_trvs
        assert "trv_2" in mock_backend._subscribed_trvs
        await coord.async_teardown()

    async def test_teardown_unsubscribes_trvs(self, hass, mock_backend, subentry_data):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()
        await coord.async_teardown()
        assert "trv_1" not in mock_backend._subscribed_trvs
        assert "trv_2" not in mock_backend._subscribed_trvs

    async def test_setup_registers_state_callback(
        self, hass, mock_backend, subentry_data
    ):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()
        # Backend should have one callback registered
        assert len(mock_backend._state_callbacks) == 1
        await coord.async_teardown()

    async def test_properties(self, hass, mock_backend, subentry_data):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        assert coord.room_name == "Living Room"
        assert coord.trv_ids == ["trv_1", "trv_2"]


# ── TRV State Handling ────────────────────────────────────────────────


class TestTRVStateHandling:
    """Tests for TRV state update processing."""

    async def test_state_update_populates_trv_states(
        self, hass, mock_backend, subentry_data
    ):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        state = make_trv_state(
            "trv_1", local_temperature=21.5, occupied_heating_setpoint=22.0
        )
        mock_backend.fire_state_update("trv_1", state)
        await hass.async_block_till_done()

        assert "trv_1" in coord.state.trv_states
        assert coord.state.trv_states["trv_1"].local_temperature == 21.5
        await coord.async_teardown()

    async def test_ignores_unknown_trv(self, hass, mock_backend, subentry_data):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        state = make_trv_state("trv_unknown")
        mock_backend.fire_state_update("trv_unknown", state)
        await hass.async_block_till_done()

        assert "trv_unknown" not in coord.state.trv_states
        await coord.async_teardown()

    async def test_target_temp_from_first_trv(self, hass, mock_backend, subentry_data):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.fire_state_update(
            "trv_1", make_trv_state("trv_1", occupied_heating_setpoint=22.0)
        )
        mock_backend.fire_state_update(
            "trv_2", make_trv_state("trv_2", occupied_heating_setpoint=23.0)
        )
        await hass.async_block_till_done()

        # Should use first TRV in order (trv_1)
        assert coord.state.target_temperature == 22.0
        await coord.async_teardown()

    async def test_max_pi_heating_demand(self, hass, mock_backend, subentry_data):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.fire_state_update(
            "trv_1", make_trv_state("trv_1", pi_heating_demand=30)
        )
        mock_backend.fire_state_update(
            "trv_2", make_trv_state("trv_2", pi_heating_demand=60)
        )
        await hass.async_block_till_done()

        assert coord.state.max_pi_heating_demand == 60
        assert coord.state.heat_required is True
        await coord.async_teardown()

    async def test_window_open_detection(self, hass, mock_backend, subentry_data):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.fire_state_update(
            "trv_1", make_trv_state("trv_1", window_open_detection=WINDOW_OPEN_DETECTED)
        )
        await hass.async_block_till_done()

        assert coord.state.window_open is True
        await coord.async_teardown()

    async def test_availability_tracking(self, hass, mock_backend, subentry_data):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        # Initially unavailable (no updates yet)
        assert coord.state.available is False

        mock_backend.fire_state_update("trv_1", make_trv_state("trv_1"))
        await hass.async_block_till_done()

        # Now available
        assert coord.state.available is True
        await coord.async_teardown()

    async def test_state_callback_notified(self, hass, mock_backend, subentry_data):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        callback_states = []
        coord.register_state_callback(lambda s: callback_states.append(s))

        mock_backend.fire_state_update("trv_1", make_trv_state("trv_1"))
        await hass.async_block_till_done()

        assert len(callback_states) == 1
        assert isinstance(callback_states[0], RoomState)
        await coord.async_teardown()

    async def test_unregister_callback(self, hass, mock_backend, subentry_data):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        callback_states = []
        unsub = coord.register_state_callback(lambda s: callback_states.append(s))
        unsub()

        mock_backend.fire_state_update("trv_1", make_trv_state("trv_1"))
        await hass.async_block_till_done()

        assert len(callback_states) == 0
        await coord.async_teardown()


# ── External Temperature ──────────────────────────────────────────────


class TestExternalTemperature:
    """Tests for external temperature forwarding."""

    async def test_sends_initial_ext_temp(self, hass, mock_backend):
        """External temp is sent on setup when sensor has a valid state."""
        hass.states.async_set("sensor.temp", "21.5")
        data = make_subentry_data(temp_sensor="sensor.temp")
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        assert mock_backend.async_set_external_temperature.call_count == 2  # 2 TRVs
        call_args = mock_backend.async_set_external_temperature.call_args_list
        assert call_args[0][0] == ("trv_1", 21.5)
        assert call_args[1][0] == ("trv_2", 21.5)
        await coord.async_teardown()

    async def test_skips_unavailable_sensor(self, hass, mock_backend):
        hass.states.async_set("sensor.temp", STATE_UNAVAILABLE)
        data = make_subentry_data(temp_sensor="sensor.temp")
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        assert mock_backend.async_set_external_temperature.call_count == 0
        await coord.async_teardown()

    async def test_no_sensor_configured(self, hass, mock_backend, subentry_data):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        assert mock_backend.async_set_external_temperature.call_count == 0
        await coord.async_teardown()

    async def test_teardown_disables_ext_temp(self, hass, mock_backend):
        hass.states.async_set("sensor.temp", "21.5")
        data = make_subentry_data(temp_sensor="sensor.temp")
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()
        mock_backend.async_set_external_temperature.reset_mock()

        await coord.async_teardown()

        # Should send -80.0 (disabled) to each TRV
        assert mock_backend.async_set_external_temperature.call_count == 2
        for call in mock_backend.async_set_external_temperature.call_args_list:
            assert call[0][1] == -80.0  # EXTERNAL_TEMP_DISABLED / 100

    async def test_ext_temp_uses_trv_covered_state(self, hass, mock_backend):
        """radiator_covered from TRV state updates per-TRV ext temp tracking."""
        hass.states.async_set("sensor.temp", "21.5")
        data = make_subentry_data(temp_sensor="sensor.temp")
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        # Initially all TRVs default to covered=False
        assert coord._ext_temp_trv["trv_1"].covered is False
        assert coord._ext_temp_trv["trv_2"].covered is False

        # Simulate TRV reporting radiator_covered=True
        mock_backend.fire_state_update(
            "trv_1", make_trv_state("trv_1", radiator_covered=True)
        )
        assert coord._ext_temp_trv["trv_1"].covered is True
        assert coord._ext_temp_trv["trv_2"].covered is False  # unchanged

        await coord.async_teardown()

    async def test_ext_temp_mixed_room_tracking(self, hass, mock_backend):
        """Mixed covered/exposed room: each TRV tracks independently."""
        hass.states.async_set("sensor.temp", "21.5")
        data = make_subentry_data(temp_sensor="sensor.temp")
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        # Mark trv_1 as covered, trv_2 stays exposed
        mock_backend.fire_state_update(
            "trv_1", make_trv_state("trv_1", radiator_covered=True)
        )
        mock_backend.fire_state_update(
            "trv_2", make_trv_state("trv_2", radiator_covered=False)
        )

        # Both TRVs should have received the initial temp
        assert coord._ext_temp_trv["trv_1"].last_temp_sent == 21.5
        assert coord._ext_temp_trv["trv_2"].last_temp_sent == 21.5

        # Verify covered flags are independent
        assert coord._ext_temp_trv["trv_1"].covered is True
        assert coord._ext_temp_trv["trv_2"].covered is False

        await coord.async_teardown()

    async def test_ext_temp_per_trv_initial_send_sets_tracking(
        self, hass, mock_backend
    ):
        """Initial send populates per-TRV tracking for all TRVs."""
        hass.states.async_set("sensor.temp", "20.0")
        data = make_subentry_data(temp_sensor="sensor.temp")
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        for trv_id in ["trv_1", "trv_2"]:
            ext_state = coord._ext_temp_trv[trv_id]
            assert ext_state.last_temp_sent == 20.0
            assert ext_state.last_send_time > 0.0
            # Max interval timer should be scheduled
            assert ext_state.timer is not None

        await coord.async_teardown()

    async def test_ext_temp_teardown_cancels_all_per_trv_timers(
        self, hass, mock_backend
    ):
        """Teardown cancels all per-TRV timers."""
        hass.states.async_set("sensor.temp", "20.0")
        data = make_subentry_data(temp_sensor="sensor.temp")
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        # Verify timers exist
        for ext_state in coord._ext_temp_trv.values():
            assert ext_state.timer is not None

        await coord.async_teardown()

        # After teardown, all timers should be cancelled
        for ext_state in coord._ext_temp_trv.values():
            assert ext_state.timer is None

    async def test_ext_temp_covered_change_at_runtime(self, hass, mock_backend):
        """TRV changing radiator_covered at runtime updates tracking."""
        hass.states.async_set("sensor.temp", "21.5")
        data = make_subentry_data(temp_sensor="sensor.temp")
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        # Initially exposed
        assert coord._ext_temp_trv["trv_1"].covered is False

        # TRV reports covered=True
        mock_backend.fire_state_update(
            "trv_1", make_trv_state("trv_1", radiator_covered=True)
        )
        assert coord._ext_temp_trv["trv_1"].covered is True

        # TRV reports covered=False again
        mock_backend.fire_state_update(
            "trv_1", make_trv_state("trv_1", radiator_covered=False)
        )
        assert coord._ext_temp_trv["trv_1"].covered is False

        await coord.async_teardown()


# ── Heat Availability ─────────────────────────────────────────────────


class TestHeatAvailability:
    """Tests for heat availability signaling."""

    async def test_climate_heat_source(self, hass, mock_backend):
        hass.states.async_set("climate.boiler", "heat", {"hvac_action": "heating"})
        data = make_subentry_data(
            heat_source="climate.boiler",
            heat_source_type="climate",
        )
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        assert mock_backend.async_set_heat_available.call_count == 2
        for call in mock_backend.async_set_heat_available.call_args_list:
            assert call[0][1] is True
        assert coord.state.heat_available is True
        await coord.async_teardown()

    async def test_binary_sensor_heat_source(self, hass, mock_backend):
        hass.states.async_set("binary_sensor.boiler", STATE_ON)
        data = make_subentry_data(
            heat_source="binary_sensor.boiler",
            heat_source_type="binary_sensor",
        )
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        assert mock_backend.async_set_heat_available.call_count == 2
        for call in mock_backend.async_set_heat_available.call_args_list:
            assert call[0][1] is True
        await coord.async_teardown()

    async def test_climate_idle_means_no_heat(self, hass, mock_backend):
        hass.states.async_set("climate.boiler", "heat", {"hvac_action": "idle"})
        data = make_subentry_data(
            heat_source="climate.boiler",
            heat_source_type="climate",
        )
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        assert mock_backend.async_set_heat_available.call_count == 2
        for call in mock_backend.async_set_heat_available.call_args_list:
            assert call[0][1] is False
        await coord.async_teardown()


# ── Setpoint Coordination ─────────────────────────────────────────────


class TestSetpointCoordination:
    """Tests for setpoint coordination between TRVs."""

    async def test_manual_dial_forwards_to_others(
        self, hass, mock_backend, subentry_data
    ):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        # Initial state
        old = make_trv_state("trv_1", occupied_heating_setpoint=20.0)
        mock_backend.fire_state_update("trv_1", old)
        await hass.async_block_till_done()

        # Manual dial change
        new = make_trv_state(
            "trv_1",
            occupied_heating_setpoint=22.0,
            setpoint_change_source=SETPOINT_SOURCE_MANUAL,
        )
        mock_backend.fire_state_update("trv_1", new)
        await hass.async_block_till_done()

        # Should forward to trv_2 as Type 1
        mock_backend.async_send_setpoint_command.assert_called_once_with(
            "trv_2", 22.0, SETPOINT_TYPE_USER
        )
        await coord.async_teardown()

    async def test_no_forward_for_single_trv(
        self, hass, mock_backend, single_trv_subentry_data
    ):
        coord = RoomCoordinator(hass, mock_backend, single_trv_subentry_data)
        await coord.async_setup()

        old = make_trv_state("trv_1", occupied_heating_setpoint=20.0)
        mock_backend.fire_state_update("trv_1", old)
        await hass.async_block_till_done()

        new = make_trv_state(
            "trv_1",
            occupied_heating_setpoint=22.0,
            setpoint_change_source=SETPOINT_SOURCE_MANUAL,
        )
        mock_backend.fire_state_update("trv_1", new)
        await hass.async_block_till_done()

        mock_backend.async_send_setpoint_command.assert_not_called()
        await coord.async_teardown()

    async def test_no_forward_for_schedule_source(
        self, hass, mock_backend, subentry_data
    ):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        old = make_trv_state("trv_1", occupied_heating_setpoint=20.0)
        mock_backend.fire_state_update("trv_1", old)
        await hass.async_block_till_done()

        # Schedule-initiated change (source=1), should NOT forward
        new = make_trv_state(
            "trv_1",
            occupied_heating_setpoint=22.0,
            setpoint_change_source=1,
        )
        mock_backend.fire_state_update("trv_1", new)
        await hass.async_block_till_done()

        mock_backend.async_send_setpoint_command.assert_not_called()
        await coord.async_teardown()

    async def test_set_room_temperature(self, hass, mock_backend, subentry_data):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        await coord.async_set_room_temperature(23.0)
        await flush_setpoint_writes(hass)

        assert mock_backend.async_set_occupied_heating_setpoint.call_count == 2
        calls = mock_backend.async_set_occupied_heating_setpoint.call_args_list
        assert calls[0][0] == ("trv_1", 23.0)
        assert calls[1][0] == ("trv_2", 23.0)
        assert coord.state.target_temperature == 23.0
        await coord.async_teardown()


# ── Setpoint guard helpers ────────────────────────────────────────────
def _writes(mock_backend) -> list[tuple]:
    return [
        c.args for c in mock_backend.async_set_occupied_heating_setpoint.call_args_list
    ]


# ── Setpoint Debounce ─────────────────────────────────────────────────


class TestSetpointDebounce:
    """Tests for setpoint write debounce."""

    async def test_rapid_changes_single_write(
        self, hass, mock_backend, subentry_data, make_room
    ):
        coord, seen = await make_room(subentry_data, initial=22.5)
        values = [19.5, 18.5, 17.0, 21.5, 20.0, 23.5]
        for v in values:
            await coord.async_set_room_temperature(v)

        assert seen == values  # display follows every tap
        mock_backend.async_set_occupied_heating_setpoint.assert_not_called()

        await flush_setpoint_writes(hass)
        assert _writes(mock_backend) == [("trv_1", 23.5), ("trv_2", 23.5)]

    async def test_no_write_before_debounce(
        self, hass, mock_backend, subentry_data, make_room
    ):
        coord, _ = await make_room(subentry_data)
        await coord.async_set_room_temperature(22.0)
        await advance_time(hass, SETPOINT_WRITE_DEBOUNCE - 0.5)
        mock_backend.async_set_occupied_heating_setpoint.assert_not_called()
        await flush_setpoint_writes(hass)
        assert len(_writes(mock_backend)) == 2

    async def test_teardown_flushes_queued_write(
        self, hass, mock_backend, subentry_data
    ):
        coord, _ = await setup_room(hass, mock_backend, subentry_data)
        await coord.async_set_room_temperature(22.0)
        await coord.async_teardown()
        assert _writes(mock_backend) == [("trv_1", 22.0), ("trv_2", 22.0)]
        assert coord._unsub_write_debounce is None
        assert coord._unsub_pending_timeout is None

    async def test_dial_during_debounce_cancels_queued_write(
        self, hass, mock_backend, subentry_data, make_room
    ):
        coord, _ = await make_room(subentry_data)
        await coord.async_set_room_temperature(22.0)
        report_setpoint(mock_backend, "trv_2", 19.0, SETPOINT_SOURCE_MANUAL)
        await hass.async_block_till_done()
        await flush_setpoint_writes(hass)

        mock_backend.async_set_occupied_heating_setpoint.assert_not_called()
        mock_backend.async_send_setpoint_command.assert_called_once_with(
            "trv_1", 19.0, SETPOINT_TYPE_USER
        )
        assert coord.state.target_temperature == 19.0


# ── Pending Setpoint Guard ────────────────────────────────────────────


class TestPendingSetpointGuard:
    """Tests for pending setpoint guard logic."""

    async def test_stale_report_ignored(
        self, hass, mock_backend, subentry_data, make_room
    ):
        coord, _ = await make_room(subentry_data)
        await coord.async_set_room_temperature(21.0)
        await flush_setpoint_writes(hass)
        report_setpoint(mock_backend, "trv_1", 20.0)
        await hass.async_block_till_done()
        assert coord.state.target_temperature == 21.0

    async def test_confirmation_keeps_guard(
        self,
        hass,
        mock_backend,
        subentry_data,
        make_room,
    ):
        coord, _ = await make_room(subentry_data)
        await coord.async_set_room_temperature(21.0)
        await flush_setpoint_writes(hass)
        report_setpoint(mock_backend, "trv_1", 21.0)
        await hass.async_block_till_done()
        assert coord.state.target_temperature == 21.0
        assert coord._pending_setpoint is not None

    async def test_late_replay_after_confirmation_ignored(
        self, hass, mock_backend, subentry_data, make_room
    ):
        coord, seen = await make_room(subentry_data, initial=22.5)
        for v in (19.5, 23.5):
            await coord.async_set_room_temperature(v)
        await flush_setpoint_writes(hass)
        count = len(seen)

        for v in (23.5, 22.5, 19.5, 23.5, 19.5):  # confirm, then replays
            report_setpoint(mock_backend, "trv_1", v)
            await hass.async_block_till_done()

        assert coord.state.target_temperature == 23.5
        assert all(t == 23.5 for t in seen[count:])

    async def test_new_value_clears_guard(
        self, hass, mock_backend, subentry_data, make_room
    ):
        coord, _ = await make_room(subentry_data)
        await coord.async_set_room_temperature(22.0)
        await flush_setpoint_writes(hass)
        report_setpoint(mock_backend, "trv_1", 22.0)
        report_setpoint(mock_backend, "trv_1", 18.0, 1)  # e.g. schedule transition
        await hass.async_block_till_done()
        assert coord.state.target_temperature == 18.0
        assert coord._pending_setpoint is None

    async def test_stale_report_between_publishes(
        self, hass, mock_backend, subentry_data, make_room
    ):
        coord, seen = await make_room(subentry_data)

        async def _stale_on_first(trv_id, temperature):
            if trv_id == "trv_1":
                report_setpoint(mock_backend, "trv_1", 20.0)

        mock_backend.async_set_occupied_heating_setpoint = AsyncMock(
            side_effect=_stale_on_first
        )
        await coord.async_set_room_temperature(21.0)
        await flush_setpoint_writes(hass)
        assert coord.state.target_temperature == 21.0
        assert 20.0 not in seen

    async def test_dial_on_second_trv_not_flipped_by_first(
        self, hass, mock_backend, subentry_data, make_room
    ):
        coord, seen = await make_room(subentry_data)
        report_setpoint(mock_backend, "trv_2", 22.0, SETPOINT_SOURCE_MANUAL)
        assert coord.state.target_temperature == 22.0  # synchronous
        await hass.async_block_till_done()

        report_setpoint(mock_backend, "trv_1", 20.0)  # forward not yet applied
        await hass.async_block_till_done()
        assert coord.state.target_temperature == 22.0
        assert 20.0 not in seen

    async def test_teardown_cancels_timers(self, hass, mock_backend, subentry_data):
        coord, seen = await setup_room(hass, mock_backend, subentry_data)
        await coord.async_set_room_temperature(21.0)
        await flush_setpoint_writes(hass)
        await coord.async_teardown()
        count = len(seen)
        await advance_time(hass, SETPOINT_PENDING_TIMEOUT + 1)
        assert coord._unsub_pending_timeout is None
        assert len(seen) == count


# ── Setpoint Re-check ─────────────────────────────────────────────────


class TestSetpointRecheck:
    """Tests for setpoint re-check logic."""

    async def test_all_confirmed_no_resend(
        self, hass, mock_backend, subentry_data, make_room
    ):
        coord, _ = await make_room(subentry_data)
        await coord.async_set_room_temperature(22.0)
        await flush_setpoint_writes(hass)
        report_setpoint(mock_backend, "trv_1", 22.0)
        report_setpoint(mock_backend, "trv_2", 22.0)
        await hass.async_block_till_done()

        await advance_time(hass, SETPOINT_PENDING_TIMEOUT + 1)
        assert len(_writes(mock_backend)) == 2  # no re-send
        assert coord._pending_setpoint is None

    async def test_mismatched_trv_resent_once(
        self, hass, mock_backend, subentry_data, make_room
    ):
        coord, _ = await make_room(subentry_data)
        await coord.async_set_room_temperature(22.0)
        await flush_setpoint_writes(hass)
        report_setpoint(mock_backend, "trv_1", 22.0)  # trv_2 stays at 20.0
        await hass.async_block_till_done()

        await advance_time(hass, SETPOINT_PENDING_TIMEOUT + 1)
        assert _writes(mock_backend)[2:] == [("trv_2", 22.0)]
        assert coord._pending_setpoint is not None
        assert coord._pending_setpoint.recheck is True

        report_setpoint(mock_backend, "trv_2", 22.0)
        await hass.async_block_till_done()
        await advance_time(hass, SETPOINT_PENDING_TIMEOUT + 1)
        assert len(_writes(mock_backend)) == 3
        assert coord._pending_setpoint is None
        assert coord.state.target_temperature == 22.0

    async def test_gives_up_after_recheck(
        self, hass, mock_backend, subentry_data, make_room
    ):
        coord, seen = await make_room(subentry_data)
        await coord.async_set_room_temperature(22.0)
        await flush_setpoint_writes(hass)
        # Neither TRV ever reaches 22.0

        await advance_time(hass, SETPOINT_PENDING_TIMEOUT + 1)  # re-send
        await advance_time(hass, SETPOINT_PENDING_TIMEOUT + 1)  # give up

        assert len(_writes(mock_backend)) == 4  # 2 initial + 2 re-send
        assert coord._pending_setpoint is None
        assert coord.state.target_temperature == 20.0  # TRV reality
        assert seen[-1] == 20.0

    async def test_new_input_resets_recheck(
        self, hass, mock_backend, subentry_data, make_room
    ):
        coord, _ = await make_room(subentry_data)
        await coord.async_set_room_temperature(22.0)
        await flush_setpoint_writes(hass)
        await advance_time(hass, SETPOINT_PENDING_TIMEOUT + 1)  # re-send
        assert coord._pending_setpoint.recheck is True

        await coord.async_set_room_temperature(23.0)
        assert coord._pending_setpoint.recheck is False

    async def test_single_trv_dial_back_not_overridden(
        self, hass, mock_backend, single_trv_subentry_data, make_room
    ):
        """A dial turn back to the old value must win over the pending UI value."""
        coord, _ = await make_room(single_trv_subentry_data)  # TRV at 20.0
        await coord.async_set_room_temperature(22.0)
        await flush_setpoint_writes(hass)
        report_setpoint(mock_backend, "trv_1", 22.0)
        await hass.async_block_till_done()

        report_setpoint(mock_backend, "trv_1", 20.0, SETPOINT_SOURCE_MANUAL)  # dial
        await hass.async_block_till_done()
        assert coord.state.target_temperature == 20.0

        await advance_time(hass, SETPOINT_PENDING_TIMEOUT + 1)
        assert _writes(mock_backend) == [("trv_1", 22.0)]  # no re-send of 22
        assert coord.state.target_temperature == 20.0


# ── Own Echo Detection ────────────────────────────────────────────────


class TestOwnEchoDetection:
    """Tests for own echo detection."""

    async def test_manual_marked_confirmation_not_forwarded(
        self, hass, mock_backend, subentry_data, make_room
    ):
        coord, _ = await make_room(subentry_data)
        await coord.async_set_room_temperature(22.0)
        await flush_setpoint_writes(hass)
        report_setpoint(mock_backend, "trv_1", 22.0, SETPOINT_SOURCE_MANUAL)
        report_setpoint(mock_backend, "trv_2", 22.0, SETPOINT_SOURCE_MANUAL)
        await hass.async_block_till_done()
        mock_backend.async_send_setpoint_command.assert_not_called()
        assert coord.state.target_temperature == 22.0

    async def test_forwarded_value_not_bounced_back(
        self, hass, mock_backend, subentry_data, make_room
    ):
        coord, _ = await make_room(subentry_data)
        report_setpoint(mock_backend, "trv_2", 22.0, SETPOINT_SOURCE_MANUAL)  # dial
        await hass.async_block_till_done()
        mock_backend.async_send_setpoint_command.assert_called_once_with(
            "trv_1", 22.0, SETPOINT_TYPE_USER
        )
        report_setpoint(mock_backend, "trv_1", 22.0, SETPOINT_SOURCE_MANUAL)  # echo
        await hass.async_block_till_done()
        assert mock_backend.async_send_setpoint_command.call_count == 1

    async def test_echo_consumed_then_real_dial_forwarded(
        self, hass, mock_backend, subentry_data, make_room
    ):
        coord, _ = await make_room(subentry_data)
        await coord.async_set_room_temperature(22.0)
        await flush_setpoint_writes(hass)
        report_setpoint(mock_backend, "trv_1", 22.0, SETPOINT_SOURCE_MANUAL)  # echo
        await hass.async_block_till_done()
        report_setpoint(mock_backend, "trv_1", 23.0, SETPOINT_SOURCE_MANUAL)  # dial
        await hass.async_block_till_done()
        mock_backend.async_send_setpoint_command.assert_called_once_with(
            "trv_2", 23.0, SETPOINT_TYPE_USER
        )

    async def test_single_trv_echo_skips_coordination(
        self, hass, mock_backend, single_trv_subentry_data, make_room
    ):
        coord, _ = await make_room(single_trv_subentry_data)
        with patch.object(
            coord, "_async_check_setpoint_coordination", AsyncMock()
        ) as check:
            await coord.async_set_room_temperature(22.0)
            await flush_setpoint_writes(hass)
            report_setpoint(mock_backend, "trv_1", 22.0, SETPOINT_SOURCE_MANUAL)
            await hass.async_block_till_done()
            check.assert_not_called()

    async def test_resend_is_recorded_as_echo(
        self, hass, mock_backend, subentry_data, make_room
    ):
        coord, _ = await make_room(subentry_data)
        await coord.async_set_room_temperature(22.0)
        await flush_setpoint_writes(hass)
        report_setpoint(mock_backend, "trv_1", 22.0)
        await hass.async_block_till_done()
        await advance_time(hass, SETPOINT_PENDING_TIMEOUT + 1)  # re-send to trv_2

        report_setpoint(mock_backend, "trv_2", 22.0, SETPOINT_SOURCE_MANUAL)
        await hass.async_block_till_done()
        mock_backend.async_send_setpoint_command.assert_not_called()


# ── Power Cycle Detection ─────────────────────────────────────────────


class TestPowerCycleDetection:
    """Tests for power-cycle detection and schedule recovery."""

    async def test_power_cycle_timer_scheduled(self, hass, mock_backend, subentry_data):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()
        assert coord._power_cycle_timer is not None
        await coord.async_teardown()

    async def test_power_cycle_timer_cancelled_on_teardown(
        self, hass, mock_backend, subentry_data
    ):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()
        await coord.async_teardown()
        assert coord._power_cycle_timer is None

    async def test_power_cycle_e10_triggers_recovery(
        self, hass, mock_backend, subentry_data
    ):
        """E10 -> time sync + re-program (all 7 days, no clear)."""
        coord = await _programmed_room(hass, mock_backend, subentry_data)
        mock_backend.async_read_sw_error_code.return_value = "invalid_clock_information"
        mock_backend.async_get_weekly_schedule.return_value = None

        await coord._async_check_power_cycle()

        assert mock_backend.async_sync_time.call_count == 2
        mock_backend.async_clear_weekly_schedule.assert_not_called()
        assert mock_backend.async_set_weekly_schedule.call_count == 14
        await coord.async_teardown()

    async def test_power_cycle_schedule_empty_triggers_recovery(
        self, hass, mock_backend, subentry_data
    ):
        """Confirm empty schedule ([]) without E10 triggers recovery."""
        coord = await _programmed_room(hass, mock_backend, subentry_data)
        mock_backend.async_read_sw_error_code.return_value = "ok"
        mock_backend.async_get_weekly_schedule.return_value = []

        await coord._async_check_power_cycle()

        mock_backend.async_clear_weekly_schedule.assert_not_called()
        assert mock_backend.async_set_weekly_schedule.call_count == 14
        await coord.async_teardown()

    async def test_power_cycle_unreadable_schedule_no_recovery(
        self, hass, mock_backend, subentry_data
    ):
        """None (unsupported / no reply) is not a power cycle."""
        coord = await _programmed_room(hass, mock_backend, subentry_data)
        mock_backend.async_read_sw_error_code.return_value = "ok"
        mock_backend.async_get_weekly_schedule.return_value = None

        await coord._async_check_power_cycle()

        mock_backend.async_set_weekly_schedule.assert_not_called()
        mock_backend.async_clear_weekly_schedule.assert_not_called()
        await coord.async_teardown()

    async def test_no_power_cycle_schedule_present(
        self, hass, mock_backend, subentry_data
    ):
        """No action when schedule is still present on TRV."""
        coord = await _programmed_room(hass, mock_backend, subentry_data)
        mock_backend.async_read_sw_error_code.return_value = "ok"
        mock_backend.async_get_weekly_schedule.return_value = [(360, 2100)]

        await coord._async_check_power_cycle()

        mock_backend.async_sync_time.assert_not_called()
        mock_backend.async_set_weekly_schedule.assert_not_called()
        await coord.async_teardown()

    async def test_power_cycle_probes_a_schedule_day(
        self, hass, mock_backend, subentry_data
    ):
        """Wednesday-only schedule: probe Wednesday, not Monday."""
        ws = WeeklySchedule()
        ws.days[3] = DaySchedule(
            events=[ScheduleEvent(1080, 21.0), ScheduleEvent(1320, 17.0)]
        )
        coord = await _programmed_room(hass, mock_backend, subentry_data, ws)
        mock_backend.async_read_sw_error_code.return_value = "ok"
        mock_backend.async_get_weekly_schedule.return_value = [
            (1080, 2100),
            (1320, 1700),
        ]

        await coord._async_check_power_cycle()

        calls = mock_backend.async_get_weekly_schedule.call_args_list
        assert len(calls) == 2  # one per TRV
        assert {c.args[1] for c in calls} == {SCHEDULE_DOW_WEDNESDAY}
        mock_backend.async_set_weekly_schedule.assert_not_called()
        await coord.async_teardown()

    async def test_no_schedule_stored_skips_check(
        self, hass, mock_backend, subentry_data
    ):
        """No verification when no schedule is stored."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()
        mock_backend.async_sync_time.reset_mock()

        assert coord._current_schedule is None
        mock_backend.async_read_sw_error_code.return_value = "ok"

        await coord._async_check_power_cycle()

        # Should not call anything
        mock_backend.async_sync_time.assert_not_called()
        mock_backend.async_set_weekly_schedule.assert_not_called()
        await coord.async_teardown()

    async def test_device_announce_triggers_recovery(
        self, hass, mock_backend, subentry_data
    ):
        """After a real rejoin an unknown schedule (None) is re-programmed."""
        coord = await _programmed_room(hass, mock_backend, subentry_data)
        mock_backend.async_get_weekly_schedule.return_value = None

        trv_id = coord._trv_ids[0]
        await coord._async_handle_device_rejoin(trv_id)

        mock_backend.async_clear_weekly_schedule.assert_not_called()
        calls = mock_backend.async_set_weekly_schedule.call_args_list
        assert len(calls) == 7
        assert {c.args[0] for c in calls} == {trv_id}
        await coord.async_teardown()

    async def test_device_announce_no_recovery_if_schedule_present(
        self, hass, mock_backend, subentry_data
    ):
        """No recovery if schedule is still present after announce."""
        coord = await _programmed_room(hass, mock_backend, subentry_data)
        mock_backend.async_get_weekly_schedule.return_value = [(360, 2100)]

        await coord._async_handle_device_rejoin(coord._trv_ids[0])

        mock_backend.async_set_weekly_schedule.assert_not_called()
        await coord.async_teardown()

    async def test_device_announce_callback_registered(
        self, hass, mock_backend, subentry_data
    ):
        """Announce callback is registered during setup."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        # Backend should have announce callbacks registered
        assert len(mock_backend._announce_callbacks) > 0
        await coord.async_teardown()

    async def test_device_announce_restores_mode(
        self, hass, mock_backend, subentry_data
    ):
        coord = await _programmed_room(hass, mock_backend, subentry_data)
        await coord.async_set_schedule_mode(enabled=True, preheat=True)
        mock_backend.async_set_programming_mode.reset_mock()
        mock_backend.async_get_weekly_schedule.return_value = []

        trv_id = coord._trv_ids[0]
        await coord._async_handle_device_rejoin(trv_id)

        mock_backend.async_set_programming_mode.assert_called_once_with(
            trv_id, SCHEDULE_MODE_SCHEDULE_PREHEAT
        )
        await coord.async_teardown()

    async def test_rejoin_restores_load_balancing_enable(
        self, hass, mock_backend, subentry_data
    ):
        """Device rejoin re-writes load_balancing_enable if enabled."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.async_set_load_balancing_enable.reset_mock()
        mock_backend.async_get_weekly_schedule.return_value = None

        trv_id = coord._trv_ids[0]
        await coord._async_handle_device_rejoin(trv_id)

        # Should have re-written load_balancing_enable=true
        mock_backend.async_set_load_balancing_enable.assert_called_once_with(
            trv_id, True
        )
        await coord.async_teardown()

    async def test_reactive_e10_triggers_recovery(
        self, hass, mock_backend, subentry_data
    ):
        """E10 in pushed state data triggers power-cycle recovery."""
        coord = await _programmed_room(hass, mock_backend, subentry_data)
        mock_backend.async_get_weekly_schedule.return_value = None

        trv_id = coord._trv_ids[0]
        coord._handle_trv_state_update(
            trv_id,
            make_trv_state(
                entity_id=trv_id,
                raw={"system_status_code": "invalid_clock_information"},
            ),
        )
        await hass.async_block_till_done()

        mock_backend.async_clear_weekly_schedule.assert_not_called()
        assert mock_backend.async_set_weekly_schedule.call_count == 7
        assert trv_id not in coord._recovering_trvs
        await coord.async_teardown()

    async def test_reactive_e10_dedup_prevents_double_recovery(
        self, hass, mock_backend, subentry_data
    ):
        """Second E10 push while recovery is running does not trigger again."""
        coord = await _programmed_room(hass, mock_backend, subentry_data)
        mock_backend.async_get_weekly_schedule.return_value = None

        trv_id = coord._trv_ids[0]
        coord._recovering_trvs.add(trv_id)  # recovery already running
        coord._handle_trv_state_update(
            trv_id,
            make_trv_state(
                entity_id=trv_id,
                raw={"system_status_code": "invalid_clock_information"},
            ),
        )
        await hass.async_block_till_done()

        mock_backend.async_set_weekly_schedule.assert_not_called()
        coord._recovering_trvs.discard(trv_id)
        await coord.async_teardown()

    async def test_reactive_e10_no_trigger_without_error(
        self, hass, mock_backend, subentry_data
    ):
        """Normal state push (no E10) does not trigger recovery."""
        coord = await _programmed_room(hass, mock_backend, subentry_data)

        trv_id = coord._trv_ids[0]
        coord._handle_trv_state_update(
            trv_id,
            make_trv_state(
                entity_id=trv_id,
                raw={"system_status_code": "ok"},
            ),
        )
        await hass.async_block_till_done()

        mock_backend.async_set_weekly_schedule.assert_not_called()
        assert trv_id not in coord._recovering_trvs
        await coord.async_teardown()


# ── Device ID Resolution ──────────────────────────────────────────────


class TestDeviceIdHandling:
    """Tests verifying coordinator passes device registry UUIDs unchanged.

    Resolution from UUID to backend-specific identifier (e.g. Z2M friendly
    name) is now the backend's responsibility, not the coordinator's.
    """

    async def test_trv_ids_are_passed_through_unchanged(
        self, hass, mock_backend, subentry_data
    ):
        """Coordinator should use TRV IDs from config as-is (no resolution)."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        # Default subentry_data uses ["trv_1", "trv_2"]
        assert coord.trv_ids == ["trv_1", "trv_2"]
        assert "trv_1" in mock_backend._subscribed_trvs
        assert "trv_2" in mock_backend._subscribed_trvs
        await coord.async_teardown()

    async def test_device_uuids_passed_through_unchanged(self, hass, mock_backend):
        """Device registry UUIDs should be passed to the backend without resolution."""
        data = make_subentry_data(trv_ids=["uuid-abc-123", "uuid-def-456"])
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        assert coord.trv_ids == ["uuid-abc-123", "uuid-def-456"]
        assert "uuid-abc-123" in mock_backend._subscribed_trvs
        assert "uuid-def-456" in mock_backend._subscribed_trvs
        await coord.async_teardown()

    async def test_trv_ids_propagated_to_all_delegates(self, hass, mock_backend):
        """TRV IDs should be shared across all delegates via the same list reference."""
        data = make_subentry_data(trv_ids=["uuid-1", "uuid-2"])
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        expected = ["uuid-1", "uuid-2"]
        assert coord._schedule._trv_ids == expected
        assert coord._setpoint._trv_ids == expected
        assert coord._window._trv_ids == expected
        assert coord._preheat._trv_ids == expected
        assert coord._load_balance._trv_ids == expected
        assert coord._time_sync._trv_ids == expected
        assert coord._ext_temp._trv_ids == expected

        # Verify they are the SAME list object (shared reference)
        assert coord._schedule._trv_ids is coord._trv_ids
        assert coord._ext_temp._trv_ids is coord._trv_ids
        await coord.async_teardown()

    async def test_setup_does_not_mutate_original_data(self, hass, mock_backend):
        """Coordinator setup should not mutate the original subentry data dict."""
        original_trv_ids = ["uuid-abc", "uuid-def"]
        data = make_subentry_data(trv_ids=original_trv_ids.copy())

        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        # Original data dict should be unchanged
        assert data[CONF_TRV_ENTITIES] == original_trv_ids
        # Coordinator should have the same IDs (no resolution)
        assert coord.trv_ids == original_trv_ids
        await coord.async_teardown()


## ── Load Balancing ────────────────────────────────────────────────────


class TestLoadBalancing:
    """Tests for load balancing logic."""

    async def test_skips_single_trv_room(
        self, hass, mock_backend, single_trv_subentry_data
    ):
        coord = RoomCoordinator(hass, mock_backend, single_trv_subentry_data)
        await coord.async_setup()

        # Load balance timer should NOT be scheduled
        assert coord._load_balance_timer is None
        await coord.async_teardown()

    async def test_schedules_timer_for_multi_trv(
        self, hass, mock_backend, subentry_data
    ):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        assert coord._load_balance_timer is not None
        await coord.async_teardown()

    async def test_run_load_balance_calculates_mean(
        self, hass, mock_backend, subentry_data
    ):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        # Simulate load estimates from both TRVs
        mock_backend.fire_state_update(
            "trv_1", make_trv_state("trv_1", load_estimate=100)
        )
        mock_backend.fire_state_update(
            "trv_2", make_trv_state("trv_2", load_estimate=200)
        )
        await hass.async_block_till_done()

        # Manually run load balance
        await coord._async_run_load_balance()

        assert mock_backend.async_set_load_room_mean.call_count == 2
        # Mean of 100, 200 = 150
        for call in mock_backend.async_set_load_room_mean.call_args_list:
            assert call[0][1] == 150
        assert coord.state.load_room_mean == 150
        await coord.async_teardown()

    async def test_discards_invalid_estimates(self, hass, mock_backend, subentry_data):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.fire_state_update(
            "trv_1", make_trv_state("trv_1", load_estimate=LOAD_BALANCE_DISABLED_VALUE)
        )
        mock_backend.fire_state_update(
            "trv_2", make_trv_state("trv_2", load_estimate=200)
        )
        await hass.async_block_till_done()

        await coord._async_run_load_balance()

        # Only trv_2's estimate should be used; mean = 200
        for call in mock_backend.async_set_load_room_mean.call_args_list:
            assert call[0][1] == 200
        await coord.async_teardown()

    async def test_discards_below_threshold(self, hass, mock_backend, subentry_data):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.fire_state_update(
            "trv_1", make_trv_state("trv_1", load_estimate=-600)
        )
        mock_backend.fire_state_update(
            "trv_2", make_trv_state("trv_2", load_estimate=200)
        )
        await hass.async_block_till_done()

        await coord._async_run_load_balance()
        # Only trv_2 valid
        for call in mock_backend.async_set_load_room_mean.call_args_list:
            assert call[0][1] == 200
        await coord.async_teardown()

    async def test_no_valid_estimates_skips(self, hass, mock_backend, subentry_data):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        # No state updates, so no estimates
        await coord._async_run_load_balance()
        assert mock_backend.async_set_load_room_mean.call_count == 0
        await coord.async_teardown()

    async def test_seeds_load_room_mean_from_trv(
        self, hass, mock_backend, subentry_data
    ):
        """load_room_mean is seeded from the TRV's raw payload immediately."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        assert coord.state.load_room_mean is None  # Not yet seeded

        # TRV reports load_room_mean in its raw MQTT payload
        trv_state = make_trv_state("trv_1", load_estimate=100)
        trv_state.raw = {"load_room_mean": 861}
        mock_backend.fire_state_update("trv_1", trv_state)
        await hass.async_block_till_done()

        assert coord.state.load_room_mean == 861
        await coord.async_teardown()

    async def test_seed_does_not_overwrite_calculated_mean(
        self, hass, mock_backend, subentry_data
    ):
        """Once load_room_mean is set, seeding from TRV raw should not overwrite."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        # Simulate a load balance cycle producing a value
        mock_backend.fire_state_update(
            "trv_1", make_trv_state("trv_1", load_estimate=100)
        )
        mock_backend.fire_state_update(
            "trv_2", make_trv_state("trv_2", load_estimate=200)
        )
        await hass.async_block_till_done()
        await coord._async_run_load_balance()
        assert coord.state.load_room_mean == 150

        # Now a TRV reports a different load_room_mean in raw
        trv_state = make_trv_state("trv_1", load_estimate=100)
        trv_state.raw = {"load_room_mean": 999}
        mock_backend.fire_state_update("trv_1", trv_state)
        await hass.async_block_till_done()

        # Should NOT have been overwritten
        assert coord.state.load_room_mean == 150
        await coord.async_teardown()

    async def test_seed_skipped_for_single_trv(
        self, hass, mock_backend, single_trv_subentry_data
    ):
        """Seeding load_room_mean is skipped for single-TRV rooms."""
        coord = RoomCoordinator(hass, mock_backend, single_trv_subentry_data)
        await coord.async_setup()

        trv_state = make_trv_state("trv_1", load_estimate=100)
        trv_state.raw = {"load_room_mean": 500}
        mock_backend.fire_state_update("trv_1", trv_state)
        await hass.async_block_till_done()

        assert coord.state.load_room_mean is None
        await coord.async_teardown()

    async def test_seed_rejects_disabled_value(self, hass, mock_backend, subentry_data):
        """Seeding should reject -8000 (disabled sentinel)."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        trv_state = make_trv_state("trv_1", load_estimate=100)
        trv_state.raw = {"load_room_mean": -8000}
        mock_backend.fire_state_update("trv_1", trv_state)
        await hass.async_block_till_done()

        assert coord.state.load_room_mean is None
        await coord.async_teardown()

    async def test_seed_rejects_below_threshold(
        self, hass, mock_backend, subentry_data
    ):
        """Seeding should reject values below -500."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        trv_state = make_trv_state("trv_1", load_estimate=100)
        trv_state.raw = {"load_room_mean": -600}
        mock_backend.fire_state_update("trv_1", trv_state)
        await hass.async_block_till_done()

        assert coord.state.load_room_mean is None
        await coord.async_teardown()

    async def test_enable_load_balancing(self, hass, mock_backend, subentry_data):
        """async_enable_load_balancing writes to all TRVs and starts timer."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        # Disable first, then re-enable
        await coord.async_disable_load_balancing()
        assert coord._load_balance_timer is None
        assert coord.state.load_balancing_enabled is False

        mock_backend.async_set_load_balancing_enable.reset_mock()
        await coord.async_enable_load_balancing()
        assert coord.state.load_balancing_enabled is True
        assert coord._load_balance_timer is not None
        assert mock_backend.async_set_load_balancing_enable.call_count == 2
        for call in mock_backend.async_set_load_balancing_enable.call_args_list:
            assert call[0][1] is True
        await coord.async_teardown()

    async def test_disable_load_balancing(self, hass, mock_backend, subentry_data):
        """async_disable_load_balancing sends -8000 and stops timer."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        await coord.async_disable_load_balancing()

        assert coord.state.load_balancing_enabled is False
        assert coord.state.load_room_mean is None
        assert coord._load_balance_timer is None
        # Should have sent -8000 to both TRVs
        assert mock_backend.async_set_load_room_mean.call_count == 2
        for call in mock_backend.async_set_load_room_mean.call_args_list:
            assert call[0][1] == LOAD_BALANCE_DISABLED_VALUE
        await coord.async_teardown()

    async def test_setup_writes_load_balancing_enable_to_trvs(
        self, hass, mock_backend, subentry_data
    ):
        """On setup, multi-TRV rooms write load_balancing_enable=true to all TRVs."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        assert mock_backend.async_set_load_balancing_enable.call_count == 2
        calls = mock_backend.async_set_load_balancing_enable.call_args_list
        trv_ids_called = {c[0][0] for c in calls}
        assert trv_ids_called == {"trv_1", "trv_2"}
        for call in calls:
            assert call[0][1] is True
        assert coord.state.load_balancing_enabled is True
        await coord.async_teardown()

    async def test_single_trv_no_load_balancing_enabled(
        self, hass, mock_backend, single_trv_subentry_data
    ):
        """Single-TRV rooms should not enable load balancing."""
        coord = RoomCoordinator(hass, mock_backend, single_trv_subentry_data)
        await coord.async_setup()

        mock_backend.async_set_load_balancing_enable.assert_not_called()
        assert coord.state.load_balancing_enabled is False
        await coord.async_teardown()


# ── Window Open Coordination ──────────────────────────────────────────


class TestWindowCoordination:
    """Tests for window open coordination (spec AU417130778872en 3.3)."""

    async def test_window_open_forces_all_including_detector(
        self, hass, mock_backend, subentry_data
    ):
        """Local detection on one TRV forces external open on ALL room TRVs."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        state = make_trv_state("trv_1", window_open_detection=WINDOW_OPEN_DETECTED)
        mock_backend.fire_state_update("trv_1", state)
        await hass.async_block_till_done()

        calls = {
            c[0][0]: c[0][1]
            for c in mock_backend.async_set_external_window_open.call_args_list
        }
        assert calls == {"trv_1": True, "trv_2": True}
        assert coord._forced_window_open_trvs == {"trv_1", "trv_2"}
        await coord.async_teardown()

    async def test_no_window_coordination_single_trv(
        self, hass, mock_backend, single_trv_subentry_data
    ):
        coord = RoomCoordinator(hass, mock_backend, single_trv_subentry_data)
        await coord.async_setup()

        state = make_trv_state("trv_1", window_open_detection=WINDOW_OPEN_DETECTED)
        mock_backend.fire_state_update("trv_1", state)
        await hass.async_block_till_done()

        mock_backend.async_set_external_window_open.assert_not_called()
        await coord.async_teardown()

    async def test_state4_does_not_trigger_forcing(
        self, hass, mock_backend, subentry_data
    ):
        """State 4 (external_open) on an untracked TRV must not force others."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        state = make_trv_state("trv_1", window_open_detection=WINDOW_OPEN_EXTERNAL_OPEN)
        mock_backend.fire_state_update("trv_1", state)
        await hass.async_block_till_done()

        # The orphan recovery clears trv_1 itself, but trv_2 must never be forced.
        for call in mock_backend.async_set_external_window_open.call_args_list:
            assert call[0][0] != "trv_2" or call[0][1] is not True
        assert "trv_2" not in coord._forced_window_open_trvs
        await coord.async_teardown()

    async def test_orphan_state4_cleared_after_restart(
        self, hass, mock_backend, subentry_data
    ):
        """TRV in state 4 not tracked gets cleared (post-restart orphan)."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        assert len(coord._forced_window_open_trvs) == 0

        state = make_trv_state("trv_1", window_open_detection=WINDOW_OPEN_EXTERNAL_OPEN)
        mock_backend.fire_state_update("trv_1", state)
        await hass.async_block_till_done()

        mock_backend.async_set_external_window_open.assert_called_once_with(
            "trv_1", False
        )
        await coord.async_teardown()

    async def test_state4_tracked_trv_not_cleared_as_orphan(
        self, hass, mock_backend, subentry_data
    ):
        """A tracked TRV reporting state 4 is not cleared as an orphan."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        # trv_1 and trv_2 forced; only trv_1 has confirmed state 4 so far.
        coord._forced_window_open_trvs.update({"trv_1", "trv_2"})
        coord.state.trv_states["trv_2"] = make_trv_state(
            "trv_2", window_open_detection=WINDOW_OPEN_DETECTED
        )

        state = make_trv_state("trv_1", window_open_detection=WINDOW_OPEN_EXTERNAL_OPEN)
        coord.state.trv_states["trv_1"] = state
        mock_backend.fire_state_update("trv_1", state)
        await hass.async_block_till_done()

        # Not all forced TRVs are at state 4 yet (trv_2 still at 3) -> no clear.
        mock_backend.async_set_external_window_open.assert_not_called()
        assert coord._forced_window_open_trvs == {"trv_1", "trv_2"}
        await coord.async_teardown()

    async def test_clears_when_all_forced_report_state4(
        self, hass, mock_backend, subentry_data
    ):
        """Regression: non-detecting TRV is cleared once the room is closed.

        Reproduces the reported bug: detector closes but the other TRV kept
        external open. With all TRVs forced and all reporting state 4, every
        TRV must be cleared.
        """
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        # 1. trv_1 detects -> both TRVs forced.
        coord.state.trv_states["trv_1"] = make_trv_state(
            "trv_1", window_open_detection=WINDOW_OPEN_DETECTED
        )
        mock_backend.fire_state_update(
            "trv_1",
            make_trv_state("trv_1", window_open_detection=WINDOW_OPEN_DETECTED),
        )
        await hass.async_block_till_done()
        assert coord._forced_window_open_trvs == {"trv_1", "trv_2"}
        mock_backend.async_set_external_window_open.reset_mock()

        # 2. trv_2 immediately reports state 4 (locally closed, externally open).
        coord.state.trv_states["trv_2"] = make_trv_state(
            "trv_2", window_open_detection=WINDOW_OPEN_EXTERNAL_OPEN
        )
        mock_backend.fire_state_update(
            "trv_2",
            make_trv_state("trv_2", window_open_detection=WINDOW_OPEN_EXTERNAL_OPEN),
        )
        await hass.async_block_till_done()
        # trv_1 still at state 3 -> not all confirmed -> no clear yet.
        mock_backend.async_set_external_window_open.assert_not_called()

        # 3. Window closes: trv_1 goes 3 -> 4 -> deactivation clears ALL TRVs.
        state1 = make_trv_state(
            "trv_1", window_open_detection=WINDOW_OPEN_EXTERNAL_OPEN
        )
        coord.state.trv_states["trv_1"] = state1
        mock_backend.fire_state_update("trv_1", state1)
        await hass.async_block_till_done()

        cleared = {
            c[0][0]: c[0][1]
            for c in mock_backend.async_set_external_window_open.call_args_list
        }
        assert cleared == {"trv_1": False, "trv_2": False}
        assert len(coord._forced_window_open_trvs) == 0
        await coord.async_teardown()

    async def test_multi_detector_waits_for_all_to_close(
        self, hass, mock_backend, subentry_data
    ):
        """With two detectors, clearing waits until BOTH report state 4."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        # Both TRVs detect open; first activation forces all.
        coord.state.trv_states["trv_1"] = make_trv_state(
            "trv_1", window_open_detection=WINDOW_OPEN_DETECTED
        )
        mock_backend.fire_state_update(
            "trv_1",
            make_trv_state("trv_1", window_open_detection=WINDOW_OPEN_DETECTED),
        )
        await hass.async_block_till_done()
        coord.state.trv_states["trv_2"] = make_trv_state(
            "trv_2", window_open_detection=WINDOW_OPEN_DETECTED
        )
        mock_backend.fire_state_update(
            "trv_2",
            make_trv_state("trv_2", window_open_detection=WINDOW_OPEN_DETECTED),
        )
        await hass.async_block_till_done()
        assert coord._forced_window_open_trvs == {"trv_1", "trv_2"}
        mock_backend.async_set_external_window_open.reset_mock()

        # trv_1's window closes first -> state 4, but trv_2 still open (state 3).
        state1 = make_trv_state(
            "trv_1", window_open_detection=WINDOW_OPEN_EXTERNAL_OPEN
        )
        coord.state.trv_states["trv_1"] = state1
        mock_backend.fire_state_update("trv_1", state1)
        await hass.async_block_till_done()
        mock_backend.async_set_external_window_open.assert_not_called()

        # trv_2's window closes too -> both at state 4 -> clear all.
        state2 = make_trv_state(
            "trv_2", window_open_detection=WINDOW_OPEN_EXTERNAL_OPEN
        )
        coord.state.trv_states["trv_2"] = state2
        mock_backend.fire_state_update("trv_2", state2)
        await hass.async_block_till_done()

        cleared = {
            c[0][0]: c[0][1]
            for c in mock_backend.async_set_external_window_open.call_args_list
        }
        assert cleared == {"trv_1": False, "trv_2": False}
        assert len(coord._forced_window_open_trvs) == 0
        await coord.async_teardown()

    async def test_second_detector_reporting_state3_is_noop(
        self, hass, mock_backend, subentry_data
    ):
        """A second TRV reporting state 3 after activation does not re-force."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        coord.state.trv_states["trv_1"] = make_trv_state(
            "trv_1", window_open_detection=WINDOW_OPEN_DETECTED
        )
        mock_backend.fire_state_update(
            "trv_1",
            make_trv_state("trv_1", window_open_detection=WINDOW_OPEN_DETECTED),
        )
        await hass.async_block_till_done()
        assert coord._forced_window_open_trvs == {"trv_1", "trv_2"}
        mock_backend.async_set_external_window_open.reset_mock()

        mock_backend.fire_state_update(
            "trv_2",
            make_trv_state("trv_2", window_open_detection=WINDOW_OPEN_DETECTED),
        )
        await hass.async_block_till_done()

        mock_backend.async_set_external_window_open.assert_not_called()
        assert coord._forced_window_open_trvs == {"trv_1", "trv_2"}
        await coord.async_teardown()


# ── Window Sensors ────────────────────────────────────────────────────

WINDOW_1 = "binary_sensor.window_1"
WINDOW_2 = "binary_sensor.window_2"


def _external_window_writes(mock_backend) -> list[tuple[str, bool]]:
    """Return (trv_id, is_open) for every external window write."""
    return [
        (c[0][0], c[0][1])
        for c in mock_backend.async_set_external_window_open.call_args_list
    ]


class TestWindowSensors:
    """Tests for window sensors driving External Open Window."""

    async def test_open_sensor_at_setup_forces_all_trvs(self, hass, mock_backend):
        hass.states.async_set(WINDOW_1, STATE_ON)
        data = make_subentry_data(window_sensors=[WINDOW_1])
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        assert _external_window_writes(mock_backend) == [
            ("trv_1", True),
            ("trv_2", True),
        ]
        await coord.async_teardown()

    async def test_closed_sensor_at_setup_clears_all_trvs(self, hass, mock_backend):
        hass.states.async_set(WINDOW_1, STATE_OFF)
        data = make_subentry_data(window_sensors=[WINDOW_1])
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        assert _external_window_writes(mock_backend) == [
            ("trv_1", False),
            ("trv_2", False),
        ]
        await coord.async_teardown()

    async def test_open_and_close_single_trv(self, hass, mock_backend):
        hass.states.async_set(WINDOW_1, STATE_OFF)
        data = make_subentry_data(trv_ids=["trv_1"], window_sensors=[WINDOW_1])
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()
        mock_backend.async_set_external_window_open.reset_mock()

        hass.states.async_set(WINDOW_1, STATE_ON)
        await hass.async_block_till_done()
        hass.states.async_set(WINDOW_1, STATE_OFF)
        await hass.async_block_till_done()

        assert _external_window_writes(mock_backend) == [
            ("trv_1", True),
            ("trv_1", False),
        ]
        await coord.async_teardown()

    async def test_cleared_only_when_all_sensors_closed(self, hass, mock_backend):
        hass.states.async_set(WINDOW_1, STATE_ON)
        hass.states.async_set(WINDOW_2, STATE_ON)
        data = make_subentry_data(
            trv_ids=["trv_1"], window_sensors=[WINDOW_1, WINDOW_2]
        )
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()
        mock_backend.async_set_external_window_open.reset_mock()

        hass.states.async_set(WINDOW_1, STATE_OFF)
        await hass.async_block_till_done()
        mock_backend.async_set_external_window_open.assert_not_called()

        hass.states.async_set(WINDOW_2, STATE_OFF)
        await hass.async_block_till_done()
        assert _external_window_writes(mock_backend) == [("trv_1", False)]
        await coord.async_teardown()

    async def test_unavailable_sensor_counts_as_closed(self, hass, mock_backend):
        hass.states.async_set(WINDOW_1, STATE_ON)
        data = make_subentry_data(trv_ids=["trv_1"], window_sensors=[WINDOW_1])
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()
        mock_backend.async_set_external_window_open.reset_mock()

        hass.states.async_set(WINDOW_1, STATE_UNAVAILABLE)
        await hass.async_block_till_done()

        assert _external_window_writes(mock_backend) == [("trv_1", False)]
        await coord.async_teardown()

    @pytest.mark.parametrize(
        "window_state", [WINDOW_OPEN_DETECTED, WINDOW_OPEN_EXTERNAL_OPEN]
    )
    async def test_trv_window_state_ignored_with_sensors(
        self, hass, mock_backend, window_state
    ):
        """With sensors, TRV-reported window states trigger no writes.

        A TRV forced to external open may report 3 instead of 4, so the
        TRV-based coordination must not act on it.
        """
        hass.states.async_set(WINDOW_1, STATE_OFF)
        data = make_subentry_data(window_sensors=[WINDOW_1])
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()
        mock_backend.async_set_external_window_open.reset_mock()

        mock_backend.fire_state_update(
            "trv_1", make_trv_state("trv_1", window_open_detection=window_state)
        )
        await hass.async_block_till_done()

        mock_backend.async_set_external_window_open.assert_not_called()
        await coord.async_teardown()


# ── Radiator Covered Quirk ────────────────────────────────────────────


def _record_window_writes(mock_backend) -> list[tuple[str, str, bool]]:
    """Record covered and external window writes in call order."""
    calls: list[tuple[str, str, bool]] = []

    async def _covered(trv_id, covered):
        calls.append(("covered", trv_id, covered))

    async def _window(trv_id, is_open):
        calls.append(("window", trv_id, is_open))

    mock_backend.async_set_radiator_covered.side_effect = _covered
    mock_backend.async_set_external_window_open.side_effect = _window
    return calls


def _stored_suspended(hass_storage) -> list[str]:
    return hass_storage[COVERED_STORAGE_KEY]["data"]["trv_ids"]


def _seed_suspended(hass_storage, trv_ids: list[str]) -> None:
    hass_storage[COVERED_STORAGE_KEY] = {
        "version": COVERED_STORAGE_VERSION,
        "data": {"trv_ids": trv_ids},
    }


class TestCoveredQuirk:
    """Tests for suspending radiator_covered while a window is open."""

    async def _setup(self, hass, mock_backend, trv_ids, window_state):
        hass.states.async_set(WINDOW_1, window_state)
        data = make_subentry_data(trv_ids=trv_ids, window_sensors=[WINDOW_1])
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()
        return coord

    def _report(self, hass, mock_backend, trv_id, covered):
        mock_backend.fire_state_update(
            trv_id, make_trv_state(trv_id, radiator_covered=covered)
        )

    async def test_open_and_close_order(self, hass, mock_backend, hass_storage):
        coord = await self._setup(hass, mock_backend, ["trv_1"], STATE_OFF)
        self._report(hass, mock_backend, "trv_1", True)
        await hass.async_block_till_done()
        calls = _record_window_writes(mock_backend)

        hass.states.async_set(WINDOW_1, STATE_ON)
        await hass.async_block_till_done()
        assert calls == [("covered", "trv_1", False), ("window", "trv_1", True)]
        assert _stored_suspended(hass_storage) == ["trv_1"]

        calls.clear()
        hass.states.async_set(WINDOW_1, STATE_OFF)
        await hass.async_block_till_done()
        assert calls == [("window", "trv_1", False), ("covered", "trv_1", True)]
        # Still stored until the TRV confirms
        assert _stored_suspended(hass_storage) == ["trv_1"]

        self._report(hass, mock_backend, "trv_1", True)
        await hass.async_block_till_done()
        assert _stored_suspended(hass_storage) == []
        await coord.async_teardown()

    async def test_only_covered_trvs_suspended(self, hass, mock_backend):
        coord = await self._setup(hass, mock_backend, ["trv_1", "trv_2"], STATE_OFF)
        self._report(hass, mock_backend, "trv_1", True)
        self._report(hass, mock_backend, "trv_2", False)
        await hass.async_block_till_done()
        calls = _record_window_writes(mock_backend)

        hass.states.async_set(WINDOW_1, STATE_ON)
        await hass.async_block_till_done()
        assert calls == [
            ("covered", "trv_1", False),
            ("window", "trv_1", True),
            ("window", "trv_2", True),
        ]
        await coord.async_teardown()

    async def test_unknown_covered_state_not_touched(self, hass, mock_backend):
        coord = await self._setup(hass, mock_backend, ["trv_1"], STATE_OFF)
        hass.states.async_set(WINDOW_1, STATE_ON)
        await hass.async_block_till_done()
        hass.states.async_set(WINDOW_1, STATE_OFF)
        await hass.async_block_till_done()

        mock_backend.async_set_radiator_covered.assert_not_called()
        await coord.async_teardown()

    async def test_covered_reported_after_window_opened(
        self, hass, mock_backend, hass_storage
    ):
        """TRV state arriving after the window opened (e.g. HA start)."""
        coord = await self._setup(hass, mock_backend, ["trv_1", "trv_2"], STATE_ON)
        calls = _record_window_writes(mock_backend)

        self._report(hass, mock_backend, "trv_1", True)
        await hass.async_block_till_done()
        assert calls == [("covered", "trv_1", False), ("window", "trv_1", True)]
        assert _stored_suspended(hass_storage) == ["trv_1"]

        # A repeated report while suspended and open writes nothing
        calls.clear()
        self._report(hass, mock_backend, "trv_1", True)
        await hass.async_block_till_done()
        assert calls == []
        await coord.async_teardown()

    async def test_restart_with_window_closed_restores(
        self, hass, mock_backend, hass_storage
    ):
        _seed_suspended(hass_storage, ["trv_1"])
        calls = _record_window_writes(mock_backend)
        coord = await self._setup(hass, mock_backend, ["trv_1"], STATE_OFF)

        assert calls == [("window", "trv_1", False), ("covered", "trv_1", True)]
        await coord.async_teardown()

    async def test_restart_with_window_open_keeps_suspended(
        self, hass, mock_backend, hass_storage
    ):
        _seed_suspended(hass_storage, ["trv_1"])
        calls = _record_window_writes(mock_backend)
        coord = await self._setup(hass, mock_backend, ["trv_1"], STATE_ON)
        assert calls == [("covered", "trv_1", False), ("window", "trv_1", True)]

        calls.clear()
        hass.states.async_set(WINDOW_1, STATE_OFF)
        await hass.async_block_till_done()
        assert calls == [("window", "trv_1", False), ("covered", "trv_1", True)]
        await coord.async_teardown()

    async def test_other_rooms_trvs_not_restored(
        self, hass, mock_backend, hass_storage
    ):
        _seed_suspended(hass_storage, ["trv_other"])
        coord = await self._setup(hass, mock_backend, ["trv_1"], STATE_OFF)

        mock_backend.async_set_radiator_covered.assert_not_called()
        await coord.async_teardown()

    async def test_covered_write_failure_does_not_block_window(
        self, hass, mock_backend, caplog
    ):
        coord = await self._setup(hass, mock_backend, ["trv_1"], STATE_OFF)
        self._report(hass, mock_backend, "trv_1", True)
        await hass.async_block_till_done()
        mock_backend.async_set_radiator_covered.side_effect = RuntimeError("boom")
        mock_backend.async_set_external_window_open.reset_mock()

        hass.states.async_set(WINDOW_1, STATE_ON)
        await hass.async_block_till_done()

        mock_backend.async_set_external_window_open.assert_called_once_with(
            "trv_1", True
        )
        assert "Failed to suspend radiator_covered on TRV trv_1" in caplog.text
        await coord.async_teardown()

    async def test_no_window_sensors_never_writes_covered(self, hass, mock_backend):
        data = make_subentry_data(trv_ids=["trv_1"])
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()
        mock_backend.fire_state_update(
            "trv_1",
            make_trv_state(
                "trv_1",
                radiator_covered=True,
                window_open_detection=WINDOW_OPEN_DETECTED,
            ),
        )
        await hass.async_block_till_done()

        mock_backend.async_set_radiator_covered.assert_not_called()
        await coord.async_teardown()


# ── Preheat Coordination ─────────────────────────────────────────────


class TestPreheatCoordination:
    """Tests for preheat coordination across room TRVs."""

    async def test_preheat_forwards_to_other_trvs(
        self, hass, mock_backend, subentry_data
    ):
        """Preheat event on one TRV is forwarded to others."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.fire_state_update(
            "trv_1",
            make_trv_state("trv_1", preheat_status=True, preheat_time=1234),
        )
        await hass.async_block_till_done()

        mock_backend.async_send_preheat_command.assert_called_once_with("trv_2", 1234)
        await coord.async_teardown()

    async def test_skips_single_trv_room(
        self, hass, mock_backend, single_trv_subentry_data
    ):
        """Preheat coordination is skipped for single-TRV rooms."""
        coord = RoomCoordinator(hass, mock_backend, single_trv_subentry_data)
        await coord.async_setup()

        mock_backend.fire_state_update(
            "trv_1",
            make_trv_state("trv_1", preheat_status=True, preheat_time=1234),
        )
        await hass.async_block_till_done()

        mock_backend.async_send_preheat_command.assert_not_called()
        await coord.async_teardown()

    async def test_deduplicates_same_preheat_time(
        self, hass, mock_backend, subentry_data
    ):
        """Same preheat_time from same TRV is not forwarded twice."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.fire_state_update(
            "trv_1",
            make_trv_state("trv_1", preheat_status=True, preheat_time=1234),
        )
        await hass.async_block_till_done()
        assert mock_backend.async_send_preheat_command.call_count == 1

        # Same preheat_time again
        mock_backend.async_send_preheat_command.reset_mock()
        mock_backend.fire_state_update(
            "trv_1",
            make_trv_state("trv_1", preheat_status=True, preheat_time=1234),
        )
        await hass.async_block_till_done()
        mock_backend.async_send_preheat_command.assert_not_called()
        await coord.async_teardown()

    async def test_different_preheat_time_is_forwarded(
        self, hass, mock_backend, subentry_data
    ):
        """Different preheat_time from same TRV is forwarded."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.fire_state_update(
            "trv_1",
            make_trv_state("trv_1", preheat_status=True, preheat_time=1234),
        )
        await hass.async_block_till_done()

        mock_backend.async_send_preheat_command.reset_mock()
        mock_backend.fire_state_update(
            "trv_1",
            make_trv_state("trv_1", preheat_status=True, preheat_time=5678),
        )
        await hass.async_block_till_done()

        mock_backend.async_send_preheat_command.assert_called_once_with("trv_2", 5678)
        await coord.async_teardown()

    async def test_no_preheat_when_status_false(
        self, hass, mock_backend, subentry_data
    ):
        """No forwarding when preheat_status is False."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.fire_state_update(
            "trv_1",
            make_trv_state("trv_1", preheat_status=False, preheat_time=1234),
        )
        await hass.async_block_till_done()

        mock_backend.async_send_preheat_command.assert_not_called()
        await coord.async_teardown()

    async def test_no_preheat_when_time_none(self, hass, mock_backend, subentry_data):
        """No forwarding when preheat_time is None."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.fire_state_update(
            "trv_1",
            make_trv_state("trv_1", preheat_status=True, preheat_time=None),
        )
        await hass.async_block_till_done()

        mock_backend.async_send_preheat_command.assert_not_called()
        await coord.async_teardown()


# ── Time Sync ─────────────────────────────────────────────────────────


class TestTimeSync:
    """Tests for weekly time synchronization."""

    async def test_time_sync_timer_scheduled(self, hass, mock_backend, subentry_data):
        """Time sync timer is scheduled on setup."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        assert coord._time_sync_timer is not None
        await coord.async_teardown()

    async def test_time_sync_timer_cancelled_on_teardown(
        self, hass, mock_backend, subentry_data
    ):
        """Time sync timer is cancelled on teardown."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()
        assert coord._time_sync_timer is not None

        await coord.async_teardown()
        assert coord._time_sync_timer is None

    async def test_sync_time_all_calls_backend(self, hass, mock_backend, subentry_data):
        """_async_sync_time_all calls async_sync_time for each TRV."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        await coord._async_sync_time_all()

        assert mock_backend.async_sync_time.call_count == 4
        mock_backend.async_sync_time.assert_any_call("trv_1")
        mock_backend.async_sync_time.assert_any_call("trv_2")
        await coord.async_teardown()

    async def test_sync_time_handles_exception(self, hass, mock_backend, subentry_data):
        """Exception on one TRV does not prevent syncing others."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.async_sync_time.side_effect = [Exception("fail"), None]
        await coord._async_sync_time_all()

        assert mock_backend.async_sync_time.call_count == 4
        await coord.async_teardown()


# ── Schedule Programming ──────────────────────────────────────────────


class TestScheduleProgramming:
    """Tests for schedule programming and mode control."""

    async def test_program_schedule(self, hass, mock_backend, subentry_data):
        """All 7 days are written per TRV (empty days clear), no clear command."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        ws = WeeklySchedule()
        ws.days[1] = DaySchedule(
            events=[
                ScheduleEvent(360, 21.0),
                ScheduleEvent(1320, 18.0),
            ]
        )
        await coord.async_program_schedule(ws)
        await hass.async_block_till_done()

        mock_backend.async_clear_weekly_schedule.assert_not_called()
        by_trv = _set_calls_by_trv(mock_backend)
        assert set(by_trv) == {"trv_1", "trv_2"}
        for days in by_trv.values():
            assert set(days) == set(SCHEDULE_DOW_ALL)
            assert days[SCHEDULE_DOW_MONDAY] == [(360, 2100), (1320, 1800)]
            assert days[SCHEDULE_DOW_TUESDAY] == []
        assert mock_backend.async_set_weekly_schedule.call_count == 14

        assert coord._current_schedule is ws
        await coord.async_teardown()

    async def test_verification_reads_every_trv(
        self, hass, mock_backend, subentry_data
    ):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()
        mock_backend.async_get_weekly_schedule.return_value = [(360, 2100)]

        await coord.async_program_schedule(_monday_schedule())
        await hass.async_block_till_done()

        calls = mock_backend.async_get_weekly_schedule.call_args_list
        assert {c.args[0] for c in calls} == {"trv_1", "trv_2"}
        assert {c.args[1] for c in calls} == {SCHEDULE_DOW_MONDAY}
        await coord.async_teardown()

    async def test_teardown_cancels_verification(
        self, hass, mock_backend, subentry_data
    ):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()
        never = asyncio.Event()

        async def _hang(*_args):
            await never.wait()

        mock_backend.async_get_weekly_schedule.side_effect = _hang
        await coord.async_program_schedule(_monday_schedule())
        for _ in range(3):
            await asyncio.sleep(0)  # Let the verification task start
        task = coord._schedule._verify_task
        assert task is not None and not task.done()

        await coord.async_teardown()
        for _ in range(3):
            await asyncio.sleep(0)
        assert task.cancelled()
        assert coord._schedule._verify_task is None

    async def test_unsupported_trv_skipped_and_logged_once(
        self, hass, mock_backend, subentry_data, caplog
    ):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        async def _set(trv_id, **_kwargs):
            if trv_id == "trv_1":
                raise ScheduleNotSupportedError("no schedule_<day>")

        mock_backend.async_set_weekly_schedule.side_effect = _set

        await coord.async_program_schedule(_monday_schedule())
        await coord.async_program_schedule(_monday_schedule())
        await hass.async_block_till_done()

        calls = mock_backend.async_set_weekly_schedule.call_args_list
        assert sum(c.args[0] == "trv_1" for c in calls) == 2  # 1st day only twice
        assert sum(c.args[0] == "trv_2" for c in calls) == 14
        assert caplog.text.count("Skipping schedule for TRV trv_1") == 1
        # verification skips on unsupported TRV
        assert {
            c.args[0] for c in mock_backend.async_get_weekly_schedule.call_args_list
        } == {"trv_2"}
        await coord.async_teardown()

    async def test_program_invalid_schedule_raises(
        self, hass, mock_backend, subentry_data
    ):
        """Invalid schedule should raise ValueError."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        ws = WeeklySchedule()
        # Add too many events to one day
        ws.days[0] = DaySchedule(
            events=[ScheduleEvent(i * 100, 20.0) for i in range(7)]
        )

        with pytest.raises(ValueError, match="Invalid schedule"):
            await coord.async_program_schedule(ws)

        await coord.async_teardown()

    async def test_clear_schedule(self, hass, mock_backend, subentry_data):
        """Clearing schedule should clear TRVs and set manual mode."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        # First program a schedule
        ws = WeeklySchedule()
        ws.days[1] = DaySchedule(events=[ScheduleEvent(360, 21.0)])
        await coord.async_program_schedule(ws)
        assert coord._current_schedule is not None

        # Clear it
        mock_backend.async_clear_weekly_schedule.reset_mock()
        await coord.async_clear_schedule()

        assert mock_backend.async_clear_weekly_schedule.call_count == 2
        assert coord._current_schedule is None
        assert coord.schedule_mode == SCHEDULE_MODE_MANUAL

        await coord.async_teardown()

    async def test_set_programming_mode_schedule(
        self, hass, mock_backend, subentry_data
    ):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        await coord.async_set_programming_mode_option("schedule")
        assert coord.schedule_mode == SCHEDULE_MODE_SCHEDULE
        assert coord.schedule_mode_option == "schedule"
        assert mock_backend.async_set_programming_mode.call_count == 2

        await coord.async_teardown()

    async def test_set_programming_mode_preheat(
        self, hass, mock_backend, subentry_data
    ):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        await coord.async_set_programming_mode_option("schedule_with_preheat")
        assert coord.schedule_mode == SCHEDULE_MODE_SCHEDULE_PREHEAT

        await coord.async_teardown()

    async def test_set_programming_mode_pause_raises(
        self, hass, mock_backend, subentry_data
    ):
        """'pause' is no longer a valid option and should raise ValueError."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        with pytest.raises(ValueError, match="Invalid"):
            await coord.async_set_programming_mode_option("pause")

        await coord.async_teardown()

    async def test_set_programming_mode_invalid(
        self, hass, mock_backend, subentry_data
    ):
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        with pytest.raises(ValueError, match="Invalid"):
            await coord.async_set_programming_mode_option("invalid_mode")

        await coord.async_teardown()

    async def test_set_schedule_mode_helper(self, hass, mock_backend, subentry_data):
        """async_set_schedule_mode should map enabled/preheat/eco to mode values."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        await coord.async_set_schedule_mode(enabled=True)
        assert coord.schedule_mode == SCHEDULE_MODE_SCHEDULE

        await coord.async_set_schedule_mode(enabled=True, preheat=True)
        assert coord.schedule_mode == SCHEDULE_MODE_SCHEDULE_PREHEAT

        await coord.async_set_schedule_mode(enabled=False)
        assert coord.schedule_mode == SCHEDULE_MODE_MANUAL

        await coord.async_teardown()

    async def test_initial_schedule_mode(self, hass, mock_backend, subentry_data):
        """Schedule mode should start as manual."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        assert coord.schedule_mode == SCHEDULE_MODE_MANUAL
        assert coord.schedule_mode_option == "manual"
        assert coord._current_schedule is None


# ── Schedule Helper Sync ──────────────────────────────────────────────


class TestScheduleHelperSync:
    """Sync the HA schedule helper (real `schedule` integration)."""

    @staticmethod
    def _room(hass, mock_backend, **kwargs):
        return RoomCoordinator(
            hass,
            mock_backend,
            make_subentry_data(schedule_entity=SCHEDULE_HELPER, **kwargs),
        )

    async def test_setup_loads_baseline_without_writing(
        self, hass, mock_backend, schedule_helper
    ):
        coord = self._room(hass, mock_backend)
        await coord.async_setup()
        await hass.async_block_till_done()

        expected = [
            ScheduleEvent(360, DEFAULT_AT_HOME_TEMP),
            ScheduleEvent(480, DEFAULT_AWAY_TEMP),
        ]
        assert coord._current_schedule is not None
        assert coord._current_schedule.days[1].events == expected  # Monday
        assert coord._current_schedule.days[2].events == expected  # Tuesday
        mock_backend.async_set_weekly_schedule.assert_not_called()
        mock_backend.async_clear_weekly_schedule.assert_not_called()
        mock_backend.async_set_programming_mode.assert_not_called()
        assert coord.schedule_mode == SCHEDULE_MODE_MANUAL
        await coord.async_teardown()

    async def test_unchanged_schedule_is_not_reprogrammed(
        self, hass, mock_backend, schedule_helper
    ):
        """On/off flips resync, but the TRVs are not written again."""
        coord = self._room(hass, mock_backend)
        await coord.async_setup()

        await coord._schedule.async_sync_from_entity()
        await hass.async_block_till_done()

        mock_backend.async_set_weekly_schedule.assert_not_called()
        mock_backend.async_set_programming_mode.assert_not_called()
        await coord.async_teardown()

    async def test_edit_without_state_change_programs(
        self, hass, mock_backend, schedule_helper
    ):
        """Adding a block only fires state_reported; it must still programm."""
        coord = self._room(hass, mock_backend)
        await coord.async_setup()
        await hass.async_block_till_done()
        state_changed = async_capture_events(hass, EVENT_STATE_CHANGED)

        # Wednesday block: state(off) and next_event (Tue 06:00) stay the same
        await schedule_helper.async_update_config(
            {
                "id": "heating",
                "name": "Heating",
                "monday": [{"from": "06:00", "to": "08:00"}],
                "tuesday": [{"from": "06:00", "to": "08:00"}],
                "wednesday": [{"from": "18:00", "to": "22:00"}],
            }
        )
        await hass.async_block_till_done()

        assert [
            e for e in state_changed if e.data["entity_id"] == SCHEDULE_HELPER
        ] == []
        assert coord._current_schedule is not None
        assert coord._current_schedule.days[3].events == [
            ScheduleEvent(1080, DEFAULT_AT_HOME_TEMP),
            ScheduleEvent(1320, DEFAULT_AWAY_TEMP),
        ]

        by_trv = _set_calls_by_trv(mock_backend)
        assert set(by_trv) == {"trv_1", "trv_2"}
        for days in by_trv.values():
            assert set(days) == set(SCHEDULE_DOW_ALL)
            assert (1080, HOME_X100) in days[SCHEDULE_DOW_WEDNESDAY]
            assert (1320, AWAY_X100) in days[SCHEDULE_DOW_WEDNESDAY]
            assert days[SCHEDULE_DOW_SUNDAY] == []
        mock_backend.async_clear_weekly_schedule.assert_not_called()

        # preheat_enabled defaults to True
        assert coord.schedule_mode == SCHEDULE_MODE_SCHEDULE_PREHEAT
        assert mock_backend.async_set_programming_mode.call_count == 2
        await coord.async_teardown()

    async def test_edit_with_preheat_disabled_sets_schedule_mode(
        self, hass, mock_backend, schedule_helper
    ):
        coord = self._room(hass, mock_backend, preheat_enabled=False)
        await coord.async_setup()
        await schedule_helper.async_update_config(
            {
                "id": "heating",
                "name": "Heating",
                "monday": [{"from": "06:00", "to": "08:00"}],
            }
        )
        await hass.async_block_till_done()
        assert coord.schedule_mode == SCHEDULE_MODE_SCHEDULE
        await coord.async_teardown()

    async def test_missing_entity_programs_nothing(self, hass, mock_backend):
        coord = self._room(hass, mock_backend)
        await coord.async_setup()
        await hass.async_block_till_done()
        mock_backend.async_set_weekly_schedule.assert_not_called()
        assert coord._current_schedule is None
        await coord.async_teardown()

    async def test_helper_without_blocks_programs_nothing(
        self, hass, mock_backend, freezer
    ):
        assert await async_setup_component(
            hass, "schedule", {"schedule": {"heating": {"name": "Heating"}}}
        )
        await hass.async_block_till_done()
        coord = self._room(hass, mock_backend)
        await coord.async_setup()
        await coord._schedule.async_sync_from_entity()
        await hass.async_block_till_done()
        mock_backend.async_set_weekly_schedule.assert_not_called()
        assert coord._current_schedule is None
        await coord.async_teardown()
        entity = hass.data[DATA_SCHEDULE].component.get_entity(SCHEDULE_HELPER)
        await entity.async_remove()

    async def test_invalid_helper_programs_nothing(
        self, hass, mock_backend, schedule_helper, caplog
    ):
        """4 separate blocks on one day can't be stored on the TRV."""
        coord = self._room(hass, mock_backend)
        await coord.async_setup()
        await schedule_helper.async_update_config(
            {
                "id": "heating",
                "name": "Heating",
                "monday": [
                    {"from": "01:00", "to": "02:00"},
                    {"from": "03:00", "to": "04:00"},
                    {"from": "05:00", "to": "06:00"},
                    {"from": "07:00", "to": "08:00"},
                ],
            }
        )
        await hass.async_block_till_done()
        mock_backend.async_set_weekly_schedule.assert_not_called()
        assert "exceeds maximum" in caplog.text
        await coord.async_teardown()


# ── Remote Climate Sync ───────────────────────────────────────────────


class TestRemoteClimateSync:
    """Tests for bidirectional remote climate setpoint synchronization."""

    @pytest.fixture(autouse=True)
    async def _register_climate_service(self, hass):
        """Register a mock climate.set_temperature service for tests."""
        self.climate_service_calls: list[dict] = []

        async def mock_set_temperature(call):
            self.climate_service_calls.append(dict(call.data))

        hass.services.async_register("climate", "set_temperature", mock_set_temperature)

    async def test_remote_climate_change_syncs_to_trvs(self, hass, mock_backend):
        """When remote climate setpoint changes, it should sync to all TRVs."""
        # Set up remote climate entity (single-mode)
        hass.states.async_set("climate.remote", "heat", {"temperature": 22.0})
        data = make_subentry_data(remote_climate="climate.remote")
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        # Establish initial room setpoint so the change detection works
        mock_backend.fire_state_update(
            "trv_1", make_trv_state("trv_1", occupied_heating_setpoint=20.0)
        )
        await hass.async_block_till_done()

        # Now change the remote climate setpoint
        mock_backend.async_set_occupied_heating_setpoint.reset_mock()
        hass.states.async_set("climate.remote", "heat", {"temperature": 23.0})
        await flush_setpoint_writes(hass)
        await hass.async_block_till_done()

        # Should write 23.0 to both TRVs
        assert mock_backend.async_set_occupied_heating_setpoint.call_count == 2
        calls = mock_backend.async_set_occupied_heating_setpoint.call_args_list
        assert calls[0][0] == ("trv_1", 23.0)
        assert calls[1][0] == ("trv_2", 23.0)
        assert coord.state.target_temperature == 23.0
        await coord.async_teardown()

    async def test_remote_climate_dual_mode_uses_temp_low(self, hass, mock_backend):
        """Dual-mode remote climate should use target_temp_low (heating)."""
        hass.states.async_set(
            "climate.remote",
            "heat_cool",
            {"target_temp_low": 22.0, "target_temp_high": 26.0},
        )
        data = make_subentry_data(remote_climate="climate.remote")
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        # Set initial TRV state
        mock_backend.fire_state_update(
            "trv_1", make_trv_state("trv_1", occupied_heating_setpoint=20.0)
        )
        await hass.async_block_till_done()

        # Change remote climate target_temp_low
        mock_backend.async_set_occupied_heating_setpoint.reset_mock()
        hass.states.async_set(
            "climate.remote",
            "heat_cool",
            {"target_temp_low": 23.5, "target_temp_high": 26.0},
        )
        await flush_setpoint_writes(hass)
        await hass.async_block_till_done()

        # Should write 23.5 to TRVs
        assert mock_backend.async_set_occupied_heating_setpoint.call_count == 2
        calls = mock_backend.async_set_occupied_heating_setpoint.call_args_list
        assert calls[0][0] == ("trv_1", 23.5)
        assert calls[1][0] == ("trv_2", 23.5)
        await coord.async_teardown()

    async def test_trv_manual_dial_syncs_to_remote_climate(self, hass, mock_backend):
        """Manual TRV dial change should sync to remote climate."""
        hass.states.async_set("climate.remote", "heat", {"temperature": 20.0})
        data = make_subentry_data(remote_climate="climate.remote")
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        # Initial state
        old = make_trv_state("trv_1", occupied_heating_setpoint=20.0)
        mock_backend.fire_state_update("trv_1", old)
        await hass.async_block_till_done()

        # Manual dial change
        new = make_trv_state(
            "trv_1",
            occupied_heating_setpoint=22.0,
            setpoint_change_source=SETPOINT_SOURCE_MANUAL,
        )
        mock_backend.fire_state_update("trv_1", new)
        await hass.async_block_till_done()

        # Should have called climate.set_temperature on the remote
        assert len(self.climate_service_calls) == 1
        assert self.climate_service_calls[0]["entity_id"] == "climate.remote"
        assert self.climate_service_calls[0]["temperature"] == 22.0
        await coord.async_teardown()

    async def test_trv_manual_dial_syncs_remote_dual_mode(self, hass, mock_backend):
        """Manual TRV dial change should use target_temp_low for dual-mode remote."""
        hass.states.async_set(
            "climate.remote",
            "heat_cool",
            {"target_temp_low": 20.0, "target_temp_high": 26.0},
        )
        data = make_subentry_data(remote_climate="climate.remote")
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        old = make_trv_state("trv_1", occupied_heating_setpoint=20.0)
        mock_backend.fire_state_update("trv_1", old)
        await hass.async_block_till_done()

        new = make_trv_state(
            "trv_1",
            occupied_heating_setpoint=22.0,
            setpoint_change_source=SETPOINT_SOURCE_MANUAL,
        )
        mock_backend.fire_state_update("trv_1", new)
        await hass.async_block_till_done()

        assert len(self.climate_service_calls) == 1
        assert self.climate_service_calls[0]["target_temp_low"] == 22.0
        assert self.climate_service_calls[0]["target_temp_high"] == 26.0
        await coord.async_teardown()

    async def test_set_room_temperature_syncs_to_remote(self, hass, mock_backend):
        """Setting room temperature via virtual climate should sync to remote."""
        hass.states.async_set("climate.remote", "heat", {"temperature": 20.0})
        data = make_subentry_data(remote_climate="climate.remote")
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        await coord.async_set_room_temperature(23.0)
        await flush_setpoint_writes(hass)
        await hass.async_block_till_done()

        # TRVs should be written
        assert mock_backend.async_set_occupied_heating_setpoint.call_count == 2

        # Remote climate should also be synced
        assert len(self.climate_service_calls) == 1
        assert self.climate_service_calls[0]["entity_id"] == "climate.remote"
        assert self.climate_service_calls[0]["temperature"] == 23.0
        await coord.async_teardown()

    async def test_anti_echo_suppresses_remote_event(self, hass, mock_backend):
        """After syncing to remote, the resulting state event should be suppressed."""
        hass.states.async_set("climate.remote", "heat", {"temperature": 20.0})
        data = make_subentry_data(remote_climate="climate.remote")
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        # Set room temp (this syncs to remote and sets suppression window)
        await coord.async_set_room_temperature(23.0)
        await flush_setpoint_writes(hass)
        await hass.async_block_till_done()

        # Now simulate the remote climate echoing back the same temp
        mock_backend.async_set_occupied_heating_setpoint.reset_mock()
        hass.states.async_set("climate.remote", "heat", {"temperature": 23.0})
        await hass.async_block_till_done()

        # Should NOT have written to TRVs again (suppressed by anti-echo)
        mock_backend.async_set_occupied_heating_setpoint.assert_not_called()
        await coord.async_teardown()

    async def test_no_sync_when_same_setpoint(self, hass, mock_backend):
        """Remote climate change matching current setpoint should be ignored."""
        hass.states.async_set("climate.remote", "heat", {"temperature": 22.0})
        data = make_subentry_data(remote_climate="climate.remote")
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        # Set up TRV state matching the remote climate
        mock_backend.fire_state_update(
            "trv_1", make_trv_state("trv_1", occupied_heating_setpoint=22.0)
        )
        await hass.async_block_till_done()
        mock_backend.async_set_occupied_heating_setpoint.reset_mock()

        # "Change" remote climate to same temperature
        hass.states.async_set("climate.remote", "heat", {"temperature": 22.0})
        await hass.async_block_till_done()

        # Should not write to TRVs
        mock_backend.async_set_occupied_heating_setpoint.assert_not_called()
        await coord.async_teardown()

    async def test_remote_unavailable_ignored(self, hass, mock_backend):
        """Remote climate going unavailable should be ignored."""
        hass.states.async_set("climate.remote", "heat", {"temperature": 22.0})
        data = make_subentry_data(remote_climate="climate.remote")
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        mock_backend.fire_state_update(
            "trv_1", make_trv_state("trv_1", occupied_heating_setpoint=22.0)
        )
        await hass.async_block_till_done()
        mock_backend.async_set_occupied_heating_setpoint.reset_mock()

        # Set remote climate to unavailable
        hass.states.async_set("climate.remote", STATE_UNAVAILABLE)
        await hass.async_block_till_done()

        # Should not write to TRVs
        mock_backend.async_set_occupied_heating_setpoint.assert_not_called()
        await coord.async_teardown()

    async def test_no_remote_climate_configured(
        self, hass, mock_backend, subentry_data
    ):
        """No remote climate configured should not cause issues."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        # async_set_room_temperature should work without remote climate
        await coord.async_set_room_temperature(23.0)
        await flush_setpoint_writes(hass)
        assert mock_backend.async_set_occupied_heating_setpoint.call_count == 2

        # No climate service calls should have been made
        assert len(self.climate_service_calls) == 0
        await coord.async_teardown()

    async def test_single_trv_manual_dial_syncs_to_remote(self, hass, mock_backend):
        """Single-TRV room: manual dial change should still sync to remote climate."""
        hass.states.async_set("climate.remote", "heat", {"temperature": 20.0})
        data = make_subentry_data(trv_ids=["trv_1"], remote_climate="climate.remote")
        coord = RoomCoordinator(hass, mock_backend, data)
        await coord.async_setup()

        old = make_trv_state("trv_1", occupied_heating_setpoint=20.0)
        mock_backend.fire_state_update("trv_1", old)
        await hass.async_block_till_done()

        new = make_trv_state(
            "trv_1",
            occupied_heating_setpoint=22.0,
            setpoint_change_source=SETPOINT_SOURCE_MANUAL,
        )
        mock_backend.fire_state_update("trv_1", new)
        await hass.async_block_till_done()

        # Should NOT forward to other TRVs (there are none)
        mock_backend.async_send_setpoint_command.assert_not_called()

        # But SHOULD sync to remote climate
        assert len(self.climate_service_calls) == 1
        assert self.climate_service_calls[0]["entity_id"] == "climate.remote"
        assert self.climate_service_calls[0]["temperature"] == 22.0

        # Room state should still be updated
        assert coord.state.target_temperature == 22.0
        await coord.async_teardown()

    async def test_extract_setpoint_single_mode(self, hass):
        """_extract_remote_climate_setpoint with single-mode climate."""
        state = MagicMock()
        state.attributes = {"temperature": 22.5}
        result = RoomCoordinator._extract_remote_climate_setpoint(state)
        assert result == 22.5

    async def test_extract_setpoint_dual_mode(self, hass):
        """_extract_remote_climate_setpoint with dual-mode climate."""
        state = MagicMock()
        state.attributes = {"target_temp_low": 21.0, "target_temp_high": 25.0}
        result = RoomCoordinator._extract_remote_climate_setpoint(state)
        assert result == 21.0

    async def test_extract_setpoint_dual_mode_prefers_temp_low(self, hass):
        """Dual-mode should use target_temp_low even if temperature is also set."""
        state = MagicMock()
        state.attributes = {
            "target_temp_low": 21.0,
            "target_temp_high": 25.0,
            "temperature": 23.0,
        }
        result = RoomCoordinator._extract_remote_climate_setpoint(state)
        assert result == 21.0

    async def test_extract_setpoint_no_temp(self, hass):
        """_extract_remote_climate_setpoint returns None when no temp attributes."""
        state = MagicMock()
        state.attributes = {}
        result = RoomCoordinator._extract_remote_climate_setpoint(state)
        assert result is None


# ── Window Delegate Exception Handling ────────────────────────────────


class TestWindowExceptionHandling:
    """Tests for exception handler branches in WindowDelegate."""

    async def test_window_state_none_early_return(
        self, hass, mock_backend, subentry_data
    ):
        """window_open_detection=None should cause early return (no coordination)."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        state = make_trv_state("trv_1", window_open_detection=None)
        mock_backend.fire_state_update("trv_1", state)
        await hass.async_block_till_done()

        mock_backend.async_set_external_window_open.assert_not_called()
        await coord.async_teardown()

    async def test_force_open_exception_logged(
        self, hass, mock_backend, subentry_data, caplog
    ):
        """Exception in async_set_external_window_open(True) is caught and logged."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.async_set_external_window_open.side_effect = RuntimeError(
            "test error"
        )

        state = make_trv_state("trv_1", window_open_detection=WINDOW_OPEN_DETECTED)
        mock_backend.fire_state_update("trv_1", state)
        await hass.async_block_till_done()

        assert "Failed to set external_window_open on trv_2" in caplog.text
        # TRV should NOT have been added to forced set since the call failed
        assert "trv_2" not in coord._forced_window_open_trvs
        await coord.async_teardown()

    async def test_orphan_clear_exception_logged(
        self, hass, mock_backend, subentry_data, caplog
    ):
        """Exception clearing orphaned external_window_open is caught and logged."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.async_set_external_window_open.side_effect = RuntimeError(
            "test error"
        )

        # TRV reports state 4 but is not tracked -> orphan
        assert len(coord._forced_window_open_trvs) == 0
        state = make_trv_state("trv_1", window_open_detection=WINDOW_OPEN_EXTERNAL_OPEN)
        mock_backend.fire_state_update("trv_1", state)
        await hass.async_block_till_done()

        assert "Failed to clear orphaned external_window_open on trv_1" in caplog.text
        await coord.async_teardown()

    async def test_deactivate_exception_logged(
        self, hass, mock_backend, subentry_data, caplog
    ):
        """Exception during deactivation (clearing forced TRVs) is caught and logged."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        # Force trv_2 via window detection on trv_1
        coord._forced_window_open_trvs.add("trv_2")
        coord.state.trv_states["trv_2"] = make_trv_state(
            "trv_2", window_open_detection=WINDOW_OPEN_EXTERNAL_OPEN
        )

        # Now set up the exception for the deactivation call
        mock_backend.async_set_external_window_open.side_effect = RuntimeError(
            "test error"
        )

        # trv_1 reports window closed -> deactivation fires
        state = make_trv_state("trv_1", window_open_detection=1)
        mock_backend.fire_state_update("trv_1", state)
        await hass.async_block_till_done()

        assert "Failed to clear external_window_open on trv_2" in caplog.text
        # forced_trvs should still be cleared after the loop
        assert len(coord._forced_window_open_trvs) == 0
        await coord.async_teardown()


# ── Preheat Delegate Exception Handling ───────────────────────────────


class TestPreheatExceptionHandling:
    """Tests for exception handler branches in PreheatDelegate."""

    async def test_preheat_forward_exception_logged(
        self, hass, mock_backend, subentry_data, caplog
    ):
        """Exception in async_send_preheat_command is caught and logged."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.async_send_preheat_command.side_effect = RuntimeError("test error")

        mock_backend.fire_state_update(
            "trv_1",
            make_trv_state("trv_1", preheat_status=True, preheat_time=1234),
        )
        await hass.async_block_till_done()

        assert "Failed to forward preheat to TRV trv_2" in caplog.text
        await coord.async_teardown()


# ── Load Balancer Exception Handling ──────────────────────────────────


class TestLoadBalancerExceptionHandling:
    """Tests for exception handler branches and early returns in LoadBalanceDelegate."""

    async def test_async_run_early_return_single_trv(
        self, hass, mock_backend, single_trv_subentry_data
    ):
        """_async_run() returns None early when only one TRV."""
        coord = RoomCoordinator(hass, mock_backend, single_trv_subentry_data)
        await coord.async_setup()

        result = await coord._load_balance._async_run()
        assert result is None
        mock_backend.async_set_load_room_mean.assert_not_called()
        await coord.async_teardown()

    async def test_async_enable_early_return_single_trv(
        self, hass, mock_backend, single_trv_subentry_data
    ):
        """async_enable() returns early when only one TRV."""
        coord = RoomCoordinator(hass, mock_backend, single_trv_subentry_data)
        await coord.async_setup()

        await coord._load_balance.async_enable()
        mock_backend.async_set_load_balancing_enable.assert_not_called()
        await coord.async_teardown()

    async def test_async_run_set_load_room_mean_exception_logged(
        self, hass, mock_backend, subentry_data, caplog
    ):
        """Exception in async_set_load_room_mean during _async_run is caught."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        # Populate valid load estimates
        mock_backend.fire_state_update(
            "trv_1", make_trv_state("trv_1", load_estimate=100)
        )
        mock_backend.fire_state_update(
            "trv_2", make_trv_state("trv_2", load_estimate=200)
        )
        await hass.async_block_till_done()

        mock_backend.async_set_load_room_mean.side_effect = RuntimeError("test error")

        result = await coord._load_balance._async_run()
        # Should still return the computed mean
        assert result == 150
        assert "Failed to set load_room_mean on TRV" in caplog.text
        await coord.async_teardown()

    async def test_async_enable_exception_logged(
        self, hass, mock_backend, subentry_data, caplog
    ):
        """Exception in async_set_load_balancing_enable during enable is caught."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        # Disable first so we can re-enable
        await coord.async_disable_load_balancing()
        mock_backend.async_set_load_balancing_enable.reset_mock()

        mock_backend.async_set_load_balancing_enable.side_effect = RuntimeError(
            "test error"
        )

        # Should not raise despite the exception
        await coord._load_balance.async_enable()
        assert "Failed to set load_balancing_enable on" in caplog.text
        await coord.async_teardown()

    async def test_async_disable_set_load_room_mean_exception_logged(
        self, hass, mock_backend, subentry_data, caplog
    ):
        """Exception in async_set_load_room_mean during disable is caught."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.async_set_load_room_mean.side_effect = RuntimeError("test error")

        await coord.async_disable_load_balancing()
        assert "Failed to send disabled load_room_mean to" in caplog.text
        await coord.async_teardown()

    async def test_async_disable_set_load_balancing_enable_exception_logged(
        self, hass, mock_backend, subentry_data, caplog
    ):
        """Exception in async_set_load_balancing_enable(False) during disable is caught."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.async_set_load_balancing_enable.side_effect = RuntimeError(
            "test error"
        )

        await coord.async_disable_load_balancing()
        assert "Failed to set load_balancing_enable on" in caplog.text
        await coord.async_teardown()

    async def test_async_setup_trvs_exception_logged(
        self, hass, mock_backend, subentry_data, caplog
    ):
        """Exception in async_set_load_balancing_enable during setup_trvs is caught."""
        mock_backend.async_set_load_balancing_enable.side_effect = RuntimeError(
            "test error"
        )

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        # async_setup calls async_setup_trvs internally
        await coord.async_setup()

        assert "Failed to set load_balancing_enable on" in caplog.text
        await coord.async_teardown()


# ── Setpoint Delegate Exception Handling ──────────────────────────────


class TestSetpointExceptionHandling:
    """Tests for exception handler branches in SetpointDelegate."""

    async def test_is_programmatic_property(self, hass, mock_backend, subentry_data):
        """is_programmatic property returns False by default."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        assert coord._setpoint.is_programmatic is False
        await coord.async_teardown()

    async def test_forward_setpoint_exception_logged(
        self, hass, mock_backend, subentry_data, caplog
    ):
        """Exception in async_send_setpoint_command is caught and logged."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.async_send_setpoint_command.side_effect = RuntimeError(
            "test error"
        )

        # Initial state
        old = make_trv_state("trv_1", occupied_heating_setpoint=20.0)
        mock_backend.fire_state_update("trv_1", old)
        await hass.async_block_till_done()

        # Manual dial change
        new = make_trv_state(
            "trv_1",
            occupied_heating_setpoint=22.0,
            setpoint_change_source=SETPOINT_SOURCE_MANUAL,
        )
        mock_backend.fire_state_update("trv_1", new)
        await hass.async_block_till_done()

        assert "Failed to forward setpoint to TRV trv_2" in caplog.text
        # _programmatic should be reset to False after the exception
        assert coord._setpoint.is_programmatic is False
        await coord.async_teardown()

    async def test_set_room_temperature_exception_logged(
        self, hass, mock_backend, subentry_data, caplog
    ):
        """Exception in async_set_occupied_heating_setpoint is caught and logged."""
        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()

        mock_backend.async_set_occupied_heating_setpoint.side_effect = RuntimeError(
            "test error"
        )

        await coord.async_set_room_temperature(23.0)
        await flush_setpoint_writes(hass)

        assert "Failed to set setpoint on TRV" in caplog.text
        # _programmatic should be reset to False after the exception
        assert coord._setpoint.is_programmatic is False
        await coord.async_teardown()


# ── Setpoint Delegate Echo Detection ──────────────────────────────────
class TestSetpointDelegateEcho:
    """Tests for setpoint delegate echo detection."""

    def _delegate(self, hass, mock_backend):
        return SetpointDelegate(hass, mock_backend, "Room", ["trv_1", "trv_2"], "")

    def test_match_within_tolerance(self, hass, mock_backend):
        d = self._delegate(hass, mock_backend)
        d._record_write("trv_1", 22.0)
        assert d.consume_own_echo("trv_1", 22.04)

    def test_consumed_once(self, hass, mock_backend):
        d = self._delegate(hass, mock_backend)
        d._record_write("trv_1", 22.0)
        assert d.consume_own_echo("trv_1", 22.0)
        assert not d.consume_own_echo("trv_1", 22.0)

    def test_per_trv(self, hass, mock_backend):
        d = self._delegate(hass, mock_backend)
        d._record_write("trv_1", 22.0)
        assert not d.consume_own_echo("trv_2", 22.0)

    def test_expired_entries_pruned(self, hass, mock_backend):
        d = self._delegate(hass, mock_backend)
        d._record_write("trv_1", 22.0)
        future = time.monotonic() + SETPOINT_PENDING_TIMEOUT + 1
        with patch(
            "custom_components.danfoss_ally_gateway.coordinator.setpoint.time.monotonic",
            return_value=future,
        ):
            assert not d.consume_own_echo("trv_1", 22.0)
        assert "trv_1" not in d._recent_writes
