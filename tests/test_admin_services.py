"""Every Bermuda service refuses a signed-in user who is not an administrator."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bermuda.const import DOMAIN

CALLS = {
    "track_devices": {},
    "list_device_candidates": {},
    "add_findmy_accessory": {"accessory_json": "{}"},
    "remove_findmy_accessory": {"address": "aa:bb:cc:dd:ee:ff"},
    "set_options": {"options": {}},
    "bind_tile": {"tile_id": "tile_x", "tile_uid": "00"},
    "bind_tile_address": {"tile_id": "tile_x", "address": "aa:bb:cc:dd:ee:ff"},
    "dump_devices": {},
    "reload_code": {},
}


async def test_every_service_is_registered(hass: HomeAssistant, setup_bermuda_entry: MockConfigEntry):
    assert set(hass.services.async_services_for_domain(DOMAIN)) == set(CALLS)


@pytest.mark.parametrize("service", sorted(set(CALLS) - {"reload_code"}))
async def test_non_admin_user_is_refused(
    hass: HomeAssistant, setup_bermuda_entry: MockConfigEntry, hass_read_only_user, service: str
):
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            service,
            CALLS[service],
            blocking=True,
            return_response=True,
            context=Context(user_id=hass_read_only_user.id),
        )


async def test_admin_and_automation_calls_still_work(
    hass: HomeAssistant, setup_bermuda_entry: MockConfigEntry, hass_admin_user
):
    for context in (Context(user_id=hass_admin_user.id), Context()):
        result = await hass.services.async_call(
            DOMAIN, "list_device_candidates", {}, blocking=True, return_response=True, context=context
        )
        assert isinstance(result, dict)


async def test_reload_code_is_admin_only(
    hass: HomeAssistant, setup_bermuda_entry: MockConfigEntry, hass_read_only_user
):
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "reload_code", {}, blocking=True, context=Context(user_id=hass_read_only_user.id)
        )


async def test_actions_stay_registered_and_refuse_while_unloaded(
    hass: HomeAssistant, setup_bermuda_entry: MockConfigEntry
):
    # Registered in async_setup: an unloaded entry leaves them in place, failing with a clear error.
    assert await hass.config_entries.async_unload(setup_bermuda_entry.entry_id)
    assert set(hass.services.async_services_for_domain(DOMAIN)) == set(CALLS)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "list_device_candidates", {}, blocking=True, return_response=True)
    assert err.value.translation_key == "not_loaded"


async def test_actions_exist_with_no_entry(hass: HomeAssistant):
    # async_setup registers them before any entry exists.
    assert await async_setup_component(hass, DOMAIN, {})
    assert set(hass.services.async_services_for_domain(DOMAIN)) == set(CALLS)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "set_options", {"options": {}}, blocking=True, return_response=True)
    assert err.value.translation_key == "not_loaded"
    assert "not loaded" in str(err.value)


async def test_failed_platform_unload_still_stops_the_writers(
    hass: HomeAssistant, setup_bermuda_entry: MockConfigEntry
):
    coordinator = setup_bermuda_entry.runtime_data.coordinator
    with (
        patch.object(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=False)),
        patch.object(coordinator, "async_flush_findmy_alignment", AsyncMock(side_effect=RuntimeError)),
        patch.object(coordinator, "async_shutdown_background_writers", AsyncMock()) as shutdown,
    ):
        assert not await hass.config_entries.async_unload(setup_bermuda_entry.entry_id)
    shutdown.assert_awaited_once()
    assert setup_bermuda_entry.state is ConfigEntryState.FAILED_UNLOAD
