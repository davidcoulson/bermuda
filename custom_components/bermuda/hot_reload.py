"""Hot reload for a Home Assistant custom integration: run new Python without a restart.

Copy this file into your integration's folder, next to ``__init__.py`` and ``manifest.json``,
and call it from ``async_setup_entry`` and ``async_unload_entry`` (see README.md):

    from . import hot_reload

    async def async_setup_entry(hass, entry):
        hot_reload.async_register(hass)
        ...  # your setup
        await hot_reload.async_setup_entry_done(hass)
        return True

    async def async_unload_entry(hass, entry):
        if ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
            hot_reload.unload_entry_done(hass, entry)
        return ok

That adds the admin action ``<domain>.reload_code``. It unloads every config entry, makes
Python forget the integration's modules, imports them again from disk and sets the entries
up again. It also clears the Marketplace's "Restart required" repair once the new code runs.

Broken new code doesn't take the integration down. A syntax error is found before anything is
unloaded. An error while importing or setting up puts the previous code back.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import importlib.util
import json
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import Event, HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.helpers.service import async_register_admin_service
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


SERVICE = "reload_code"
# Fired after every reload_code, by every integration that carries this file, so one automation
# can notify about all of them: {"domain", "ok", "version" (the code now running),
# "previous_version" (the code that ran before), "error"}.
EVENT = "hot_reload"

_ROOT = Path(__file__).parent
_PACKAGE = __name__.rpartition(".")[0]  # "custom_components.<domain>"
_MANIFEST = json.loads((_ROOT / "manifest.json").read_text())
DOMAIN: str = _MANIFEST["domain"]
_CODE_VERSION: str = _MANIFEST["version"]
_DATA = f"{DOMAIN}_hot_reload"  # our own hass.data key, so the integration's stays untouched
_RELOADING = f"{DOMAIN}_hot_reload_running"
_BLOCKED = f"{DOMAIN}_hot_reload_blocked"  # a rollback left new code running: restart


def _requirements() -> list | None:
    """The manifest's requirements on disk (blocking); None when it cannot be read."""
    try:
        return list(json.loads((_ROOT / "manifest.json").read_text()).get("requirements", []))
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def _code_signature() -> str | None:
    """sha256 of the package's .py files and the manifest's requirements (blocking)."""
    try:
        digest = hashlib.sha256()
        for path in sorted(p for p in _ROOT.rglob("*.py") if "__pycache__" not in p.parts):
            digest.update(str(path.relative_to(_ROOT)).encode())
            digest.update(path.read_bytes())
        manifest = json.loads((_ROOT / "manifest.json").read_text())
        # New requirements are installed only when an integration first loads: that needs a restart.
        digest.update(json.dumps(manifest.get("requirements", [])).encode())
    except (OSError, ValueError, AttributeError):  # unreadable or malformed manifest: can't tell
        return None
    return digest.hexdigest()


# The code this import is. Home Assistant imports integrations in an executor, so reading the
# files here does not block the event loop; reload_code imports a fresh copy, hashed again.
_RUNNING_CODE: str | None = _code_signature()
_REQUIREMENTS: list | None = _requirements()


def _syntax_error() -> str | None:
    """The first .py file that does not compile, as "file line N: message" (blocking)."""
    for path in sorted(p for p in _ROOT.rglob("*.py") if "__pycache__" not in p.parts):
        try:
            compile(path.read_bytes(), str(path), "exec")
        except (SyntaxError, ValueError) as err:
            line = getattr(err, "lineno", None)
            return f"{path.relative_to(_ROOT)} line {line}: {getattr(err, 'msg', err)}"
    return None


def _forget_code(hass: HomeAssistant) -> list[tuple[dict, str, object]]:
    """Drop the package's modules so the next import reads them from disk again.

    Home Assistant keeps its own copy of each integration module (loader.py,
    hass.data["components"], keyed "<domain>" and "<domain>.<platform>") next to
    Python's sys.modules; both have to go. Returns what was dropped, for _restore_code.
    """
    dropped = []
    for cache, root in (
        (sys.modules, _PACKAGE),
        (hass.data.get("components", {}), DOMAIN),
        (hass.data.get("missing_platforms", {}), DOMAIN),
    ):
        for name in [n for n in cache if n == root or n.startswith(root + ".")]:
            dropped.append((cache, name, cache.pop(name)))
    importlib.invalidate_caches()  # or a file added since the last import may not be found
    return dropped


def _restore_code(hass: HomeAssistant, dropped: list[tuple[dict, str, object]]) -> None:
    """Swap the new modules out and the ones _forget_code dropped back in."""
    _forget_code(hass)
    for cache, name, module in dropped:
        cache[name] = module
    # The import set custom_components.<domain> to the new package; `from custom_components
    # import <domain>` reads that attribute, not sys.modules.
    parent, _, child = _PACKAGE.rpartition(".")
    if parent in sys.modules and _PACKAGE in sys.modules:
        setattr(sys.modules[parent], child, sys.modules[_PACKAGE])


async def _async_setup_component(hass: HomeAssistant) -> None:
    component = sys.modules[_PACKAGE]
    # Registers the integration's services again; False is how async_setup says it failed.
    if hasattr(component, "async_setup") and await component.async_setup(hass, {}) is False:
        raise HomeAssistantError(f"{DOMAIN}'s async_setup returned False")


def _import_code() -> None:
    """Import the new code (blocking: runs in the import executor).

    After an unload Home Assistant still lists "<domain>.<platform>" as loaded, so it would
    import the new platform modules in the event loop and warn; importing them here first
    makes its own import a cache hit.
    """
    module = importlib.import_module(_PACKAGE)
    for name in (*getattr(module, "PLATFORMS", ()), *BASE_PRELOAD_PLATFORMS):
        if importlib.util.find_spec(f"{_PACKAGE}.{name}") is not None:
            importlib.import_module(f"{_PACKAGE}.{name}")


def async_register(hass: HomeAssistant) -> None:
    """Add the admin action <domain>.reload_code. Safe to call from every entry's setup.

    Registering again replaces the handler, so after a reload the new code's handler runs.
    """

    async def _reload_code(call: ServiceCall) -> None:
        try:
            await _async_reload_once()
        except Exception as err:
            _fire(call, ok=False, error=str(err))
            raise
        _fire(call, ok=True)

    def _fire(call: ServiceCall, *, ok: bool, error: str | None = None) -> None:
        # This module as it is now: the new code after a reload, the old one after a rollback.
        running = getattr(sys.modules.get(__name__), "_CODE_VERSION", _CODE_VERSION)
        # This handler's own module is the code that was running when the action was called.
        data = {
            "domain": DOMAIN,
            "ok": ok,
            "version": running,
            "previous_version": _CODE_VERSION,
            "error": error,
        }
        hass.bus.async_fire(EVENT, data, context=call.context)

    async def _async_reload_once() -> None:
        # A plain hass.data key, so it outlives the module swap: two overlapping reloads would
        # snapshot each other's half-imported code.
        if hass.data.get(_RELOADING):
            raise HomeAssistantError(f"{DOMAIN} is already reloading its code")
        if hass.data.get(_BLOCKED):
            raise HomeAssistantError(
                f"{DOMAIN}'s last rollback left the new code running; restart Home Assistant"
            )
        hass.data[_RELOADING] = True
        try:
            await _async_reload_code()
            # Only once every entry runs the new code, and with its handlers: a rollback or a
            # later entry's failure must leave the repair standing.
            new = sys.modules[__name__]
            new._clear_restart_repairs(hass)
            # Called as the first release's helper is too (a downgrade), so no new argument.
            hass.data.setdefault(_DATA, {})["sweeping"] = True
            await new._async_clear_if_same_code(hass)
        finally:
            hass.data.pop(_RELOADING, None)
            hass.data.get(_DATA, {}).pop("sweeping", None)
        # A repair raised while reloading was left to this check, whatever code is running now.
        if hass.data.get(_DATA, {}).pop("recheck", False):
            await sys.modules[__name__]._async_clear_if_same_code(hass)

    async def _async_reload_code() -> None:
        # Checked before anything is unloaded, so a typo costs nothing.
        if problem := await hass.async_add_executor_job(_syntax_error):
            raise HomeAssistantError(
                f"{DOMAIN} was not reloaded: {problem}. The running code is unchanged"
            )
        hass.data.pop(DATA_CUSTOM_COMPONENTS, None)  # so the next line scans the folder again
        integration = (await async_get_custom_components(hass)).get(DOMAIN)
        if integration is None:
            raise HomeAssistantError(
                f"{DOMAIN} was not reloaded: Home Assistant does not accept the files on disk; "
                "see the log. The running code is unchanged"
            )
        # Disabled and ignored entries are never set up, so they are not ours to reload.
        entries = hass.config_entries.async_entries(
            DOMAIN, include_ignore=False, include_disabled=False
        )
        unloaded: list[ConfigEntry] = []
        try:
            for entry in entries:
                # Kept from before the unload: a destroyed platform leaves Home Assistant's list.
                platforms = [
                    p for p in async_get_platforms(hass, DOMAIN) if p.config_entry is entry
                ]
                if not await hass.config_entries.async_unload(entry.entry_id):
                    # Its platforms are torn down one by one and some may be gone already;
                    # only a restart makes that entry whole again.
                    raise HomeAssistantError(
                        f"{DOMAIN}: {entry.title} did not unload and may be partly torn down"
                    )
                # Home Assistant swallows an entity's removal error and still reports success.
                if any(p.entities for p in platforms):
                    hass.data[_BLOCKED] = True  # old entities live on: only a restart helps
                    raise HomeAssistantError(
                        f"{DOMAIN}: {entry.title} unloaded but left entities behind"
                    )
                unloaded.append(entry)
        except Exception as err:
            hass.data[_BLOCKED] = True  # an entry may be partly torn down: only a restart helps
            # The old code is still in place: bring back what this call already unloaded.
            down = await _async_set_up(unloaded)
            note = f"; {down} did not set up again either" if down else ""
            raise HomeAssistantError(f"{err}{note}; restart Home Assistant") from err
        _stop_listening(hass)  # in case async_unload_entry does not call unload_entry_done
        previous = _forget_code(hass)
        # Home Assistant's record of the integration lists its files as they were when it started,
        # and it keeps entity names it has read: without this, new ones need a restart. The record
        # is replaced in one step, as others look it up during the reload; a rollback restores it.
        records = hass.data[DATA_INTEGRATIONS]
        previous.append((records, DOMAIN, records[DOMAIN]))
        records[DOMAIN] = integration
        async_invalidate_translations(hass, {DOMAIN})
        # Importing config_flow registers the new flow class; a rollback puts this one back.
        old_flow = config_entries.HANDLERS.get(DOMAIN)
        try:
            await hass.async_add_import_executor_job(_import_code)
            await _async_setup_component(hass)
            for entry in entries:
                # Looked up again: the entry may have been removed or set up meanwhile.
                current = hass.config_entries.async_get_entry(entry.entry_id)
                if current is not None and current.state is ConfigEntryState.NOT_LOADED:
                    await hass.config_entries.async_setup(entry.entry_id)
        except Exception as err:
            await _async_roll_back(entries, previous, old_flow)
            raise HomeAssistantError(
                f"{DOMAIN}'s new code did not load ({err}), so the previous code is running "
                f"again. Fix it and call {DOMAIN}.{SERVICE} again"
            ) from err
        entries = [
            e for e in entries if hass.config_entries.async_get_entry(e.entry_id)
        ]  # not removed
        # A setup error is the new code's fault; a retry (the device is offline) is not.
        if broken := [e.title for e in entries if e.state is ConfigEntryState.SETUP_ERROR]:
            await _async_roll_back(entries, previous, old_flow)
            raise HomeAssistantError(
                f"{DOMAIN}'s new code did not set up {broken}, so the previous code is running "
                "again; see the log"
            )
        if waiting := [e.title for e in entries if e.state is not ConfigEntryState.LOADED]:
            raise HomeAssistantError(f"{DOMAIN} is not set up yet for {waiting}; see the log")

    async def _async_set_up(entries: list[ConfigEntry]) -> list[str]:
        """Set each entry up, whatever happens to the others. Returns the titles that are down.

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

    async def _async_roll_back(
        entries: list[ConfigEntry], previous: list, old_flow: object | None
    ) -> None:
        """Put the code that ran before back and set the entries up on it."""
        # Listed again: an entry removed meanwhile is gone, one added meanwhile runs the new code.
        entries = hass.config_entries.async_entries(
            DOMAIN, include_ignore=False, include_disabled=False
        )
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
                        cleaned = await hass.config_entries.async_forward_entry_unload(
                            entry, platform.domain
                        )
                    except Exception:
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
            except Exception:  # e.g. OperationNotAllowed for FAILED_UNLOAD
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
            down = await _async_set_up(
                [e for e in unloaded if e.entry_id in was_running and e.entry_id not in stuck]
            )
            note = f"; {down} did not set up again" if down else ""
            # The entry setups above ran the candidate's async_register: put a guard in its place.
            async_register_admin_service(hass, DOMAIN, SERVICE, _refuse_after_stuck_rollback)
            raise HomeAssistantError(
                f"{DOMAIN}'s new code failed and {list(stuck.values())} did not unload, so the "
                f"previous code was not put back and the new code is still running{note}; "
                "restart Home Assistant"
            )
        _stop_listening(hass)
        _restore_code(hass, previous)
        if old_flow is None:
            config_entries.HANDLERS.pop(DOMAIN, None)
        else:
            config_entries.HANDLERS[DOMAIN] = old_flow
        await _async_setup_component(hass)
        # Retrying (the device is offline) finishes by itself; anything else needs a restart.
        if failed := await _async_set_up(entries):
            raise HomeAssistantError(
                f"{DOMAIN}'s new code failed, and the previous code did not set up {failed} "
                "again either; restart Home Assistant"
            )

    async def _refuse_after_stuck_rollback(call: ServiceCall) -> None:
        raise HomeAssistantError(
            f"{DOMAIN}'s last rollback left the new code running; restart Home Assistant"
        )

    async_register_admin_service(hass, DOMAIN, SERVICE, _reload_code)


def _clear_restart_repairs(
    hass: HomeAssistant, *, any_version: bool = False, among: set | None = None
) -> None:
    """Drop the Marketplace's "Restart required" repairs for this integration.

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
    if on_same_code := hass.data.get(_DATA, {}).get("on_same_code"):
        await on_same_code(hass)


async def async_setup_entry_done(
    hass: HomeAssistant,
    on_same_code: Callable[[HomeAssistant], Awaitable[None]] | None = None,
) -> None:
    """Call at the end of a successful async_setup_entry.

    ``on_same_code`` runs after an update that changed no Python (only frontend files, say):
    use it to point dashboards at the new card, for example.
    """
    data = hass.data.setdefault(_DATA, {})
    data["on_same_code"] = on_same_code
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


def unload_entry_done(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Call after a successful async_unload_entry: the last entry stops the listener."""
    if not any(
        e is not entry and e.state is ConfigEntryState.LOADED
        for e in hass.config_entries.async_entries(DOMAIN)
    ):
        _stop_listening(hass)


def _stop_listening(hass: HomeAssistant) -> None:
    if unsub := hass.data.get(_DATA, {}).pop("unsub", None):
        unsub()
