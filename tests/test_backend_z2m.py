"""Tests for the Zigbee2MQTT backend."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.helpers import issue_registry as ir

from custom_components.danfoss_ally_gateway.backend import (
    ScheduleNotSupportedError,
    TRVState,
)
from custom_components.danfoss_ally_gateway.backend.z2m import (
    _Z2M_SCHEDULE_KEYS,
    Z2MBackend,
    _dow_to_key,
    _format_z2m_day,
    _parse_bool,
    _parse_setpoint_change_source,
    _parse_trv_state,
    _parse_window_open,
    _parse_z2m_day,
)
from custom_components.danfoss_ally_gateway.const import (
    DOMAIN,
    EXTERNAL_TEMP_DISABLED,
    SCHEDULE_DOW_ALL,
    Z2M_ATTR_EXTERNAL_MEASURED_ROOM_SENSOR,
    Z2M_ATTR_EXTERNAL_WINDOW_OPEN,
    Z2M_ATTR_HEAT_AVAILABLE,
    Z2M_ATTR_LOAD_BALANCING_ENABLE,
    Z2M_ATTR_LOAD_ESTIMATE,
    Z2M_ATTR_LOAD_ROOM_MEAN,
    Z2M_ATTR_LOCAL_TEMPERATURE,
    Z2M_ATTR_OCCUPIED_HEATING_SETPOINT,
    Z2M_ATTR_PI_HEATING_DEMAND,
    Z2M_ATTR_PROGRAMMING_MODE,
    Z2M_ATTR_RADIATOR_COVERED,
    Z2M_ATTR_WINDOW_OPEN_DETECTION,
)

Z2M_MODULE = "custom_components.danfoss_ally_gateway.backend.z2m"
BRIDGE_DEVICES = "zigbee2mqtt/bridge/devices"
TRV_TOPIC = "zigbee2mqtt/trv1"


def _capture_mqtt(mock_mqtt) -> dict[str, Any]:
    """Make mqtt.async_subscribe record its callbacks by topic."""
    handlers: dict[str, Any] = {}

    async def _subscribe(hass, topic, callback):
        handlers[topic] = callback
        return MagicMock()

    mock_mqtt.async_subscribe = _subscribe
    mock_mqtt.async_publish = AsyncMock()
    return handlers


def _msg(topic: str, payload: Any) -> MagicMock:
    msg = MagicMock()
    msg.topic = topic
    msg.payload = json.dumps(payload)
    return msg


def _bridge_devices(name: str = "trv1", schedule: bool = True) -> list[dict]:
    """Minimal zigbee2mqtt/bridge/devices payload."""
    exposes: list[dict] = [
        {
            "type": "numeric",
            "name": "local_temperature",
            "property": "local_temperature",
        }
    ]
    if schedule:
        exposes += [
            {"type": "text", "name": key, "property": key, "access": 7}
            for key in _Z2M_SCHEDULE_KEYS
        ]
    return [
        {"friendly_name": "Coordinator", "type": "Coordinator", "definition": None},
        {
            "friendly_name": name,
            "definition": {"model": "014G2461", "exposes": exposes},
        },
    ]


def _published(mock_mqtt) -> list[tuple[str, dict]]:
    return [
        (c.args[1], json.loads(c.args[2]))
        for c in mock_mqtt.async_publish.call_args_list
    ]


async def _wait_for_read(backend: Z2MBackend, key: str) -> None:
    """Yield until async_get_weekly_schedule has registered its waiters."""
    for _ in range(100):
        if backend._schedule_waiters.get(("trv1", key)):
            return
        await asyncio.sleep(0)
    raise AssertionError(f"read of {key} never started")


# ── State Parsing ─────────────────────────────────────────────────────


class TestParseState:
    """Tests for _parse_trv_state."""

    def test_full_payload(self):
        payload = {
            Z2M_ATTR_LOCAL_TEMPERATURE: 21.5,
            Z2M_ATTR_OCCUPIED_HEATING_SETPOINT: 22.0,
            Z2M_ATTR_PI_HEATING_DEMAND: 50,
            Z2M_ATTR_LOAD_ESTIMATE: 100,
            Z2M_ATTR_WINDOW_OPEN_DETECTION: 0,
        }
        state = _parse_trv_state("living_trv", payload)
        assert state.entity_id == "living_trv"
        assert state.local_temperature == 21.5
        assert state.occupied_heating_setpoint == 22.0
        assert state.pi_heating_demand == 50
        assert state.load_estimate == 100
        assert state.window_open_detection == 0

    def test_minimal_payload(self):
        payload = {Z2M_ATTR_LOCAL_TEMPERATURE: 20.0}
        state = _parse_trv_state("trv1", payload)
        assert state.local_temperature == 20.0
        assert state.occupied_heating_setpoint is None
        assert state.pi_heating_demand is None

    def test_empty_payload(self):
        state = _parse_trv_state("trv1", {})
        assert state.entity_id == "trv1"
        assert state.local_temperature is None

    def test_raw_preserved(self):
        payload = {"custom_field": 123, Z2M_ATTR_LOCAL_TEMPERATURE: 19.0}
        state = _parse_trv_state("trv1", payload)
        assert state.raw == payload
        assert state.raw["custom_field"] == 123


# ── Z2M String Value Conversion ──────────────────────────────────────


class TestZ2MStringConversions:
    """Tests for Z2M enum string → numeric conversion.

    Z2M's converters translate raw ZCL enum values into human-readable
    strings.  These tests verify the parser normalises them correctly.
    """

    # ── window_open_internal ──────────────────────────────────────────

    def test_window_open_string_closed(self):
        assert _parse_window_open("closed") == 1

    def test_window_open_string_open(self):
        assert _parse_window_open("open") == 3

    def test_window_open_string_hold(self):
        assert _parse_window_open("hold") == 2

    def test_window_open_string_quarantine(self):
        assert _parse_window_open("quarantine") == 0

    def test_window_open_string_external_open(self):
        assert _parse_window_open("external_open") == 4

    def test_window_open_int_passthrough(self):
        assert _parse_window_open(3) == 3

    def test_window_open_none(self):
        assert _parse_window_open(None) is None

    def test_window_open_unknown_string(self):
        assert _parse_window_open("something_else") is None

    def test_window_open_numeric_string(self):
        assert _parse_window_open("3") == 3

    # ── setpoint_change_source ────────────────────────────────────────

    def test_setpoint_source_manual(self):
        assert _parse_setpoint_change_source("manual") == 0

    def test_setpoint_source_schedule(self):
        assert _parse_setpoint_change_source("schedule") == 1

    def test_setpoint_source_externally(self):
        assert _parse_setpoint_change_source("externally") == 2

    def test_setpoint_source_int_passthrough(self):
        assert _parse_setpoint_change_source(0) == 0

    def test_setpoint_source_none(self):
        assert _parse_setpoint_change_source(None) is None

    def test_setpoint_source_unknown_string(self):
        assert _parse_setpoint_change_source("unknown") is None

    # ── _parse_bool ───────────────────────────────────────────────────

    def test_bool_true(self):
        assert _parse_bool(True) is True

    def test_bool_false(self):
        assert _parse_bool(False) is False

    def test_bool_none(self):
        assert _parse_bool(None) is None

    def test_bool_int_1(self):
        assert _parse_bool(1) is True

    def test_bool_int_0(self):
        assert _parse_bool(0) is False

    def test_bool_string_true(self):
        assert _parse_bool("true") is True

    def test_bool_string_false(self):
        assert _parse_bool("false") is False

    def test_bool_unexpected_string(self):
        """Unexpected strings like Z2M's 'No Heat Available' → False."""
        assert _parse_bool("No Heat Available") is False

    # ── Full payload with real Z2M string values ──────────────────────

    def test_real_z2m_payload(self):
        """Parse a real Z2M payload with string enum values."""
        payload = {
            "local_temperature": 21.56,
            "occupied_heating_setpoint": 23,
            "pi_heating_demand": 99,
            "position": 30,
            "load_estimate": 842,
            "load_balancing_enable": True,
            "heat_available": True,
            "heat_required": True,
            "preheat_status": False,
            "radiator_covered": False,
            "window_open_internal": "closed",
            "window_open_external": False,
            "setpoint_change_source": "externally",
        }
        state = _parse_trv_state("living_room_trv", payload)
        assert state.local_temperature == 21.56
        assert state.occupied_heating_setpoint == 23
        assert state.pi_heating_demand == 99
        assert state.window_open_detection == 1  # "closed" → 1
        assert state.setpoint_change_source == 2  # "externally" → 2
        assert state.heat_available is True
        assert state.heat_required is True
        assert state.preheat_status is False
        assert state.external_window_open is False
        assert state.radiator_covered is False

    def test_real_z2m_payload_window_open(self):
        """Parse a Z2M payload with window open detected."""
        payload = {
            "window_open_internal": "open",
            "setpoint_change_source": "manual",
            "heat_available": False,
        }
        state = _parse_trv_state("trv1", payload)
        assert state.window_open_detection == 3  # "open" → 3
        assert state.setpoint_change_source == 0  # "manual" → 0
        assert state.heat_available is False


# ── Lifecycle ─────────────────────────────────────────────────────────


class TestZ2MLifecycle:
    """Tests for Z2M backend setup and teardown."""

    @pytest.fixture
    def backend(self, hass):
        return Z2MBackend(hass, base_topic="zigbee2mqtt")

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_setup(self, mock_mqtt, backend):
        """Setup subscribes to bridge events and bridge devices."""
        mock_mqtt.async_subscribe = AsyncMock(return_value=MagicMock())
        await backend.async_setup()
        topics = [c.args[1] for c in mock_mqtt.async_subscribe.call_args_list]
        assert topics == ["zigbee2mqtt/bridge/event", "zigbee2mqtt/bridge/devices"]

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_teardown_clears_state(self, mock_mqtt, backend):
        """Teardown clears all cached state."""
        mock_mqtt.async_subscribe = AsyncMock(return_value=MagicMock())
        await backend.async_setup()
        backend._trv_states["trv1"] = TRVState(entity_id="trv1")
        await backend.async_teardown()
        assert len(backend._trv_states) == 0
        assert len(backend._subscriptions) == 0

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_teardown_twice_is_safe(self, mock_mqtt, backend):
        mock_mqtt.async_subscribe = AsyncMock(return_value=MagicMock())
        await backend.async_setup()
        await backend.async_teardown()
        await backend.async_teardown()
        assert backend._bridge_devices_unsub is None

    async def test_base_topic_stripping(self, hass):
        """Trailing slash is stripped from base topic."""
        b = Z2MBackend(hass, base_topic="zigbee2mqtt/")
        assert b._base_topic == "zigbee2mqtt"


# ── Subscriptions ─────────────────────────────────────────────────────


class TestZ2MSubscriptions:
    """Tests for MQTT subscription management."""

    @pytest.fixture
    def backend(self, hass):
        return Z2MBackend(hass, base_topic="zigbee2mqtt")

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_subscribe_trv(self, mock_mqtt, backend):
        mock_unsub = MagicMock()
        mock_mqtt.async_subscribe = AsyncMock(return_value=mock_unsub)
        mock_mqtt.async_publish = AsyncMock()

        await backend.async_subscribe_trv("living_trv")

        mock_mqtt.async_subscribe.assert_called_once()
        call_args = mock_mqtt.async_subscribe.call_args
        assert call_args[0][1] == "zigbee2mqtt/living_trv"  # topic
        assert "living_trv" in backend._subscriptions

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_subscribe_duplicate_ignored(self, mock_mqtt, backend):
        mock_unsub = MagicMock()
        mock_mqtt.async_subscribe = AsyncMock(return_value=mock_unsub)
        mock_mqtt.async_publish = AsyncMock()

        await backend.async_subscribe_trv("trv1")
        await backend.async_subscribe_trv("trv1")

        # Only subscribed once
        assert mock_mqtt.async_subscribe.call_count == 1

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_unsubscribe_trv(self, mock_mqtt, backend):
        mock_unsub = MagicMock()
        mock_mqtt.async_subscribe = AsyncMock(return_value=mock_unsub)
        mock_mqtt.async_publish = AsyncMock()

        await backend.async_subscribe_trv("trv1")
        await backend.async_unsubscribe_trv("trv1")

        mock_unsub.assert_called_once()
        assert "trv1" not in backend._subscriptions

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_unsubscribe_nonexistent(self, mock_mqtt, backend):
        """Unsubscribing a non-subscribed TRV does not raise."""
        await backend.async_unsubscribe_trv("nonexistent")

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_get_trv_state_none(self, mock_mqtt, backend):
        """Returns None for unknown TRV."""
        assert await backend.async_get_trv_state("unknown") is None

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_subscribe_sends_get_request(self, mock_mqtt, backend):
        """Subscribing also sends a get request to refresh state."""
        mock_mqtt.async_subscribe = AsyncMock(return_value=MagicMock())
        mock_mqtt.async_publish = AsyncMock()

        await backend.async_subscribe_trv("trv1")

        # Should publish a get request
        mock_mqtt.async_publish.assert_called_once()
        call_args = mock_mqtt.async_publish.call_args
        assert call_args[0][1] == "zigbee2mqtt/trv1/get"


# ── MQTT Message Handling ─────────────────────────────────────────────


class TestZ2MMessageHandling:
    """Tests for incoming MQTT message processing."""

    @pytest.fixture
    def backend(self, hass):
        return Z2MBackend(hass, base_topic="zigbee2mqtt")

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_message_updates_state(self, mock_mqtt, backend):
        """Valid MQTT message updates cached TRV state."""
        handler = None

        async def capture_subscribe(hass, topic, callback):
            nonlocal handler
            handler = callback
            return MagicMock()

        mock_mqtt.async_subscribe = capture_subscribe
        mock_mqtt.async_publish = AsyncMock()

        await backend.async_subscribe_trv("trv1")
        assert handler is not None

        # Simulate incoming message
        msg = MagicMock()
        msg.topic = "zigbee2mqtt/trv1"
        msg.payload = json.dumps(
            {
                Z2M_ATTR_LOCAL_TEMPERATURE: 21.5,
                Z2M_ATTR_OCCUPIED_HEATING_SETPOINT: 22.0,
            }
        )
        handler(msg)

        state = backend._trv_states.get("trv1")
        assert state is not None
        assert state.local_temperature == 21.5
        assert state.occupied_heating_setpoint == 22.0

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_invalid_json_ignored(self, mock_mqtt, backend):
        """Invalid JSON messages are ignored without error."""
        handler = None

        async def capture_subscribe(hass, topic, callback):
            nonlocal handler
            handler = callback
            return MagicMock()

        mock_mqtt.async_subscribe = capture_subscribe
        mock_mqtt.async_publish = AsyncMock()

        await backend.async_subscribe_trv("trv1")

        msg = MagicMock()
        msg.topic = "zigbee2mqtt/trv1"
        msg.payload = "not valid json"

        # Should not raise
        handler(msg)  # type: ignore[misc]

        assert "trv1" not in backend._trv_states

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_non_dict_payload_ignored(self, mock_mqtt, backend):
        """Non-dict JSON payloads are ignored."""
        handler = None

        async def capture_subscribe(hass, topic, callback):
            nonlocal handler
            handler = callback
            return MagicMock()

        mock_mqtt.async_subscribe = capture_subscribe
        mock_mqtt.async_publish = AsyncMock()

        await backend.async_subscribe_trv("trv1")

        msg = MagicMock()
        msg.topic = "zigbee2mqtt/trv1"
        msg.payload = json.dumps([1, 2, 3])
        handler(msg)  # type: ignore[misc]

        assert "trv1" not in backend._trv_states

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_state_callback_fired(self, mock_mqtt, backend):
        """State callbacks are fired on valid message."""
        handler = None
        received = []

        async def capture_subscribe(hass, topic, callback):
            nonlocal handler
            handler = callback
            return MagicMock()

        mock_mqtt.async_subscribe = capture_subscribe
        mock_mqtt.async_publish = AsyncMock()

        backend.register_state_callback(lambda tid, s: received.append((tid, s)))
        await backend.async_subscribe_trv("trv1")

        msg = MagicMock()
        msg.topic = "zigbee2mqtt/trv1"
        msg.payload = json.dumps({Z2M_ATTR_LOCAL_TEMPERATURE: 20.0})
        handler(msg)  # type: ignore[misc]

        assert len(received) == 1
        assert received[0][0] == "trv1"
        assert received[0][1].local_temperature == 20.0


# ── Attribute Writes ──────────────────────────────────────────────────


class TestZ2MAttributeWrites:
    """Tests for Z2M attribute write methods."""

    @pytest.fixture
    def backend(self, hass):
        return Z2MBackend(hass, base_topic="zigbee2mqtt")

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_set_external_temperature(self, mock_mqtt, backend):
        mock_mqtt.async_publish = AsyncMock()
        await backend.async_set_external_temperature("trv1", 21.5)
        mock_mqtt.async_publish.assert_called_once()
        call_args = mock_mqtt.async_publish.call_args
        assert call_args[0][1] == "zigbee2mqtt/trv1/set"
        payload = json.loads(call_args[0][2])
        assert payload[Z2M_ATTR_EXTERNAL_MEASURED_ROOM_SENSOR] == 2150

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_set_external_temperature_disabled(self, mock_mqtt, backend):
        mock_mqtt.async_publish = AsyncMock()
        await backend.async_set_external_temperature("trv1", -80.0)
        payload = json.loads(mock_mqtt.async_publish.call_args[0][2])
        assert payload[Z2M_ATTR_EXTERNAL_MEASURED_ROOM_SENSOR] == EXTERNAL_TEMP_DISABLED

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_set_occupied_heating_setpoint(self, mock_mqtt, backend):
        mock_mqtt.async_publish = AsyncMock()
        await backend.async_set_occupied_heating_setpoint("trv1", 22.0)
        payload = json.loads(mock_mqtt.async_publish.call_args[0][2])
        assert payload[Z2M_ATTR_OCCUPIED_HEATING_SETPOINT] == 22.0

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_set_heat_available(self, mock_mqtt, backend):
        mock_mqtt.async_publish = AsyncMock()
        await backend.async_set_heat_available("trv1", True)
        payload = json.loads(mock_mqtt.async_publish.call_args[0][2])
        assert payload[Z2M_ATTR_HEAT_AVAILABLE] is True

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_set_heat_available_false(self, mock_mqtt, backend):
        mock_mqtt.async_publish = AsyncMock()
        await backend.async_set_heat_available("trv1", False)
        payload = json.loads(mock_mqtt.async_publish.call_args[0][2])
        assert payload[Z2M_ATTR_HEAT_AVAILABLE] is False

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_set_load_room_mean(self, mock_mqtt, backend):
        mock_mqtt.async_publish = AsyncMock()
        await backend.async_set_load_room_mean("trv1", 150)
        payload = json.loads(mock_mqtt.async_publish.call_args[0][2])
        assert payload[Z2M_ATTR_LOAD_ROOM_MEAN] == 150

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_set_load_balancing_enable(self, mock_mqtt, backend):
        mock_mqtt.async_publish = AsyncMock()
        await backend.async_set_load_balancing_enable("trv1", True)
        payload = json.loads(mock_mqtt.async_publish.call_args[0][2])
        assert payload[Z2M_ATTR_LOAD_BALANCING_ENABLE] is True

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_set_external_window_open(self, mock_mqtt, backend):
        mock_mqtt.async_publish = AsyncMock()
        await backend.async_set_external_window_open("trv1", True)
        payload = json.loads(mock_mqtt.async_publish.call_args[0][2])
        assert payload[Z2M_ATTR_EXTERNAL_WINDOW_OPEN] is True

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_set_radiator_covered(self, mock_mqtt, backend):
        mock_mqtt.async_publish = AsyncMock()
        await backend.async_set_radiator_covered("trv1", False)
        payload = json.loads(mock_mqtt.async_publish.call_args[0][2])
        assert payload[Z2M_ATTR_RADIATOR_COVERED] is False


# ── Commands ──────────────────────────────────────────────────────────


class TestZ2MCommands:
    """Tests for Z2M command methods."""

    @pytest.fixture
    def backend(self, hass):
        return Z2MBackend(hass, base_topic="zigbee2mqtt")

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_send_setpoint_command(self, mock_mqtt, backend):
        mock_mqtt.async_publish = AsyncMock()
        await backend.async_send_setpoint_command("trv1", 23.0, 0)
        payload = json.loads(mock_mqtt.async_publish.call_args[0][2])
        assert payload[Z2M_ATTR_OCCUPIED_HEATING_SETPOINT] == 23.0

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_send_setpoint_command_type1(self, mock_mqtt, backend):
        """Type 1 (user/aggressive) also writes setpoint in Z2M."""
        mock_mqtt.async_publish = AsyncMock()
        await backend.async_send_setpoint_command("trv1", 24.0, 1)
        payload = json.loads(mock_mqtt.async_publish.call_args[0][2])
        assert payload[Z2M_ATTR_OCCUPIED_HEATING_SETPOINT] == 24.0

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_send_preheat_command(self, mock_mqtt, backend):
        """Preheat command sends correct payload via Z2M."""
        mock_mqtt.async_publish = AsyncMock()
        await backend.async_send_preheat_command("trv1", 1700000000)
        mock_mqtt.async_publish.assert_called_once()
        topic = mock_mqtt.async_publish.call_args[0][1]
        payload = json.loads(mock_mqtt.async_publish.call_args[0][2])
        assert topic == "zigbee2mqtt/trv1/set"
        assert payload == {"preheat_command": {"timestamp": 1700000000}}

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_sync_time_is_noop(self, mock_mqtt, backend):
        """Time sync is a no-op for Z2M (handled natively by Z2M)."""
        mock_mqtt.async_publish = AsyncMock()
        await backend.async_sync_time("trv1")
        mock_mqtt.async_publish.assert_not_called()


# ── Schedule ──────────────────────────────────────────────────────────


class TestZ2MSchedule:
    """Tests for Z2M schedule methods."""

    @pytest.fixture
    def backend(self, hass):
        return Z2MBackend(hass, base_topic="zigbee2mqtt")

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_set_programming_mode_schedule_with_preheat(self, mock_mqtt, backend):
        """Mode 3 maps to Z2M string 'schedule_with_preheat'."""
        mock_mqtt.async_publish = AsyncMock()
        await backend.async_set_programming_mode("trv1", 3)
        payload = json.loads(mock_mqtt.async_publish.call_args[0][2])
        assert payload[Z2M_ATTR_PROGRAMMING_MODE] == "schedule_with_preheat"

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_set_programming_mode_setpoint(self, mock_mqtt, backend):
        """Mode 0 maps to Z2M string 'setpoint'."""
        mock_mqtt.async_publish = AsyncMock()
        await backend.async_set_programming_mode("trv1", 0)
        payload = json.loads(mock_mqtt.async_publish.call_args[0][2])
        assert payload[Z2M_ATTR_PROGRAMMING_MODE] == "setpoint"

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_set_programming_mode_schedule(self, mock_mqtt, backend):
        """Mode 1 maps to Z2M string 'schedule'."""
        mock_mqtt.async_publish = AsyncMock()
        await backend.async_set_programming_mode("trv1", 1)
        payload = json.loads(mock_mqtt.async_publish.call_args[0][2])
        assert payload[Z2M_ATTR_PROGRAMMING_MODE] == "schedule"

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_set_programming_mode_unknown(self, mock_mqtt, backend):
        """Unknown mode value is skipped with no MQTT publish."""
        mock_mqtt.async_publish = AsyncMock()
        await backend.async_set_programming_mode("trv1", 99)
        mock_mqtt.async_publish.assert_not_called()

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_read_sw_error_code(self, mock_mqtt, backend):
        """sw_error_code read requests attribute and returns cached string."""
        mock_mqtt.async_publish = AsyncMock()
        # Pre-populate cached state with system_status_code (string from upstream converter)
        backend._trv_states["trv1"] = TRVState(
            entity_id="trv1",
            raw={"system_status_code": "invalid_clock_information"},
        )
        result = await backend.async_read_sw_error_code("trv1")
        assert result == "invalid_clock_information"
        # Verify it published a get request
        topic = mock_mqtt.async_publish.call_args[0][1]
        payload = json.loads(mock_mqtt.async_publish.call_args[0][2])
        assert topic == "zigbee2mqtt/trv1/get"
        assert payload == {"system_status_code": ""}

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_read_sw_error_code_no_cached_state(self, mock_mqtt, backend):
        """sw_error_code returns None when no cached state exists."""
        mock_mqtt.async_publish = AsyncMock()
        result = await backend.async_read_sw_error_code("trv1")
        assert result is None


# ── Per-day schedule ──────────────────────────────────────────────────


class TestZ2MScheduleFormat:
    """Pure helpers for the schedule_<day> string format."""

    def test_dow_to_key(self):
        assert [_dow_to_key(m) for m in SCHEDULE_DOW_ALL] == list(_Z2M_SCHEDULE_KEYS)
        assert _dow_to_key(0x01) == "schedule_sunday"
        assert _dow_to_key(0x02) == "schedule_monday"
        assert _dow_to_key(0x40) == "schedule_saturday"

    @pytest.mark.parametrize("mask", [0x00, 0x03, 0x7F, 0x80])
    def test_dow_to_key_rejects_non_single_day(self, mask):
        with pytest.raises(ValueError):
            _dow_to_key(mask)

    def test_format(self):
        assert _format_z2m_day([(360, 2100), (1320, 1750)]) == "06:00/21 22:00/17.5"
        assert _format_z2m_day([(0, 500)]) == "00:00/5"
        assert _format_z2m_day([]) == ""

    def test_parse(self):
        assert _parse_z2m_day("06:00/21 22:00/17.5") == [(360, 2100), (1320, 1750)]
        assert _parse_z2m_day("6:05/21") == [(365, 2100)]
        assert _parse_z2m_day("  06:00/21  ") == [(360, 2100)]
        assert _parse_z2m_day("") == []

    @pytest.mark.parametrize("value", ["06:00", "6/21", "06:00/abc", "06:00/-5", "x"])
    def test_parse_malformed(self, value):
        assert _parse_z2m_day(value) is None

    def test_round_trip(self):
        transitions = [(0, 500), (450, 2050), (1439, 1700)]
        assert _parse_z2m_day(_format_z2m_day(transitions)) == transitions


class TestZ2MPerDaySchedule:
    """schedule_<day> writes, read-back, support detection, repair issue."""

    @pytest.fixture
    async def z2m(self, hass):
        """Set-up backend with 'trv1' subscribed; yields (backend, mqtt, handlers)."""
        with patch(f"{Z2M_MODULE}.mqtt") as mock_mqtt:
            handlers = _capture_mqtt(mock_mqtt)
            backend = Z2MBackend(hass, base_topic="zigbee2mqtt")
            await backend.async_setup()
            await backend.async_subscribe_trv("trv1")
            mock_mqtt.async_publish.reset_mock()  # drop the subscribe-time get
            yield backend, mock_mqtt, handlers
            await backend.async_teardown()

    @staticmethod
    def _issue(hass):
        return ir.async_get(hass).async_get_issue(
            DOMAIN, "z2m_schedule_unsupported_trv1"
        )

    # ── support detection ──

    async def test_unknown_support_allows_write(self, z2m):
        """Before bridge/device arrives, writes go out (Z2M rejects if unknown)"""
        backend, mock_mqtt, _ = z2m
        assert backend._schedule_supported("trv1") is None
        await backend.async_set_weekly_schedule("trv1", 0x02, 1, 0x01, [(360, 2100)])
        assert mock_mqtt.async_publish.call_count == 1

    async def test_supported_device(self, hass, z2m):
        backend, _, handlers = z2m
        handlers[BRIDGE_DEVICES](_msg(BRIDGE_DEVICES, _bridge_devices()))
        assert backend._schedule_supported("trv1") is True
        assert self._issue(hass) is None

    async def test_unsupported_device_raises_and_creates_issue(self, hass, z2m):
        backend, mock_mqtt, handlers = z2m
        handlers[BRIDGE_DEVICES](_msg(BRIDGE_DEVICES, _bridge_devices(schedule=False)))

        issue = self._issue(hass)
        assert issue is not None
        assert issue.translation_key == "z2m_schedule_unsupported"
        assert issue.translation_placeholders == {"name": "trv1"}

        with pytest.raises(ScheduleNotSupportedError):
            await backend.async_set_weekly_schedule(
                "trv1", 0x02, 1, 0x01, [(320, 2100)]
            )
        mock_mqtt.async_publish.assert_not_called()

    async def test_issue_removed_after_z2m_update(self, hass, z2m):
        _, _, handlers = z2m
        handlers[BRIDGE_DEVICES](_msg(BRIDGE_DEVICES, _bridge_devices(schedule=False)))
        assert self._issue(hass) is not None
        handlers[BRIDGE_DEVICES](_msg(BRIDGE_DEVICES, _bridge_devices(schedule=True)))
        assert self._issue(hass) is None

    async def test_unsupported_warning_logged_once(self, z2m, caplog):
        _, _, handlers = z2m
        for _ in range(3):
            handlers[BRIDGE_DEVICES](
                _msg(BRIDGE_DEVICES, _bridge_devices(schedule=False))
            )
        assert caplog.text.count("does not expose schedule_<day>") == 1

    async def test_unsubscribe_removes_issue(self, hass, z2m):
        backend, _, handlers = z2m
        handlers[BRIDGE_DEVICES](_msg(BRIDGE_DEVICES, _bridge_devices(schedule=False)))
        await backend.async_unsubscribe_trv("trv1")
        assert self._issue(hass) is None

    async def test_other_devices_and_garbage_ignored(self, hass, z2m):
        backend, _, handlers = z2m
        handlers[BRIDGE_DEVICES](_msg(BRIDGE_DEVICES, _bridge_devices(name="other")))
        handlers[BRIDGE_DEVICES](_msg(BRIDGE_DEVICES, {"not": "a list"}))
        bad = MagicMock()
        bad.payload = "{invalid"
        handlers[BRIDGE_DEVICES](bad)
        assert backend._schedule_supported("trv1") is None
        assert backend._schedule_support["other"] is True

    #  write ──

    async def test_set_publishes_day_key(self, z2m):
        backend, mock_mqtt, _ = z2m
        await backend.async_set_weekly_schedule(
            "trv1",
            day_of_week=0x02,  # Monday
            num_transitions=2,
            mode=0x01,
            transitions=[(0, 2000), (480, 2200)],
        )
        assert _published(mock_mqtt) == [
            ("zigbee2mqtt/trv1/set", {"schedule_monday": "00:00/20 08:00/22"})
        ]

    async def test_set_empty_day_clears_it(self, z2m):
        backend, mock_mqtt, _ = z2m
        await backend.async_set_weekly_schedule("trv1", 0x01, 0, 0x01, [])
        assert _published(mock_mqtt) == [
            ("zigbee2mqtt/trv1/set", {"schedule_sunday": ""})
        ]

    async def test_set_half_degrees(self, z2m):
        backend, mock_mqtt, _ = z2m
        await backend.async_set_weekly_schedule("trv1", 0x40, 1, 0x01, [(390, 2150)])
        assert _published(mock_mqtt) == [
            ("zigbee2mqtt/trv1/set", {"schedule_saturday": "06:30/21.5"})
        ]

    # ── read ──

    async def test_get_resolves_on_fresh_value(self, z2m):
        """A value that difers from the knwon one os the TRV's answer."""
        backend, mock_mqtt, handlers = z2m
        backend._trv_states["trv1"] = TRVState(
            entity_id="trv1", raw={"schedule_monday": "06:00/21"}
        )
        task = asyncio.create_task(backend.async_get_weekly_schedule("trv1", 0x02))
        await _wait_for_read(backend, "schedule_monday")

        handlers[TRV_TOPIC](_msg(TRV_TOPIC, {"schedule_monday": ""}))  # Lost

        assert await task == []
        assert ("zigbee2mqtt/trv1/get", {"schedule_monday": ""}) in _published(
            mock_mqtt
        )
        assert backend._schedule_waiters == {}

    @patch(f"{Z2M_MODULE}._SCHEDULE_READ_TIMEOUT", 0.05)
    async def test_get_ignores_optimistic_echo(self, z2m):
        """Z2M echoes our write; that must not count as the TRV's answer."""
        backend, _, handlers = z2m
        await backend.async_set_weekly_schedule("trv1", 0x02, 1, 0x01, [(360, 2100)])

        task = asyncio.create_task(backend.async_get_weekly_schedule("trv1", 0x02))
        await _wait_for_read(backend, "schedule_monday")
        handlers[TRV_TOPIC](
            _msg(TRV_TOPIC, {"schedule_monday": "06:00/21", "local_temperature": 20})
        )
        assert not task.done()

        # Timeout -> falls back to the known (written) value, not "empty"
        assert await task == [(360, 2100)]

    @patch(f"{Z2M_MODULE}._SCHEDULE_READ_TIMEOUT", 0.05)
    async def test_get_unrelated_message_does_not_resolve(self, z2m):
        backend, _, handlers = z2m
        backend._trv_states["trv1"] = TRVState(
            entity_id="trv1", raw={"schedule_tuesday": "07:00/22"}
        )
        task = asyncio.create_task(backend.async_get_weekly_schedule("trv1", 0x04))
        await _wait_for_read(backend, "schedule_tuesday")
        handlers[TRV_TOPIC](_msg(TRV_TOPIC, {"local_temperature": 20}))
        assert await task == [(420, 2200)]

    @patch(f"{Z2M_MODULE}._SCHEDULE_READ_TIMEOUT", 0.05)
    async def test_get_nothing_known_returns_none(self, z2m):
        backend, _, _ = z2m
        assert await backend.async_get_weekly_schedule("trv1", 0x02) is None
        assert backend._schedule_waiters == {}

    async def test_get_unsupported_returns_none_without_traffic(self, z2m):
        backend, mock_mqtt, handlers = z2m
        handlers[BRIDGE_DEVICES](_msg(BRIDGE_DEVICES, _bridge_devices(schedule=False)))
        assert await backend.async_get_weekly_schedule("trv1", 0x02) is None
        mock_mqtt.async_publish.assert_not_called()

    async def test_get_malformed_answer_returns_none(self, z2m):
        backend, _, handlers = z2m
        task = asyncio.create_task(backend.async_get_weekly_schedule("trv1", 0x02))
        await _wait_for_read(backend, "schedule_monday")
        handlers[TRV_TOPIC](_msg(TRV_TOPIC, {"schedule_monday": "garbage"}))
        assert await task is None

    async def test_teardown_cancels_pending_read(self, z2m):
        backend, _, _ = z2m
        task = asyncio.create_task(backend.async_get_weekly_schedule("trv1", 0x02))
        await _wait_for_read(backend, "schedule_monday")
        await backend.async_teardown()
        with pytest.raises(asyncio.CancelledError):
            await task

    # ── clear ──

    async def test_clear_writes_all_days_empty(self, z2m):
        backend, mock_mqtt, _ = z2m
        await backend.async_clear_weekly_schedule("trv1")
        assert _published(mock_mqtt) == [
            ("zigbee2mqtt/trv1/set", {key: ""}) for key in _Z2M_SCHEDULE_KEYS
        ]
        assert all(
            backend._schedule_written[("trv1", key)] == "" for key in _Z2M_SCHEDULE_KEYS
        )

    async def test_clear_unsupported_uses_legacy_key(self, z2m):
        backend, mock_mqtt, handlers = z2m
        handlers[BRIDGE_DEVICES](_msg(BRIDGE_DEVICES, _bridge_devices(schedule=False)))
        await backend.async_clear_weekly_schedule("trv1")
        assert _published(mock_mqtt) == [
            ("zigbee2mqtt/trv1/set", {"clear_weekly_schedule": ""})
        ]


# ── Device Announce Callbacks ─────────────────────────────────────────


class TestDeviceAnnounceCallbacks:
    """Tests for _fire_device_announce and announce callback registration."""

    @pytest.fixture
    def backend(self, hass):
        return Z2MBackend(hass, base_topic="zigbee2mqtt")

    def test_announce_callback_fired(self, backend):
        """Registered announce callback is called with the correct trv_id."""
        received = []
        backend.register_announce_callback(lambda tid: received.append(tid))
        backend._fire_device_announce("living_trv")
        assert received == ["living_trv"]

    def test_announce_callback_multiple(self, backend):
        """Multiple announce callbacks are all invoked."""
        received_a = []
        received_b = []
        backend.register_announce_callback(lambda tid: received_a.append(tid))
        backend.register_announce_callback(lambda tid: received_b.append(tid))
        backend._fire_device_announce("trv1")
        assert received_a == ["trv1"]
        assert received_b == ["trv1"]

    def test_announce_callback_unregister(self, backend):
        """Unregistered announce callback is no longer called."""
        received = []
        unregister = backend.register_announce_callback(
            lambda tid: received.append(tid)
        )
        unregister()
        backend._fire_device_announce("trv1")
        assert received == []

    def test_announce_callback_no_callbacks(self, backend):
        """Firing device announce with no callbacks does not raise."""
        backend._fire_device_announce("trv1")


# ── Parser Unexpected Type Edge Cases ─────────────────────────────────


class TestParserUnexpectedTypes:
    """Tests for parser functions receiving unexpected (non-handled) types."""

    def test_window_open_unexpected_type_list(self):
        assert _parse_window_open([]) is None

    def test_window_open_unexpected_type_dict(self):
        assert _parse_window_open({}) is None

    def test_setpoint_source_unexpected_type_list(self):
        assert _parse_setpoint_change_source([]) is None

    def test_setpoint_source_unexpected_type_dict(self):
        assert _parse_setpoint_change_source({}) is None

    def test_bool_unexpected_type_list(self):
        assert _parse_bool([]) is None

    def test_bool_unexpected_type_dict(self):
        assert _parse_bool({}) is None


# ── UUID-to-Friendly-Name Mapping ────────────────────────────────────


class TestZ2MUuidMapping:
    """Tests for device registry UUID to Z2M friendly name mapping."""

    @pytest.fixture
    def backend(self, hass):
        return Z2MBackend(hass, base_topic="zigbee2mqtt")

    async def test_resolve_trv_identifier_found(self, hass, backend):
        """Resolving a known device UUID returns device.name."""
        from types import MappingProxyType

        from homeassistant import config_entries
        from homeassistant.helpers import device_registry as dr

        entry = config_entries.ConfigEntry(
            data={},
            discovery_keys=MappingProxyType({}),
            domain="mqtt",
            minor_version=1,
            options={},
            source="test",
            subentries_data={},
            title="MQTT",
            unique_id="mqtt_uuid_test",
            version=1,
        )
        entry.hass = hass
        hass.config_entries._entries[entry.entry_id] = entry

        device_reg = dr.async_get(hass)
        device = device_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("mqtt", "zigbee2mqtt_0x001")},
            name="Living Room TRV",
            manufacturer="Danfoss",
            model="Ally thermostat",
        )

        result = await backend.async_resolve_trv_identifier(device.id)
        assert result == "Living Room TRV"

    async def test_resolve_trv_identifier_not_found(self, backend):
        """Resolving an unknown UUID returns None."""
        result = await backend.async_resolve_trv_identifier("nonexistent-uuid")
        assert result is None

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_subscribe_with_uuid_resolves_topic(self, mock_mqtt, hass):
        """Subscribing with a UUID resolves to friendly name for MQTT topic."""
        from types import MappingProxyType

        from homeassistant import config_entries
        from homeassistant.helpers import device_registry as dr

        entry = config_entries.ConfigEntry(
            data={},
            discovery_keys=MappingProxyType({}),
            domain="mqtt",
            minor_version=1,
            options={},
            source="test",
            subentries_data={},
            title="MQTT",
            unique_id="mqtt_uuid_sub_test",
            version=1,
        )
        entry.hass = hass
        hass.config_entries._entries[entry.entry_id] = entry

        device_reg = dr.async_get(hass)
        device = device_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("mqtt", "zigbee2mqtt_0x001")},
            name="Living Room TRV",
            manufacturer="Danfoss",
            model="Ally thermostat",
        )

        backend = Z2MBackend(hass, base_topic="zigbee2mqtt")
        mock_mqtt.async_subscribe = AsyncMock(return_value=MagicMock())
        mock_mqtt.async_publish = AsyncMock()

        await backend.async_subscribe_trv(device.id)

        # MQTT topic should use the friendly name, not the UUID
        call_args = mock_mqtt.async_subscribe.call_args
        assert call_args[0][1] == "zigbee2mqtt/Living Room TRV"

        # Subscription dict should be keyed by UUID
        assert device.id in backend._subscriptions

        # Mapping should be populated
        assert backend._id_to_name[device.id] == "Living Room TRV"
        assert backend._name_to_id["Living Room TRV"] == device.id

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_set_with_uuid_uses_friendly_name_topic(self, mock_mqtt, hass):
        """_async_set translates UUID to friendly name for MQTT topic."""
        from types import MappingProxyType

        from homeassistant import config_entries
        from homeassistant.helpers import device_registry as dr

        entry = config_entries.ConfigEntry(
            data={},
            discovery_keys=MappingProxyType({}),
            domain="mqtt",
            minor_version=1,
            options={},
            source="test",
            subentries_data={},
            title="MQTT",
            unique_id="mqtt_uuid_set_test",
            version=1,
        )
        entry.hass = hass
        hass.config_entries._entries[entry.entry_id] = entry

        device_reg = dr.async_get(hass)
        device = device_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("mqtt", "zigbee2mqtt_0x001")},
            name="Kitchen TRV",
            manufacturer="Danfoss",
            model="Ally thermostat",
        )

        backend = Z2MBackend(hass, base_topic="zigbee2mqtt")
        mock_mqtt.async_subscribe = AsyncMock(return_value=MagicMock())
        mock_mqtt.async_publish = AsyncMock()

        # Subscribe first to populate the mapping
        await backend.async_subscribe_trv(device.id)
        mock_mqtt.async_publish.reset_mock()

        # Now set an attribute using the UUID
        await backend.async_set_heat_available(device.id, True)

        call_args = mock_mqtt.async_publish.call_args
        assert call_args[0][1] == "zigbee2mqtt/Kitchen TRV/set"

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_unsubscribe_cleans_up_mapping(self, mock_mqtt, hass):
        """Unsubscribing cleans up the UUID-to-name mapping."""
        from types import MappingProxyType

        from homeassistant import config_entries
        from homeassistant.helpers import device_registry as dr

        entry = config_entries.ConfigEntry(
            data={},
            discovery_keys=MappingProxyType({}),
            domain="mqtt",
            minor_version=1,
            options={},
            source="test",
            subentries_data={},
            title="MQTT",
            unique_id="mqtt_uuid_unsub_test",
            version=1,
        )
        entry.hass = hass
        hass.config_entries._entries[entry.entry_id] = entry

        device_reg = dr.async_get(hass)
        device = device_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("mqtt", "zigbee2mqtt_0x001")},
            name="Bedroom TRV",
            manufacturer="Danfoss",
            model="Ally thermostat",
        )

        backend = Z2MBackend(hass, base_topic="zigbee2mqtt")
        mock_mqtt.async_subscribe = AsyncMock(return_value=MagicMock())
        mock_mqtt.async_publish = AsyncMock()

        await backend.async_subscribe_trv(device.id)
        assert device.id in backend._id_to_name
        assert "Bedroom TRV" in backend._name_to_id

        await backend.async_unsubscribe_trv(device.id)
        assert device.id not in backend._id_to_name
        assert "Bedroom TRV" not in backend._name_to_id

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_bridge_event_announce_uses_uuid(self, mock_mqtt, hass):
        """Device announce fires callback with UUID, not friendly name."""
        from types import MappingProxyType

        from homeassistant import config_entries
        from homeassistant.helpers import device_registry as dr

        entry = config_entries.ConfigEntry(
            data={},
            discovery_keys=MappingProxyType({}),
            domain="mqtt",
            minor_version=1,
            options={},
            source="test",
            subentries_data={},
            title="MQTT",
            unique_id="mqtt_uuid_announce_test",
            version=1,
        )
        entry.hass = hass
        hass.config_entries._entries[entry.entry_id] = entry

        device_reg = dr.async_get(hass)
        device = device_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("mqtt", "zigbee2mqtt_0x001")},
            name="Hall TRV",
            manufacturer="Danfoss",
            model="Ally thermostat",
        )

        backend = Z2MBackend(hass, base_topic="zigbee2mqtt")

        # Capture bridge event handler
        bridge_handler = None
        trv_handler = None

        async def capture_subscribe(ha, topic, callback):
            nonlocal bridge_handler, trv_handler
            if "bridge/event" in topic:
                bridge_handler = callback
            else:
                trv_handler = callback
            return MagicMock()

        mock_mqtt.async_subscribe = capture_subscribe
        mock_mqtt.async_publish = AsyncMock()

        await backend.async_setup()
        await backend.async_subscribe_trv(device.id)

        # Register announce callback
        announced = []
        backend.register_announce_callback(lambda tid: announced.append(tid))

        # Simulate device announce with friendly name
        msg = MagicMock()
        msg.payload = json.dumps(
            {
                "type": "device_announce",
                "data": {"friendly_name": "Hall TRV"},
            }
        )
        bridge_handler(msg)

        # Should fire with UUID, not friendly name
        assert len(announced) == 1
        assert announced[0] == device.id

    @patch("custom_components.danfoss_ally_gateway.backend.z2m.mqtt")
    async def test_state_callback_fires_with_uuid(self, mock_mqtt, hass):
        """State update callbacks receive UUID as trv_id, not friendly name."""
        from types import MappingProxyType

        from homeassistant import config_entries
        from homeassistant.helpers import device_registry as dr

        entry = config_entries.ConfigEntry(
            data={},
            discovery_keys=MappingProxyType({}),
            domain="mqtt",
            minor_version=1,
            options={},
            source="test",
            subentries_data={},
            title="MQTT",
            unique_id="mqtt_uuid_state_test",
            version=1,
        )
        entry.hass = hass
        hass.config_entries._entries[entry.entry_id] = entry

        device_reg = dr.async_get(hass)
        device = device_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("mqtt", "zigbee2mqtt_0x001")},
            name="Office TRV",
            manufacturer="Danfoss",
            model="Ally thermostat",
        )

        backend = Z2MBackend(hass, base_topic="zigbee2mqtt")

        handler = None

        async def capture_subscribe(ha, topic, callback):
            nonlocal handler
            if "bridge" not in topic:
                handler = callback
            return MagicMock()

        mock_mqtt.async_subscribe = capture_subscribe
        mock_mqtt.async_publish = AsyncMock()

        received = []
        backend.register_state_callback(lambda tid, s: received.append((tid, s)))

        await backend.async_subscribe_trv(device.id)

        # Simulate MQTT message
        msg = MagicMock()
        msg.topic = "zigbee2mqtt/Office TRV"
        msg.payload = json.dumps({Z2M_ATTR_LOCAL_TEMPERATURE: 20.0})
        handler(msg)

        # Callback should receive UUID, not friendly name
        assert len(received) == 1
        assert received[0][0] == device.id
        assert received[0][1].entity_id == device.id
