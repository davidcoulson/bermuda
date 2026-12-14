"""
Custom integration to integrate Bermuda BLE Trilateration with Home Assistant.

For more details about this integration, please refer to
https://github.com/agittins/bermuda
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import ServiceCall, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import restore_state
from homeassistant.helpers.entity_registry import async_migrate_entries
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.storage import Store
from homeassistant.loader import BASE_PRELOAD_PLATFORMS

from .const import (
    _LOGGER,
    CONF_DEVICES,
    CONF_SCANNER_RADII,
    DOMAIN,
    FINDMY_STORAGE_KEY,
    FINDMY_STORAGE_VERSION,
    PLATFORMS,
    STARTUP_MESSAGE,
    TILE_STORAGE_KEY,
    TILE_STORAGE_VERSION,
)
from .coordinator import BermudaDataUpdateCoordinator, async_register_services
from .util import mac_math_offset, mac_norm

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceEntry
    from homeassistant.helpers.typing import ConfigType

type BermudaConfigEntry = ConfigEntry[BermudaData]


@dataclass
class BermudaData:
    """Holds global data for Bermuda."""

    coordinator: BermudaDataUpdateCoordinator


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _import_code(package: str) -> None:
    """
    Import the new code in the import executor, not the event loop.

    After an unload HA still lists "<domain>.<platform>" as loaded, so it
    would import the new modules in the event loop (and warn about it);
    once they are in sys.modules its own import is a cache hit.
    """
    module = importlib.import_module(package)
    # The new module's list, plus what HA preloads with a package (diagnostics, ...).
    for name in (*module.PLATFORMS, *BASE_PRELOAD_PLATFORMS):
        if importlib.util.find_spec(f"{package}.{name}") is not None:
            importlib.import_module(f"{package}.{name}")


def _forget_code(hass: HomeAssistant, package: str, domain: str) -> None:
    """
    Drop a package's modules so the next setup imports them from disk again.

    Home Assistant keeps its own copy of each imported integration module
    (loader.py: hass.data["components"], keyed "<domain>" and
    "<domain>.<platform>") next to Python's sys.modules; both have to go.
    """
    for cache, root in (
        (sys.modules, package),
        (hass.data.get("components", {}), domain),
        (hass.data.get("missing_platforms", {}), domain),
    ):
        for name in [n for n in cache if n == root or n.startswith(root + ".")]:
            del cache[name]
    importlib.invalidate_caches()  # or a file added since the last import may not be found


def _register_reload_code(hass: HomeAssistant) -> None:
    """Dev: bermuda.reload_code loads the Python files from disk without a restart."""

    async def _reload_code(call: ServiceCall) -> None:
        # A second call during the first one's awaits would evict the caches again and race the setup.
        if hass.data.get("bermuda_reloading"):
            busy = HomeAssistantError(f"{DOMAIN} is already reloading its code")
            _fire_hot_reload(hass, call.context, ok=False, error=str(busy))
            raise busy
        hass.data["bermuda_reloading"] = True
        try:
            await _reload_code_once()
        except Exception as err:
            _fire_hot_reload(hass, call.context, ok=False, error=str(err))
            raise
        else:
            _fire_hot_reload(hass, call.context, ok=True)
        finally:
            hass.data.pop("bermuda_reloading", None)

    async def _reload_code_once() -> None:
        # Disabled and ignored entries are never set up, so they are not ours to reload.
        entries = hass.config_entries.async_entries(DOMAIN, include_ignore=False, include_disabled=False)
        running = (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY)  # a retry finishes by itself
        was_running = [e for e in entries if e.state in running]
        unloaded = []
        try:
            for entry in entries:
                if not await hass.config_entries.async_unload(entry.entry_id):
                    # Its platforms are torn down one by one and some may be gone already.
                    msg = f"{DOMAIN}: {entry.title} did not unload and may be partly torn down"
                    raise HomeAssistantError(msg)  # noqa: TRY301 - the except below handles both ways
                unloaded.append(entry)
        except Exception as err:
            # The old code is still in place: bring back what this call already unloaded.
            down = []
            for entry in unloaded:
                if entry not in was_running:
                    continue
                with contextlib.suppress(Exception):  # the state says what happened
                    await hass.config_entries.async_setup(entry.entry_id)
                if entry.state not in running:
                    down.append(entry.title)
            note = f"; {down} did not set up again either" if down else ""
            msg = f"{err}{note}; restart Home Assistant"
            raise HomeAssistantError(msg) from err
        _forget_code(hass, __name__, DOMAIN)
        try:
            # Importing is the check for a syntax error.
            await hass.async_add_import_executor_job(_import_code, __name__)
        except Exception as err:
            # This handler stays registered, so the action works again once the code is fixed.
            msg = f"{DOMAIN} is unloaded: the new code did not load ({err}). Fix it and call {DOMAIN}.reload_code again"
            raise HomeAssistantError(msg) from err
        # async_setup does not run again, so the new code registers its actions here, entries or not.
        # getattr: a rollback to older code may not have these (its entry setup registers them).
        new = sys.modules[__name__]
        for register in ("_register_reload_code", "async_register_services"):
            if (fn := getattr(new, register, None)) is not None:
                fn(hass)
        failed = [e.title for e in entries if not await hass.config_entries.async_setup(e.entry_id)]
        if failed:
            msg = f"{DOMAIN} did not set up again for {failed}; see the log"
            raise HomeAssistantError(msg)

    async_register_admin_service(hass, DOMAIN, "reload_code", _reload_code)


def _fire_hot_reload(hass: HomeAssistant, context, *, ok: bool, error: str | None = None) -> None:
    """
    The hot_reload event Sextant, Clowder and UMA also fire after reload_code, so one automation can notify about all.

    version is the code running now (the new module after a reload); previous_version is this
    function's own module, the code that ran when the action was called.
    """
    running = getattr(sys.modules.get(__name__), "_CODE_VERSION", _CODE_VERSION)
    data = {"domain": DOMAIN, "ok": ok, "version": running, "previous_version": _CODE_VERSION, "error": error}
    hass.bus.async_fire("hot_reload", data, context=context)


_CODE_VERSION = json.loads((Path(__file__).parent / "manifest.json").read_text())["version"]


def _clear_marketplace_restart(hass) -> None:
    """
    Drop Marketplace's "restart to finish the update" repair for the running Bermuda version.

    Called from entry setup, so it uses the new code's version even when the old handler did
    the reload; a repair for any other version still waits.
    """
    for (domain, issue_id), issue in list(ir.async_get(hass).issues.items()):
        if (
            domain == "marketplace"
            and issue_id.startswith("restart_required_")
            and issue.issue_domain == DOMAIN
            and issue_id.rsplit("/", 1)[-1].removeprefix("v") == _CODE_VERSION
        ):
            ir.async_delete_issue(hass, domain, issue_id)


def _stored_state(hass: HomeAssistant, entity_id: str):
    """The restore cache's StoredState for an entity, across HA versions."""
    data = restore_state.async_get(hass)
    if hasattr(data, "async_get_stored_state"):
        return data.async_get_stored_state(entity_id)
    if hasattr(data, "async_get_stored_states"):
        return next((s for s in data.async_get_stored_states() if s.state.entity_id == entity_id), None)
    # HA 2026.11 keeps the cache in last_states_by_entity_id; older builds in last_states.
    return (getattr(data, "last_states_by_entity_id", None) or getattr(data, "last_states", None) or {}).get(entity_id)


def _entity_number(hass: HomeAssistant, entity_id: str) -> float:
    """Last known value of a number entity: live state, else the restore cache. 0 if none."""
    candidates = []
    if (state := hass.states.get(entity_id)) is not None:
        candidates.append(state.state)
    if (stored := _stored_state(hass, entity_id)) is not None:
        candidates.append((stored.extra_data.as_dict() if stored.extra_data else {}).get("native_value"))
        candidates.append(stored.state.state)
    for raw in candidates:
        try:
            return float(raw)
        except (TypeError, ValueError):
            continue
    return 0


def _bermuda_owned_untracked(dev, entry: BermudaConfigEntry) -> bool:
    """True for a device only Bermuda owns whose address is not a tracked or Private BLE device."""
    # HA 2026.11 devices have one config_entry_id (config_entries is a deprecated alias).
    owners = (
        {dev.config_entry_id}
        if getattr(dev, "config_entry_id", None)
        else set(getattr(dev, "config_entries", None) or ())
    )
    if owners != {entry.entry_id}:
        return False
    devices = entry.runtime_data.coordinator.devices
    for domain, ident in dev.identifiers:
        other = devices.get(ident) if domain == DOMAIN else None
        if domain != DOMAIN or (other is not None and not other.is_scanner):
            return False  # foreign identifier (e.g. Private BLE composite) or a tracked device
    return True


def _migrate_radius_entities(hass: HomeAssistant, entry: BermudaConfigEntry) -> None:
    """
    Move values of the old per-scanner radius number entities into options, then remove them.

    Options are written first, once, so a failure cannot lose values. Only Bermuda-only,
    untracked devices whose last entity this removes are then removed.
    """
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    radii = dict(entry.options.get(CONF_SCANNER_RADII) or {})
    scanners = entry.runtime_data.coordinator.get_scanners
    old = [e for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id) if e.unique_id.endswith("_max_radius")]
    for ent in old:
        value = _entity_number(hass, ent.entity_id)
        if value <= 0:
            continue
        key = ent.unique_id.removesuffix("_max_radius").lower()
        for scanner in scanners:
            if key in {
                str(i).lower()
                for i in (scanner.address, scanner.unique_id, scanner.address_ble_mac, scanner.address_wifi_mac)
                if i
            }:
                key = scanner.address.lower()
                break
        radii.setdefault(key, value)
    if radii != (entry.options.get(CONF_SCANNER_RADII) or {}):
        hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_SCANNER_RADII: radii})
        entry.runtime_data.coordinator.options[CONF_SCANNER_RADII] = radii
    touched = {e.device_id for e in old if e.device_id}
    for ent in old:
        ent_reg.async_remove(ent.entity_id)
    for device_id in touched:
        dev = dev_reg.async_get(device_id)
        if dev is None or er.async_entries_for_device(ent_reg, device_id, include_disabled_entities=True):
            continue
        if _bermuda_owned_untracked(dev, entry):
            dev_reg.async_remove_device(device_id)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions once, so they exist (and say why they fail) while no entry is loaded."""
    _register_reload_code(hass)
    async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: BermudaConfigEntry) -> bool:
    """Set up this integration using UI."""
    # Again here: an older release's reload_code handler imports this code and only runs entry setup.
    _register_reload_code(hass)
    async_register_services(hass)
    if hass.data.get(DOMAIN) is None:
        _LOGGER.info(STARTUP_MESSAGE)
    coordinator = BermudaDataUpdateCoordinator(hass, entry)
    entry.runtime_data = BermudaData(coordinator)
    # Tile metadevice bindings persist across restarts (see bermuda_tile.py).
    await coordinator.tile_manager.async_load()

    async def on_failure():
        _LOGGER.debug("Coordinator last update failed, rasing ConfigEntryNotReady")
        raise ConfigEntryNotReady

    try:
        await coordinator.async_refresh()
    except Exception as ex:  # noqa: BLE001
        _LOGGER.exception(ex)
        await on_failure()
    if not coordinator.last_update_success:
        await on_failure()

    _migrate_radius_entities(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # One-shot migration: earlier versions let metadevices fall through to the
    # generic device_info branch, which registered their id as a bluetooth
    # connection. Runs here rather than in the update loop - it is a migration,
    # not per-cycle work.
    coordinator.async_purge_invalid_bluetooth_connections()

    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    _clear_marketplace_restart(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, config_entry: BermudaConfigEntry) -> bool:
    """Migrate previous config entries."""
    _LOGGER.debug("Migrating config from version %s.%s", config_entry.version, config_entry.minor_version)
    _oldversion = f"{config_entry.version}.{config_entry.minor_version}"

    if config_entry.version == 3:  # it won't be.
        # Bogus version for now, wanted to placeholder the migrate_entries / unique_id thing.
        # If we need to manage unique_id of sensors, we probably just need
        # to manage the callback, but not worry about the hass update.
        #
        # This is lifted from the discussion at https://community.home-assistant.io/t/migrating-unique-ids/348512
        #
        # Also worth looking at https://github.com/home-assistant/core/pull/115265/files for an example
        # of migrating unique_ids from one form to another.
        #
        old_unique_id = config_entry.unique_id
        new_unique_id = mac_math_offset(old_unique_id, 3)

        @callback
        def update_unique_id(entity_entry):
            """Update unique_id of an entity."""
            return {"new_unique_id": entity_entry.unique_id.replace(old_unique_id, new_unique_id)}

        if old_unique_id != new_unique_id:
            await async_migrate_entries(hass, config_entry.entry_id, update_unique_id)
            hass.config_entries.async_update_entry(config_entry, unique_id=new_unique_id)

        return False

    if f"{config_entry.version}.{config_entry.minor_version}" != _oldversion:
        _LOGGER.info("Migrated config entry to version %s.%s", config_entry.version, config_entry.minor_version)

    return True


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: BermudaConfigEntry, device_entry: DeviceEntry
) -> bool:
    """Implements user-deletion of devices from device registry."""
    coordinator: BermudaDataUpdateCoordinator = config_entry.runtime_data.coordinator
    address = None
    for domain, ident in device_entry.identifiers:
        if domain == DOMAIN:
            # The identifier is the device's unique_id: a MAC address, an IRK,
            # or an iBeacon's uuid_major_minor - which has underscores of its
            # own, so it must be matched whole, not split.
            address = ident
    if address is not None:
        # Older versions added a per-sensor suffix ("_range") to the id. Strip
        # trailing "_part"s one at a time until something matches, so an
        # iBeacon's own underscores ("uuid_major_minor_range") survive.
        device = None
        candidate = address
        while device is None:
            device = coordinator.devices.get(mac_norm(candidate))
            if "_" not in candidate:
                break
            candidate = candidate.rsplit("_", 1)[0]
        if device is None:
            _LOGGER.warning("Failed to locate device entry for %s", address)
            return True
        device.create_sensor = False
        # calculate_data() turns create_sensor back on every cycle for any
        # address in CONF_DEVICES, so a removed device has to leave that list
        # too, or its entities come straight back.
        tracked = config_entry.options.get(CONF_DEVICES, [])
        # Compared normalised: a stored address may use "-" or "_" separators.
        target = mac_norm(device.address)
        keep = [a for a in tracked if mac_norm(a) != target]
        if len(keep) != len(tracked):
            hass.config_entries.async_update_entry(config_entry, options={**config_entry.options, CONF_DEVICES: keep})
            # The reload that follows is scheduled, not immediate: update the
            # live options too (every BermudaDevice shares this dict), or a
            # cycle in between turns create_sensor straight back on.
            coordinator.options[CONF_DEVICES] = keep
        return True
    # Even if we don't know this address it probably just means it's stale or from
    # a previous version that used weirder names. Allow it.
    _LOGGER.warning(
        "Didn't find address for %s but allowing deletion to proceed.",
        device_entry.name,
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BermudaConfigEntry) -> bool:
    """Handle removal of an entry."""
    # Platforms first, so no entity writes after the writers stop. Stop them even if that
    # fails: the entry is then FAILED_UNLOAD, and a removal must not see its stores rewritten.
    try:
        return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    finally:
        data = getattr(entry, "runtime_data", None)
        if data is not None:
            try:
                # Alignment is throttled, so a dirty value may have no pending write behind it.
                await data.coordinator.async_flush_findmy_alignment()
            finally:
                await data.coordinator.async_shutdown_background_writers()


async def async_remove_entry(hass: HomeAssistant, entry: BermudaConfigEntry) -> None:
    """Delete the FindMy alignment and Tile binding stores when the integration is removed."""
    await Store(hass, FINDMY_STORAGE_VERSION, FINDMY_STORAGE_KEY).async_remove()
    # Left behind, old Tile bindings and IDs would come back on a fresh re-add.
    await Store(hass, TILE_STORAGE_VERSION, TILE_STORAGE_KEY).async_remove()
    _LOGGER.debug("Removed FindMy alignment and Tile binding stores.")


async def async_reload_entry(hass: HomeAssistant, entry: BermudaConfigEntry) -> None:
    """
    Reload config entry - unless the change is already live in memory.

    api.async_set_rssi_offsets applies new offsets to the running coordinator
    and then persists them to the entry so they survive a restart. That
    persist fires this listener; reloading would tear down and rebuild the
    coordinator (dropping every advert history) for a change it is already
    carrying, so when the entry's options are exactly what the coordinator
    said it applied, there is nothing to do.
    """
    coordinator = getattr(getattr(entry, "runtime_data", None), "coordinator", None)
    pending = getattr(coordinator, "inline_options", None)
    if pending is not None and dict(entry.options) == pending:
        coordinator.inline_options = None
        _LOGGER.debug("Options change already applied in memory; skipping reload")
        return
    hass.config_entries.async_schedule_reload(entry.entry_id)
