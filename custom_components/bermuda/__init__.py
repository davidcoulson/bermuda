"""
Custom integration to integrate Bermuda BLE Trilateration with Home Assistant.

For more details about this integration, please refer to
https://github.com/agittins/bermuda
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import importlib.util
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Event, ServiceCall, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import restore_state
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.helpers.entity_registry import async_migrate_entries
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.storage import Store
from homeassistant.loader import (
    BASE_PRELOAD_PLATFORMS,
    DATA_CUSTOM_COMPONENTS,
    DATA_INTEGRATIONS,
    async_get_custom_components,
)

try:
    from homeassistant.helpers.translation import async_invalidate_translations
except ImportError:  # Home Assistant before 2026.11
    from homeassistant.helpers.translation import _async_get_translations_cache

    def async_invalidate_translations(hass: HomeAssistant, integrations: set[str]) -> None:
        """Forget the names read from translations, so the next use reads the files again."""
        data = _async_get_translations_cache(hass).cache_data
        for loaded in data.loaded.values():
            loaded.difference_update(integrations)
        for categories in data.cache.values():
            for components in categories.values():
                for domain in integrations:
                    components.pop(domain, None)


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


def _syntax_error() -> str | None:
    """Return the first .py file of the package that does not compile, as "file line N: msg"."""
    root = Path(__file__).parent
    for path in sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts):
        try:
            compile(path.read_bytes(), str(path), "exec")
        except (SyntaxError, ValueError) as err:
            line = getattr(err, "lineno", None)
            return f"{path.relative_to(root)} line {line}: {getattr(err, 'msg', err)}"
    return None


def _forget_code(hass: HomeAssistant, package: str, domain: str) -> list[tuple[dict, str, Any]]:
    """
    Drop a package's modules so the next setup imports them from disk again.

    Home Assistant keeps its own copy of each imported integration module
    (loader.py: hass.data["components"], keyed "<domain>" and
    "<domain>.<platform>") next to Python's sys.modules; both have to go.
    Returns what was dropped as (cache, name, module), for _restore_code.
    """
    dropped = []
    for cache, root in (
        (sys.modules, package),
        (hass.data.get("components", {}), domain),
        (hass.data.get("missing_platforms", {}), domain),
    ):
        names = [n for n in cache if n == root or n.startswith(root + ".")]
        dropped.extend((cache, name, cache.pop(name)) for name in names)
    importlib.invalidate_caches()  # or a file added since the last import may not be found
    return dropped


def _restore_code(hass: HomeAssistant, package: str, domain: str, dropped: list[tuple[dict, str, Any]]) -> None:
    """Swap the new modules out and the ones _forget_code dropped back in."""
    _forget_code(hass, package, domain)
    for cache, name, module in dropped:
        cache[name] = module
    # The import set custom_components.<domain> to the new package; `from custom_components
    # import <domain>` reads that attribute, not sys.modules.
    parent, _, child = package.rpartition(".")
    setattr(sys.modules[parent], child, sys.modules[package])


_DATA = f"{DOMAIN}_hot_reload"  # our own hass.data key, so the integration's stays untouched


def _requirements() -> list | None:
    """The manifest's requirements on disk (blocking); None when it cannot be read."""
    try:
        manifest = json.loads((Path(__file__).parent / "manifest.json").read_text())
        return list(manifest.get("requirements", []))
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def _code_signature() -> str | None:
    """sha256 of the package's .py files and the manifest's requirements (blocking)."""
    root = Path(__file__).parent
    try:
        digest = hashlib.sha256()
        for path in sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts):
            digest.update(str(path.relative_to(root)).encode())
            digest.update(path.read_bytes())
        manifest = json.loads((root / "manifest.json").read_text())
        # New requirements are installed only when an integration first loads: that needs a restart.
        digest.update(json.dumps(manifest.get("requirements", [])).encode())
    except (OSError, ValueError, AttributeError):  # unreadable or malformed manifest: can't tell
        return None
    return digest.hexdigest()


# The code this import is. Home Assistant imports integrations in an executor, so reading the
# files here does not block the event loop; reload_code imports a fresh copy, hashed again.
_RUNNING_CODE: str | None = _code_signature()
_REQUIREMENTS: list | None = _requirements()


def _clear_restart_repairs(hass: HomeAssistant, *, any_version: bool = False, among: set | None = None) -> None:
    """
    Drop the Marketplace's "Restart required" repairs for this integration.

    Without ``any_version``, only the repair for the version that is running: a repair for an
    update downloaded after this code was imported still waits for a reload. With ``among``,
    only the repairs with those keys: the ones that existed when a check began.
    """
    # New requirements are installed only by a restart, so a repair for them stays.
    if hass.data.get(_DATA, {}).get("requirements") != _REQUIREMENTS:
        return
    for (domain, issue_id), issue in list(ir.async_get(hass).issues.items()):
        if (
            domain == "marketplace"
            and issue_id.startswith("restart_required_")
            and issue.issue_domain == DOMAIN
            and (among is None or (domain, issue_id) in among)
            and (any_version or issue_id.rsplit("/", 1)[-1].removeprefix("v") == _CODE_VERSION)
        ):
            ir.async_delete_issue(hass, domain, issue_id)


async def _async_clear_if_same_code(hass: HomeAssistant) -> None:
    """If the Python on disk is the code running, the update changed nothing to restart for."""
    reloaded = hass.data.get(_DATA, {}).get("sweeping", False)  # reload_code's own, final check
    if hass.data.get(_RELOADING) and not reloaded:
        hass.data.setdefault(_DATA, {})["recheck"] = True  # reload_code checks once it is done
        return
    seen = set(ir.async_get(hass).issues)  # a repair raised during the check is judged by its own

    def read() -> tuple[str | None, list | None]:
        return _code_signature(), _requirements()

    signature, requirements = await hass.async_add_executor_job(read)
    # A reload may have started meanwhile: it clears, or rolls back and keeps the repair.
    reloaded = hass.data.get(_DATA, {}).get("sweeping", False)  # reload_code's own, final check
    if hass.data.get(_RELOADING) and not reloaded:
        hass.data.setdefault(_DATA, {})["recheck"] = True
        return
    # The requirements installed are the first ones this process saw, not the reloaded code's.
    if (
        _RUNNING_CODE is None
        or signature != _RUNNING_CODE
        or requirements != hass.data.get(_DATA, {}).get("requirements")
    ):
        return
    _clear_restart_repairs(hass, any_version=True, among=seen)


async def _async_setup_entry_done(hass: HomeAssistant) -> None:
    """Call at the end of a successful async_setup_entry: clear the repairs, keep listening."""
    data = hass.data.setdefault(_DATA, {})
    data.setdefault("requirements", _REQUIREMENTS)  # installed by this process: outlives a reload
    if "unsub" not in data:  # one listener for the integration, however many entries

        async def _on_issue(event: Event) -> None:
            if (
                event.data.get("action") in ("create", "update")
                and event.data.get("domain") == "marketplace"
                and str(event.data.get("issue_id", "")).startswith("restart_required_")
            ):
                await _async_clear_if_same_code(hass)

        # Listen before the sweep below, so a repair raised in between is not missed.
        data["unsub"] = hass.bus.async_listen(ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, _on_issue)
    if not hass.data.get(_RELOADING):  # a reload clears after the last entry is up
        _clear_restart_repairs(hass)
    await _async_clear_if_same_code(hass)


def _unload_entry_done(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Call after a successful async_unload_entry: the last entry stops the listener."""
    if not any(
        e is not entry and e.state is ConfigEntryState.LOADED for e in hass.config_entries.async_entries(DOMAIN)
    ):
        _stop_listening(hass)


def _stop_listening(hass: HomeAssistant) -> None:
    if unsub := hass.data.get(_DATA, {}).pop("unsub", None):
        unsub()


# Plain hass.data keys, so they outlive the module swap.
_RELOADING = f"{DOMAIN}_reloading"
# Set when a rollback leaves new code running or an entry is partly torn down: restart.
_BLOCKED = f"{DOMAIN}_reload_blocked"


def _fire_hot_reload(hass: HomeAssistant, call: ServiceCall, *, ok: bool, error: str | None = None) -> None:
    """
    Fire the hot_reload event, as every integration with ha-hot-reload does.

    One automation can then notify about all of them. The version is the code running now
    (this module is the new one after a reload, the old one after a rollback); the previous
    version is this function's own module: the code that ran when the action was called.
    """
    running = getattr(sys.modules.get(__name__), "_CODE_VERSION", _CODE_VERSION)
    data = {
        "domain": DOMAIN,
        "ok": ok,
        "version": running,
        "previous_version": _CODE_VERSION,
        "error": error,
    }
    hass.bus.async_fire("hot_reload", data, context=call.context)


def _register_reload_code(hass: HomeAssistant) -> None:  # noqa: C901 - the action and its rollback
    """
    Dev: reload_code loads the Python files from disk without a restart.

    A syntax error is found before anything is unloaded; an error while importing or
    setting up puts the previous code back (in memory only: a module imported lazily
    later loads the new file). Mirrors ha-hot-reload (hot_reload.py).
    """

    async def _reload_code(call: ServiceCall) -> None:
        try:
            await _async_reload_once()
        except Exception as err:
            _fire_hot_reload(hass, call, ok=False, error=str(err))
            raise
        _fire_hot_reload(hass, call, ok=True)

    async def _async_reload_once() -> None:
        # Two overlapping reloads would snapshot each other's half-imported code.
        if hass.data.get(_RELOADING):
            msg = f"{DOMAIN} is already reloading its code"
            raise HomeAssistantError(msg)
        if hass.data.get(_BLOCKED):
            msg = f"{DOMAIN}'s last rollback left the new code running; restart Home Assistant"
            raise HomeAssistantError(msg)
        hass.data[_RELOADING] = True
        try:
            await _async_reload_code()
            # Only once every entry runs the new code, and with its handlers: a rollback or a
            # later entry's failure must leave the repair standing.
            new = sys.modules[__name__]
            new._clear_restart_repairs(hass)  # noqa: SLF001
            hass.data.setdefault(_DATA, {})["sweeping"] = True
            await new._async_clear_if_same_code(hass)  # noqa: SLF001
        finally:
            hass.data.pop(_RELOADING, None)
            hass.data.get(_DATA, {}).pop("sweeping", None)
        # A repair raised while reloading was left to this check, whatever code is running now.
        if hass.data.get(_DATA, {}).pop("recheck", False):
            await sys.modules[__name__]._async_clear_if_same_code(hass)  # noqa: SLF001

    async def _async_setup_component() -> None:
        component = sys.modules[__name__]
        # Registers the services again; False is how async_setup says it failed.
        if hasattr(component, "async_setup") and await component.async_setup(hass, {}) is False:
            msg = f"{DOMAIN}'s async_setup returned False"
            raise HomeAssistantError(msg)

    async def _async_reload_code() -> None:
        # Checked before anything is unloaded, so a typo costs nothing.
        if problem := await hass.async_add_executor_job(_syntax_error):
            msg = f"{DOMAIN} was not reloaded: {problem}. The running code is unchanged"
            raise HomeAssistantError(msg)
        hass.data.pop(DATA_CUSTOM_COMPONENTS, None)  # so the next line scans the folder again
        integration = (await async_get_custom_components(hass)).get(DOMAIN)
        if integration is None:
            msg = (
                f"{DOMAIN} was not reloaded: Home Assistant does not accept the files on disk; "
                "see the log. The running code is unchanged"
            )
            raise HomeAssistantError(msg)
        # Disabled and ignored entries are never set up, so they are not ours to reload.
        entries = hass.config_entries.async_entries(DOMAIN, include_ignore=False, include_disabled=False)
        unloaded: list[ConfigEntry] = []
        try:
            for entry in entries:
                # Kept from before the unload: a destroyed platform leaves Home Assistant's list.
                platforms = [p for p in async_get_platforms(hass, DOMAIN) if p.config_entry is entry]
                if not await hass.config_entries.async_unload(entry.entry_id):
                    # Its platforms are torn down one by one and some may be gone already;
                    # only a restart makes that entry whole again.
                    msg = f"{DOMAIN}: {entry.title} did not unload and may be partly torn down"
                    raise HomeAssistantError(msg)  # noqa: TRY301 - the except below handles both ways
                # Home Assistant swallows an entity's removal error and still reports success.
                if any(p.entities for p in platforms):
                    hass.data[_BLOCKED] = True  # old entities live on: only a restart helps
                    msg = f"{DOMAIN}: {entry.title} unloaded but left entities behind"
                    raise HomeAssistantError(msg)  # noqa: TRY301 - as above
                unloaded.append(entry)
        except Exception as err:
            hass.data[_BLOCKED] = True  # an entry may be partly torn down: only a restart helps
            # The old code is still in place: bring back what this call already unloaded.
            down = await _async_set_up(unloaded)
            note = f"; {down} did not set up again either" if down else ""
            msg = f"{err}{note}; restart Home Assistant"
            raise HomeAssistantError(msg) from err
        _stop_listening(hass)  # in case async_unload_entry does not call _unload_entry_done
        previous = _forget_code(hass, __name__, DOMAIN)
        # Home Assistant's record lists the files as at startup and keeps names it has read:
        # replace it in one step (others look it up meanwhile); a rollback restores it.
        records = hass.data[DATA_INTEGRATIONS]
        previous.append((records, DOMAIN, records[DOMAIN]))
        records[DOMAIN] = integration
        async_invalidate_translations(hass, {DOMAIN})
        # Importing config_flow registers the new flow class; a rollback puts this one back.
        old_flow = config_entries.HANDLERS.get(DOMAIN)
        try:
            await hass.async_add_import_executor_job(_import_code, __name__)
            await _async_setup_component()
            for entry in entries:
                # Looked up again: the entry may have been removed or set up meanwhile.
                current = hass.config_entries.async_get_entry(entry.entry_id)
                if current is not None and current.state is ConfigEntryState.NOT_LOADED:
                    await hass.config_entries.async_setup(entry.entry_id)
        except Exception as err:
            await _async_roll_back(previous, old_flow)
            # This handler stays registered, so the action works again once the code is fixed.
            msg = (
                f"{DOMAIN}'s new code did not load ({err}), so the previous code is running "
                f"again. Fix it and call {DOMAIN}.reload_code again"
            )
            raise HomeAssistantError(msg) from err
        entries = [e for e in entries if hass.config_entries.async_get_entry(e.entry_id)]  # not removed
        # A setup error is the new code's fault; a retry (the device is offline) is not.
        if broken := [e.title for e in entries if e.state is ConfigEntryState.SETUP_ERROR]:
            await _async_roll_back(previous, old_flow)
            msg = f"{DOMAIN}'s new code did not set up {broken}, so the previous code is running again; see the log"
            raise HomeAssistantError(msg)
        if waiting := [e.title for e in entries if e.state is not ConfigEntryState.LOADED]:
            msg = f"{DOMAIN} is not set up yet for {waiting}; see the log"
            raise HomeAssistantError(msg)

    async def _async_set_up(entries: list[ConfigEntry]) -> list[str]:
        """
        Set each entry up, whatever happens to the others. Returns the titles that are down.

        Retrying (the device is offline) finishes by itself, so it does not count as down.
        """
        ok = (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY)
        down = []
        for entry in entries:
            with contextlib.suppress(Exception):  # the state below says what happened
                await hass.config_entries.async_setup(entry.entry_id)
            if entry.state not in ok:
                down.append(entry.title)
        return down

    async def _async_roll_back(previous: list, old_flow: Any) -> None:
        """Put the code that ran before back and set the entries up on it."""
        # Listed again: an entry removed meanwhile is gone, one added meanwhile runs the new code.
        entries = hass.config_entries.async_entries(DOMAIN, include_ignore=False, include_disabled=False)
        # A retrying entry is cancelled and reset by its unload, so it needs setting up again.
        running = (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY)
        was_running = {e.entry_id for e in entries if e.state in running}
        unloaded: list[ConfigEntry] = []
        stuck: dict[str, str] = {}  # entry_id -> title: still running the new code
        cleanup_failed: set[str] = set()  # entry_ids whose platforms may outlive a swap
        for entry in entries:  # every entry, even after one that will not unload
            platforms = [p for p in async_get_platforms(hass, DOMAIN) if p.config_entry is entry]
            if entry.state in (ConfigEntryState.SETUP_ERROR, ConfigEntryState.SETUP_RETRY):
                # Home Assistant never unloads a failed setup, but the new code may have set
                # some platforms up before it failed (a retry is reset the same way): their
                # entities would outlive the rollback.
                for platform in platforms:
                    try:
                        cleaned = await hass.config_entries.async_forward_entry_unload(entry, platform.domain)
                    except Exception:  # noqa: BLE001
                        cleaned = False
                    # Older Home Assistant reports a platform that never loaded (it still
                    # lists it) as a failed unload: that is a failure only when something of
                    # it lives on (entities, or a pending retry). Entities left after an
                    # apparent success count too: a removal error is swallowed.
                    live = platform.entities or getattr(platform, "_async_cancel_retry_setup", None)
                    if platform.entities or (not cleaned and live):
                        cleanup_failed.add(entry.entry_id)
            try:
                ok = await hass.config_entries.async_unload(entry.entry_id)
            except Exception:  # noqa: BLE001 - e.g. OperationNotAllowed for FAILED_UNLOAD
                ok = False
            if ok:
                unloaded.append(entry)
                # Home Assistant swallows an entity's removal error and still reports success.
                if any(p.entities for p in platforms):
                    cleanup_failed.add(entry.entry_id)
            else:
                stuck[entry.entry_id] = entry.title
        for entry in entries:  # entities may outlive a swap
            if entry.entry_id in cleanup_failed:
                stuck[entry.entry_id] = entry.title
        if stuck:
            hass.data[_BLOCKED] = True  # a second call would swap modules under it
            # The new code is still partly running, so swapping modules under it is unsafe.
            # Keep it, and bring back the entries that had been running on it.
            down = await _async_set_up([e for e in unloaded if e.entry_id in was_running and e.entry_id not in stuck])
            note = f"; {down} did not set up again" if down else ""
            # The entry setups above ran the candidate's registration: put a guard in its place.
            async_register_admin_service(hass, DOMAIN, "reload_code", _refuse_after_stuck_rollback)
            msg = (
                f"{DOMAIN}'s new code failed and {list(stuck.values())} did not unload, so the "
                f"previous code was not put back and the new code is still running{note}; "
                "restart Home Assistant"
            )
            raise HomeAssistantError(msg)
        _stop_listening(hass)
        _restore_code(hass, __name__, DOMAIN, previous)
        if old_flow is None:
            config_entries.HANDLERS.pop(DOMAIN, None)
        else:
            config_entries.HANDLERS[DOMAIN] = old_flow
        await _async_setup_component()
        # Retrying (the device is offline) finishes by itself; anything else needs a restart.
        if failed := await _async_set_up(entries):
            msg = (
                f"{DOMAIN}'s new code failed, and the previous code did not set up {failed} "
                "again either; restart Home Assistant"
            )
            raise HomeAssistantError(msg)

    async def _refuse_after_stuck_rollback(call: ServiceCall) -> None:
        msg = f"{DOMAIN}'s last rollback left the new code running; restart Home Assistant"
        raise HomeAssistantError(msg)

    async_register_admin_service(hass, DOMAIN, "reload_code", _reload_code)


_CODE_VERSION = json.loads((Path(__file__).parent / "manifest.json").read_text())["version"]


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

    await _async_setup_entry_done(hass)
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
        if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
            _unload_entry_done(hass, entry)
        return unload_ok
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
