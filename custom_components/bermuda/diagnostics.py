"""Diagnostics support for WLED."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, ServiceCall

from .bermuda_tile import tile_capture
from .const import DOMAIN

if TYPE_CHECKING:
    from . import BermudaConfigEntry
    from .coordinator import BermudaDataUpdateCoordinator


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: BermudaConfigEntry) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator: BermudaDataUpdateCoordinator = entry.runtime_data.coordinator

    # We can call this with our own config_entry because the diags step doesn't
    # actually use it.

    bt_diags = await coordinator._manager.async_diagnostics()  # noqa

    # Param structure for service call
    call = ServiceCall(hass, DOMAIN, "dump_devices", {"redact": True})

    data: dict[str, Any] = {
        "active_devices": f"{coordinator.count_active_devices()}/{len(coordinator.devices)}",
        "active_scanners": f"{coordinator.count_active_scanners()}/{len(coordinator.scanner_list)}",
        "irk_manager": coordinator.redact_data(coordinator.irk_manager.async_diagnostics_no_redactions()),
        "findmy_manager": coordinator.redact_data(coordinator.findmy_manager.async_diagnostics_no_redactions()),
        "devices": await coordinator.service_dump_devices(call),
        # Tile trackers: bindings and the raw capture (address class, RSSI
        # and payload history per scanner) that the rotation heuristic is
        # designed from. Addresses are redacted like every other MAC.
        "tiles": coordinator.redact_data(
            {"manager": coordinator.tile_manager.diagnostics(), "capture": tile_capture(coordinator)}
        ),
        "bt_manager": coordinator.redact_data(bt_diags),
    }
    if coordinator.packet_listener is not None:  # off: diagnostics as before
        data["packet_listener"] = coordinator.packet_listener.diagnostics()
    return data
