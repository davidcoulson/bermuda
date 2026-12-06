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


@pytest.mark.parametrize(
    ("platforms", "flush"),
    [
        (AsyncMock(return_value=False), AsyncMock()),
        (AsyncMock(side_effect=RuntimeError), AsyncMock()),
        (AsyncMock(return_value=True), AsyncMock(side_effect=RuntimeError)),
    ],
    ids=["platforms-refuse", "platforms-raise", "flush-raises"],
)
async def test_failed_unload_still_stops_the_writers(
    hass: HomeAssistant, setup_bermuda_entry: MockConfigEntry, platforms, flush
):
    coordinator = setup_bermuda_entry.runtime_data.coordinator
    with (
        patch.object(hass.config_entries, "async_unload_platforms", platforms),
        patch.object(coordinator, "async_flush_findmy_alignment", flush),
        patch.object(coordinator, "async_shutdown_background_writers", AsyncMock()) as shutdown,
    ):
        assert not await hass.config_entries.async_unload(setup_bermuda_entry.entry_id)
    shutdown.assert_awaited_once()
    assert setup_bermuda_entry.state is ConfigEntryState.FAILED_UNLOAD


async def test_unload_reports_the_platform_result(hass: HomeAssistant, setup_bermuda_entry: MockConfigEntry):
    # Cleanup succeeding must not turn a refused platform unload into success.
    from custom_components.bermuda import async_unload_entry  # noqa: PLC0415

    with patch.object(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=False)):
        assert await async_unload_entry(hass, setup_bermuda_entry) is False


async def test_api_writes_refuse_an_entry_that_is_not_loaded(hass: HomeAssistant, setup_bermuda_entry: MockConfigEntry):
    from custom_components.bermuda import api  # noqa: PLC0415

    setup_bermuda_entry._async_set_state(hass, ConfigEntryState.FAILED_UNLOAD, None)  # noqa: SLF001
    assert await api.async_set_options(hass, {}) is None
    assert api.async_get_options(hass) is not None  # reads still answer
