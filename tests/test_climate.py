"""Tests for the climate entity."""

from __future__ import annotations

from unittest.mock import MagicMock

from conftest import device_info_value, flush_setpoint_writes, report_setpoint
from homeassistant.components.climate.const import (
    PRESET_NONE,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE

from custom_components.danfoss_ally_gateway.climate import (
    DanfossAllyRoomClimate,
    create_room_entities,
)
from custom_components.danfoss_ally_gateway.const import (
    DOMAIN,
    SCHEDULE_MODE_MANUAL,
    SCHEDULE_MODE_SCHEDULE,
    SCHEDULE_MODE_SCHEDULE_PREHEAT,
    SETPOINT_SOURCE_MANUAL,
)


class TestClimateEntityCreation:
    """Tests for climate entity creation."""

    def test_create_room_entities(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        entities = create_room_entities(coord, "entry1", "sub1")
        assert len(entities) == 1
        assert isinstance(entities[0], DanfossAllyRoomClimate)

    def test_unique_id(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        assert entity.unique_id == f"{DOMAIN}_entry1_sub1_climate"

    def test_name(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        assert entity.translation_key == "room"
        assert entity._attr_translation_placeholders == {"room_name": "Living Room"}

    def test_device_info(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        assert entity.device_info is not None
        assert (DOMAIN, "entry1_sub1") in device_info_value(
            entity.device_info, "identifiers"
        )

    def test_subentry_id_stored(self, hass, mock_backend, subentry_data):
        """Entity stores subentry_id for internal use."""
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        assert entity._subentry_id == "sub1"


class TestClimateEntityState:
    """Tests for climate entity state and actions."""

    def test_hvac_mode(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        assert entity.hvac_mode == HVACMode.HEAT

    def test_hvac_action_idle(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        assert entity.hvac_action == HVACAction.IDLE

    def test_hvac_action_heating(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        coord.state.max_pi_heating_demand = 50
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        assert entity.hvac_action == HVACAction.HEATING

    def test_available_false_initially(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        assert entity.available is False

    def test_available_true_when_trv_reports(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        coord.state.available = True
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        assert entity.available is True

    def test_extra_state_attributes(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        coord.state.max_pi_heating_demand = 40
        coord.state.heat_required = True
        coord.state.heat_available = True
        coord.state.load_room_mean = 150
        entity = create_room_entities(coord, "entry1", "sub1")[0]

        attrs = entity.extra_state_attributes
        assert attrs["pi_heating_demand"] == 40
        assert attrs["heat_required"] is True
        assert attrs["heat_available"] is True
        assert attrs["load_room_mean"] == 150
        assert attrs["trv_count"] == 2

    def test_current_humidity_none_by_default(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        assert entity.current_humidity is None

    def test_current_humidity_initial(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        coord.state.current_humidity = 47.0
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        assert entity.current_humidity == 47.0

    def test_current_humidity_follows_coordinator_update(
        self, hass, mock_backend, subentry_data
    ):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        entity.async_write_ha_state = MagicMock()

        coord.state.current_humidity = 52.5
        entity._handle_coordinator_update(coord.state)

        assert entity._attr_current_humidity == 52.5
        entity.async_write_ha_state.assert_called_once()

    async def test_set_temperature(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()
        entity = create_room_entities(coord, "entry1", "sub1")[0]

        await entity.async_set_temperature(**{ATTR_TEMPERATURE: 23.0})
        await flush_setpoint_writes(hass)

        assert mock_backend.async_set_occupied_heating_setpoint.call_count == 2
        await coord.async_teardown()

    async def test_set_temperature_none_ignored(
        self, hass, mock_backend, subentry_data
    ):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()
        entity = create_room_entities(coord, "entry1", "sub1")[0]

        await entity.async_set_temperature()  # No ATTR_TEMPERATURE

        mock_backend.async_set_occupied_heating_setpoint.assert_not_called()
        await coord.async_teardown()

    def test_temperature_limits(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        assert entity.min_temp == 5.0
        assert entity.max_temp == 35.0
        assert entity.target_temperature_step == 0.5


async def _setup_entity(make_room, monkeypatch, subentry_data, initial=20.0):
    coord, _ = await make_room(subentry_data, initial)
    entity = create_room_entities(coord, "entry1", "sub1")[0]
    written: list[float | None] = []
    monkeypatch.setattr(
        entity,
        "async_write_ha_state",
        MagicMock(side_effect=lambda: written.append(entity.native_target_temperature)),
    )
    await entity.async_added_to_hass()
    return coord, entity, written


class TestClimateSetpointStability:
    """The entity's target temperature must never jump back (frontend view)."""

    async def test_set_temperature_written_immediately(
        self, hass, mock_backend, subentry_data, make_room, monkeypatch
    ):
        coord, entity, written = await _setup_entity(
            make_room, monkeypatch, subentry_data
        )
        await entity.async_set_temperature(**{ATTR_TEMPERATURE: 22.0})
        assert written == [22.0]  # before any TRV write
        mock_backend.async_set_occupied_heating_setpoint.assert_not_called()
        await entity.async_will_remove_from_hass()

    async def test_rapid_changes_with_replays_never_jump_back(
        self, hass, mock_backend, subentry_data, make_room, monkeypatch
    ):
        coord, entity, written = await _setup_entity(
            make_room, monkeypatch, subentry_data, initial=22.5
        )
        taps = [19.5, 18.5, 17.0, 21.5, 20.0, 23.5]
        for v in taps:
            await entity.async_set_temperature(**{ATTR_TEMPERATURE: v})
        await flush_setpoint_writes(hass)

        for trv in ("trv_1", "trv_2"):
            for v in (23.5, 22.5, 19.5, 23.5, 19.5):  # confirm + stale replays
                report_setpoint(mock_backend, trv, v)
                await hass.async_block_till_done()

        assert written[: len(taps)] == taps
        assert all(t == 23.5 for t in written[len(taps) :])
        assert entity.native_target_temperature == 23.5
        await entity.async_will_remove_from_hass()

    async def test_manual_dial_shown_once(
        self, hass, mock_backend, subentry_data, make_room, monkeypatch
    ):
        coord, entity, written = await _setup_entity(
            make_room, monkeypatch, subentry_data
        )
        report_setpoint(mock_backend, "trv_2", 22.0, SETPOINT_SOURCE_MANUAL)
        await hass.async_block_till_done()
        report_setpoint(mock_backend, "trv_1", 20.0)  # forward not yet applied
        await hass.async_block_till_done()

        assert 20.0 not in written
        assert entity.native_target_temperature == 22.0
        await entity.async_will_remove_from_hass()


class TestClimatePresetMode:
    """Tests for climate entity preset mode."""

    def test_supported_features_include_preset(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        assert entity.supported_features & ClimateEntityFeature.PRESET_MODE

    def test_preset_modes_list(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        assert entity.preset_modes == [PRESET_NONE, "schedule", "schedule_with_preheat"]

    def test_preset_mode_default_none(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        assert entity.preset_mode == PRESET_NONE

    def test_preset_mode_schedule(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        coord._schedule._mode = SCHEDULE_MODE_SCHEDULE
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        assert entity.preset_mode == "schedule"

    def test_preset_mode_schedule_with_preheat(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        coord._schedule._mode = SCHEDULE_MODE_SCHEDULE_PREHEAT
        entity = create_room_entities(coord, "entry1", "sub1")[0]
        assert entity.preset_mode == "schedule_with_preheat"

    async def test_set_preset_mode_schedule(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()
        entity = create_room_entities(coord, "entry1", "sub1")[0]

        await entity.async_set_preset_mode("schedule")
        assert coord.schedule_mode == SCHEDULE_MODE_SCHEDULE
        await coord.async_teardown()

    async def test_set_preset_mode_none(self, hass, mock_backend, subentry_data):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()
        entity = create_room_entities(coord, "entry1", "sub1")[0]

        await entity.async_set_preset_mode(PRESET_NONE)
        assert coord.schedule_mode == SCHEDULE_MODE_MANUAL
        await coord.async_teardown()

    async def test_set_preset_mode_schedule_with_preheat(
        self, hass, mock_backend, subentry_data
    ):
        from custom_components.danfoss_ally_gateway.coordinator import RoomCoordinator

        coord = RoomCoordinator(hass, mock_backend, subentry_data)
        await coord.async_setup()
        entity = create_room_entities(coord, "entry1", "sub1")[0]

        await entity.async_set_preset_mode("schedule_with_preheat")
        assert coord.schedule_mode == SCHEDULE_MODE_SCHEDULE_PREHEAT
        await coord.async_teardown()
