"""Shared test fixtures for Danfoss Ally Gateway tests."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed_exact

from custom_components.danfoss_ally_gateway.backend import DanfossBackend, TRVState
from custom_components.danfoss_ally_gateway.const import (
    BACKEND_Z2M,
    CONF_AT_HOME_TEMP,
    CONF_AWAY_TEMP,
    CONF_BACKEND,
    CONF_HEAT_SOURCE,
    CONF_HEAT_SOURCE_TYPE,
    CONF_MQTT_BASE_TOPIC,
    CONF_PREHEAT_ENABLED,
    CONF_REMOTE_CLIMATE,
    CONF_ROOM_NAME,
    CONF_SCHEDULE_ENTITY,
    CONF_TEMP_SENSOR,
    CONF_TRV_ENTITIES,
    CONF_WINDOW_SENSORS,
    DEFAULT_AT_HOME_TEMP,
    DEFAULT_AWAY_TEMP,
    SETPOINT_WRITE_DEBOUNCE,
)
from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

# ── Mock Backend ──────────────────────────────────────────────────────


class MockBackend(DanfossBackend):
    """Mock backend for testing coordinator and entity logic.

    All write/command methods are AsyncMock so tests can assert calls.
    State callbacks can be triggered manually via `fire_state_update()`.
    """

    # Satisfy ABC by defining all abstract methods at class level.
    # These will be replaced by AsyncMock instances in __init__.
    async def async_set_external_temperature(self, trv_id, temperature):
        """Placeholder."""

    async def async_set_occupied_heating_setpoint(self, trv_id, temperature):
        """Placeholder."""

    async def async_set_heat_available(self, trv_id, available):
        """Placeholder."""

    async def async_set_load_room_mean(self, trv_id, value):
        """Placeholder."""

    async def async_set_load_balancing_enable(self, trv_id, enable):
        """Placeholder."""

    async def async_set_external_window_open(self, trv_id, is_open):
        """Placeholder."""

    async def async_set_radiator_covered(self, trv_id, covered):
        """Placeholder."""

    async def async_send_setpoint_command(self, trv_id, temperature, command_type):
        """Placeholder."""

    async def async_send_preheat_command(self, trv_id, timestamp):
        """Placeholder."""

    async def async_sync_time(self, trv_id):
        """Placeholder."""

    async def async_set_weekly_schedule(
        self, trv_id, day_of_week, num_transitions, mode, transitions
    ):
        """Placeholder."""

    async def async_get_weekly_schedule(self, trv_id, day_of_week):
        """Placeholder."""

    async def async_clear_weekly_schedule(self, trv_id):
        """Placeholder."""

    async def async_set_programming_mode(self, trv_id, mode):
        """Placeholder."""

    async def async_read_sw_error_code(self, trv_id):
        """Placeholder."""

    async def async_resolve_trv_identifier(self, device_registry_id):
        """Placeholder."""

    def __init__(self, hass):
        """Initialize mock backend."""
        super().__init__(hass)
        self._subscribed_trvs: set[str] = set()

        # Replace all write/command methods with AsyncMock for assertion
        self.async_set_external_temperature = AsyncMock()
        self.async_set_occupied_heating_setpoint = AsyncMock()
        self.async_set_heat_available = AsyncMock()
        self.async_set_load_room_mean = AsyncMock()
        self.async_set_load_balancing_enable = AsyncMock()
        self.async_set_external_window_open = AsyncMock()
        self.async_set_radiator_covered = AsyncMock()
        self.async_send_setpoint_command = AsyncMock()
        self.async_send_preheat_command = AsyncMock()
        self.async_sync_time = AsyncMock()
        self.async_set_weekly_schedule = AsyncMock()
        self.async_get_weekly_schedule = AsyncMock(return_value=None)
        self.async_clear_weekly_schedule = AsyncMock()
        self.async_set_programming_mode = AsyncMock()
        self.async_read_sw_error_code = AsyncMock(return_value=None)
        self.async_resolve_trv_identifier = AsyncMock(return_value=None)

    async def async_setup(self) -> None:
        """No-op setup."""

    async def async_teardown(self) -> None:
        """No-op teardown."""

    async def async_subscribe_trv(self, trv_id: str) -> None:
        """Track subscription."""
        self._subscribed_trvs.add(trv_id)

    async def async_unsubscribe_trv(self, trv_id: str) -> None:
        """Track unsubscription."""
        self._subscribed_trvs.discard(trv_id)

    async def async_get_trv_state(self, trv_id: str) -> TRVState | None:
        """Return None (no cached state in mock)."""
        return None

    def fire_state_update(self, trv_id: str, state: TRVState) -> None:
        """Manually fire a state update as if a TRV reported."""
        self._fire_state_update(trv_id, state)


@pytest.fixture
def mock_backend(hass):
    """Create a mock backend."""
    return MockBackend(hass)


# ── Room subentry data helpers ────────────────────────────────────────


def make_subentry_data(
    room_name: str = "Living Room",
    trv_ids: list[str] | None = None,
    temp_sensor: str = "",
    heat_source: str = "",
    heat_source_type: str = "",
    remote_climate: str = "",
    schedule_entity: str = "",
    at_home_temp: float = DEFAULT_AT_HOME_TEMP,
    away_temp: float = DEFAULT_AWAY_TEMP,
    preheat_enabled: bool = True,
    window_sensors: list[str] | None = None,
) -> dict[str, Any]:
    """Build a subentry data dict for creating a RoomCoordinator."""
    return {
        CONF_ROOM_NAME: room_name,
        CONF_TRV_ENTITIES: trv_ids or ["trv_1", "trv_2"],
        CONF_TEMP_SENSOR: temp_sensor,
        CONF_HEAT_SOURCE: heat_source,
        CONF_HEAT_SOURCE_TYPE: heat_source_type,
        CONF_REMOTE_CLIMATE: remote_climate,
        CONF_SCHEDULE_ENTITY: schedule_entity,
        CONF_AT_HOME_TEMP: at_home_temp,
        CONF_AWAY_TEMP: away_temp,
        CONF_PREHEAT_ENABLED: preheat_enabled,
        CONF_WINDOW_SENSORS: window_sensors or [],
    }


@pytest.fixture
def subentry_data():
    """Default subentry data with two TRVs."""
    return make_subentry_data()


@pytest.fixture
def single_trv_subentry_data():
    """Subentry data with a single TRV."""
    return make_subentry_data(trv_ids=["trv_1"])


# ── Room setup helpers ────────────────────────────────────────────────


async def setup_room(
    hass, mock_backend, subentry_data, initial: float = 20.0
) -> tuple[RoomCoordinator, list[float | None]]:
    """Set up a room whose TRVs report `initial` and record target updates.

    Returns the coordinator and a list that receives `target_temperature`
    on every state notification after setup. The caller must tear down
    (or use the `make_room` fixture).
    """
    coord = RoomCoordinator(hass, mock_backend, subentry_data)
    await coord.async_setup()
    for trv in coord.trv_ids:
        mock_backend.fire_state_update(
            trv, make_trv_state(trv, occupied_heating_setpoint=initial)
        )
    await hass.async_block_till_done()
    seen: list[float | None] = []
    coord.register_state_callback(lambda s: seen.append(s.target_temperature))
    return coord, seen


@pytest.fixture
async def make_room(hass, mock_backend):
    """Factory for set-up rooms; all are torn down after the test."""
    rooms: list[RoomCoordinator] = []

    async def _make(subentry_data, initial: float = 20.0):
        coord, seen = await setup_room(hass, mock_backend, subentry_data, initial)
        rooms.append(coord)
        return coord, seen

    yield _make

    for coord in rooms:
        await coord.async_teardown()


# ── Coordinator fixtures ──────────────────────────────────────────────


@pytest.fixture
def coordinator(hass, mock_backend, subentry_data):
    """Create a RoomCoordinator (not yet set up)."""
    return RoomCoordinator(hass, mock_backend, subentry_data)


@pytest.fixture
def single_trv_coordinator(hass, mock_backend, single_trv_subentry_data):
    """Create a single-TRV RoomCoordinator (not yet set up)."""
    return RoomCoordinator(hass, mock_backend, single_trv_subentry_data)


# ── TRVState factory ──────────────────────────────────────────────────


def make_trv_state(
    entity_id: str = "trv_1",
    local_temperature: float | None = 21.0,
    occupied_heating_setpoint: float | None = 22.0,
    pi_heating_demand: int | None = 50,
    heat_required: bool | None = True,
    load_estimate: int | None = 100,
    window_open_detection: int | None = 0,
    setpoint_change_source: int | None = None,
    preheat_status: bool | None = None,
    preheat_time: int | None = None,
    **kwargs: Any,
) -> TRVState:
    """Create a TRVState with sensible defaults."""
    return TRVState(
        entity_id=entity_id,
        local_temperature=local_temperature,
        occupied_heating_setpoint=occupied_heating_setpoint,
        pi_heating_demand=pi_heating_demand,
        heat_required=heat_required,
        load_estimate=load_estimate,
        window_open_detection=window_open_detection,
        setpoint_change_source=setpoint_change_source,
        preheat_status=preheat_status,
        preheat_time=preheat_time,
        **kwargs,
    )


# ── Config entry helpers ──────────────────────────────────────────────


def make_config_entry_data(
    backend: str = BACKEND_Z2M,
    mqtt_base_topic: str = "zigbee2mqtt",
) -> dict[str, Any]:
    """Build config entry data dict."""
    data: dict[str, Any] = {CONF_BACKEND: backend}
    if backend == BACKEND_Z2M:
        data[CONF_MQTT_BASE_TOPIC] = mqtt_base_topic
    return data


# ── Device Info helper ────────────────────────────────────────────────


def device_info_value(device_info, key: str):
    """Read a DeviceInfo field on HA 2026.11 (TypeDict) and 2026.12+ (dataclass)."""
    if hasattr(device_info, key):
        return getattr(device_info, key)
    return device_info[key]


# ── Time / setpoint helpers ───────────────────────────────────────────


async def advance_time(hass, seconds: float) -> None:
    """Fire timers scheduled up to `seconds` from now and let tasks run.

    Timers re-scheduled by a fired callback need another call.
    """
    async_fire_time_changed_exact(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


async def flush_setpoint_writes(hass) -> None:
    """Let the setpoint write debounce fire."""
    await advance_time(hass, SETPOINT_WRITE_DEBOUNCE + 0.1)


def report_setpoint(mock_backend, trv, value, source=None) -> None:
    """Simulate a TRV state report with the given setpoint."""
    mock_backend.fire_state_update(
        trv,
        make_trv_state(
            trv, occupied_heating_setpoint=value, setpoint_change_source=source
        ),
    )
