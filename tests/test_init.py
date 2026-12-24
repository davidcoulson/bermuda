"""Test Bermuda BLE Trilateration setup process."""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

# from homeassistant.exceptions import ConfigEntryNotReady
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bermuda.const import DOMAIN, IrkTypes
from custom_components.bermuda.coordinator import BermudaDataUpdateCoordinator

from .const import MOCK_CONFIG
from homeassistant.config_entries import ConfigEntries, ConfigEntryState, OperationNotAllowed
from homeassistant.exceptions import HomeAssistantError

# from pytest_homeassistant_custom_component.common import AsyncMock


# We can pass fixtures as defined in conftest.py to tell pytest to use the fixture
# for a given test. We can also leverage fixtures and mocks that are available in
# Home Assistant using the pytest_homeassistant_custom_component plugin.
# Assertions allow you to verify that the return value of whatever is on the left
# side of the assertion matches with the right side.
async def test_setup_unload_and_reload_entry(
    hass: HomeAssistant, bypass_get_data, setup_bermuda_entry: MockConfigEntry
):
    """Test entry setup and unload."""

    # Reload the entry and assert that the data from above is still there
    assert await hass.config_entries.async_reload(setup_bermuda_entry.entry_id)
    assert setup_bermuda_entry.state == ConfigEntryState.LOADED

    assert set(IrkTypes.unresolved()) == {
        IrkTypes.ADRESS_NOT_EVALUATED.value,
        IrkTypes.NO_KNOWN_IRK_MATCH.value,
        IrkTypes.NOT_RESOLVABLE_ADDRESS.value,
    }

    # Unload the entry and verify that the data has been removed
    assert await hass.config_entries.async_unload(setup_bermuda_entry.entry_id)
    assert setup_bermuda_entry.state == ConfigEntryState.NOT_LOADED


async def test_setup_entry_exception(hass, error_on_get_data):
    """Test ConfigEntryNotReady when API raises an exception during entry setup."""
    config_entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, entry_id="test")

    assert config_entry is not None

    # In this case we are testing the condition where async_setup_entry raises
    # ConfigEntryNotReady using the `error_on_get_data` fixture which simulates
    # an error.

    # Hmmm... this doesn't seem to be how this works. The super's _async_refresh might
    # handle exceptions, in which it then sets self.last_update_status, which is what
    # async_setup_entry checks in order to raise ConfigEntryNotReady, but I don't think
    # anything will "catch" our over-ridded async_refresh's exception.
    #  with pytest.raises(ConfigEntryNotReady):
    #     assert await async_setup_entry(hass, config_entry)


async def test_reload_code_replaces_the_modules(
    hass: HomeAssistant, bypass_get_data, setup_bermuda_entry: MockConfigEntry
):
    """bermuda.reload_code re-imports the package and sets the entry up again."""
    old = {n: m for n, m in sys.modules.items() if n.startswith("custom_components.bermuda")}
    old_flow = config_entries.HANDLERS[DOMAIN]

    try:
        # The conftest patches name the old module objects, so they do not cover the re-imported ones.
        # The test config dir has no manufacturer yaml files, so stand in for them (only them).
        real_open = Path.open
        with (
            patch.object(
                Path,
                "open",
                lambda path, *a, **kw: io.StringIO() if path.suffix == ".yaml" else real_open(path, *a, **kw),
            ),
            patch("yaml.load", return_value={"uuids": [], "company_identifiers": []}),
        ):
            before = dict(hass.services.async_services_for_domain(DOMAIN))
            events = []
            hass.bus.async_listen("hot_reload", lambda e: events.append(e.data))
            await hass.services.async_call(DOMAIN, "reload_code", {}, blocking=True)
            # The manufacturer yaml loads in a background task: let it finish inside the mocks.
            await hass.async_block_till_done(wait_background_tasks=True)
        assert setup_bermuda_entry.state == ConfigEntryState.LOADED
        assert [(e["domain"], e["ok"], e["error"]) for e in events] == [(DOMAIN, True, None)]
        assert sys.modules["custom_components.bermuda"] is not old["custom_components.bermuda"]
        coordinator_module = sys.modules["custom_components.bermuda.coordinator"]
        assert coordinator_module is not old["custom_components.bermuda.coordinator"]
        assert type(setup_bermuda_entry.runtime_data.coordinator) is coordinator_module.BermudaDataUpdateCoordinator
        assert hass.services.has_service(DOMAIN, "reload_code")
        assert hass.services.has_service(DOMAIN, "dump_devices")
        after = hass.services.async_services_for_domain(DOMAIN)
        # Every action is registered again by the new code, not left on the old module's handlers.
        assert set(after) == set(before)
        assert all(after[name] is not before[name] for name in before)
    finally:
        # Later tests patch by module path, so put the original modules back.
        for name in [n for n in sys.modules if n.startswith("custom_components.bermuda")]:
            del sys.modules[name]
        sys.modules.update(old)
        sys.modules["custom_components"].bermuda = old["custom_components.bermuda"]
        config_entries.HANDLERS[DOMAIN] = old_flow  # the re-import registered its own flow class


async def test_reload_clears_only_marketplaces_running_version_repairs(hass, monkeypatch):
    mod = sys.modules["custom_components.bermuda"]
    monkeypatch.setattr(mod, "_CODE_VERSION", "1.2.3")
    for domain, issue_id, issue_domain in (
        ("marketplace", "restart_required_1_tags/1.2.3", "bermuda"),
        ("marketplace", "restart_required_2_tags/v1.2.3", "bermuda"),
        ("marketplace", "restart_required_3_tags/1.2.4", "bermuda"),
        ("marketplace", "restart_required_4_tags/1.2.3", "ssh"),
        ("marketplace", "critical_x/1.2.3", "bermuda"),
        ("bermuda", "restart_required_x/1.2.3", "bermuda"),
    ):
        ir.async_create_issue(
            hass,
            domain,
            issue_id,
            is_fixable=False,
            issue_domain=issue_domain,
            severity=ir.IssueSeverity.WARNING,
            translation_key="x",
        )
    hass.data[f"{DOMAIN}_hot_reload"] = {"requirements": mod._REQUIREMENTS}
    mod._clear_restart_repairs(hass)
    assert set(ir.async_get(hass).issues) == {
        ("marketplace", "restart_required_3_tags/1.2.4"),
        ("marketplace", "restart_required_4_tags/1.2.3"),
        ("marketplace", "critical_x/1.2.3"),
        ("bermuda", "restart_required_x/1.2.3"),
    }


def test_code_version_is_the_manifest_version():
    mod = sys.modules["custom_components.bermuda"]
    manifest = json.loads((Path(mod.__file__).parent / "manifest.json").read_text())
    assert mod._CODE_VERSION == manifest["version"]


async def test_reload_code_sets_the_earlier_entries_up_again_after_a_refused_unload(
    hass: HomeAssistant, bypass_get_data, setup_bermuda_entry: MockConfigEntry
):
    """One entry that will not unload leaves the old code in place and the others running."""
    import pytest
    from homeassistant.exceptions import HomeAssistantError

    refuser = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, entry_id="refuser", title="Refuser")
    refuser.add_to_hass(hass)
    old = sys.modules["custom_components.bermuda"]
    real_unload = hass.config_entries.async_unload

    async def unload(entry_id):
        return False if entry_id == "refuser" else await real_unload(entry_id)

    with (
        patch.object(hass.config_entries, "async_entries", return_value=[setup_bermuda_entry, refuser]),
        patch.object(hass.config_entries, "async_unload", unload),
        pytest.raises(HomeAssistantError, match="Refuser did not unload"),
    ):
        await hass.services.async_call(DOMAIN, "reload_code", {}, blocking=True)
    assert setup_bermuda_entry.state == ConfigEntryState.LOADED
    assert sys.modules["custom_components.bermuda"] is old


PKG = "custom_components.bermuda"


@pytest.fixture
async def loaded_entry(hass: HomeAssistant, bypass_get_data, setup_bermuda_entry: MockConfigEntry):
    """The set-up entry, with the manufacturer yaml stood in for (as in the reload test above)."""
    real_open = Path.open
    with (
        patch.object(
            Path,
            "open",
            lambda path, *a, **kw: io.StringIO() if path.suffix == ".yaml" else real_open(path, *a, **kw),
        ),
        patch("yaml.load", return_value={"uuids": [], "company_identifiers": []}),
    ):
        yield setup_bermuda_entry


# reload_code: rollback, refusing overlaps, the restart guard (the behaviour of ha-hot-reload).


@pytest.fixture
def keep_code():
    """Put the original modules and config flow handler back after a test that swaps them."""
    saved = {n: m for n, m in sys.modules.items() if n.startswith(PKG)}
    flow = config_entries.HANDLERS.get(DOMAIN)
    yield
    for name in [n for n in sys.modules if n.startswith(PKG)]:
        del sys.modules[name]
    sys.modules.update(saved)
    setattr(sys.modules[PKG.rpartition(".")[0]], PKG.rpartition(".")[2], saved[PKG])
    config_entries.HANDLERS[DOMAIN] = flow


async def _call(hass) -> None:
    await hass.services.async_call(DOMAIN, "reload_code", {}, blocking=True)
    await hass.async_block_till_done()


def _events(hass) -> list[dict]:
    events: list[dict] = []
    hass.bus.async_listen("hot_reload", lambda e: events.append(e.data))
    return events


def _refuse_unload(hass, entry_id: str, when=lambda: True, failure=False):
    """Make async_unload return False (or raise `failure`) for one entry."""
    real = hass.config_entries.async_unload

    async def unload(eid, *args, **kwargs):
        if eid == entry_id and when():
            if isinstance(failure, Exception):
                raise failure
            return failure
        return await real(eid, *args, **kwargs)

    return patch.object(hass.config_entries, "async_unload", unload)


def _fail_setup_once(hass):
    """Make the first async_setup fail the way a new code's broken setup does."""
    real_setup = ConfigEntries.async_setup
    calls = []

    async def setup(self, entry_id, *args, **kwargs):
        calls.append(entry_id)
        if len(calls) == 1:
            self.async_get_entry(entry_id)._async_set_state(hass, ConfigEntryState.SETUP_ERROR, "boom")
            return False
        return await real_setup(self, entry_id, *args, **kwargs)

    return patch.object(ConfigEntries, "async_setup", setup)


def _fail_import_after_flow(*_args) -> None:
    """A new code whose config_flow imports (and registers its handler) and then fails."""
    importlib.import_module(f"{PKG}.config_flow")
    raise ImportError("boom")


async def test_reload_code_fires_an_event_with_both_versions(hass, loaded_entry, keep_code):
    events = _events(hass)
    await _call(hass)
    version = sys.modules[PKG]._CODE_VERSION
    assert events == [
        {
            "domain": DOMAIN,
            "ok": True,
            "version": version,
            "previous_version": version,
            "error": None,
        }
    ]


async def test_an_import_error_puts_the_previous_code_back(hass, loaded_entry, keep_code):
    old = sys.modules[PKG]
    old_flow = config_entries.HANDLERS[DOMAIN]
    events = _events(hass)
    with (
        patch.object(old, "_import_code", _fail_import_after_flow),
        pytest.raises(HomeAssistantError, match="previous code is running again"),
    ):
        await _call(hass)
    await hass.async_block_till_done()

    assert loaded_entry.state is ConfigEntryState.LOADED
    assert sys.modules[PKG] is old
    assert config_entries.HANDLERS[DOMAIN] is old_flow  # the new flow class was swapped out again
    assert [(e["ok"], e["version"] == e["previous_version"]) for e in events] == [(False, True)]
    assert hass.services.has_service(DOMAIN, "reload_code")
    await _call(hass)  # not latched: the action works again


async def test_a_rollback_removes_a_handler_that_was_not_registered(hass, loaded_entry, keep_code):
    real_get = config_entries.HANDLERS.get
    with (  # the snapshot sees none, so the rollback removes the class the import registered
        patch.object(config_entries.HANDLERS, "get", lambda k, d=None: None if k == DOMAIN else real_get(k, d)),
        patch.object(sys.modules[PKG], "_import_code", _fail_import_after_flow),
        pytest.raises(HomeAssistantError),
    ):
        await _call(hass)
    assert DOMAIN not in config_entries.HANDLERS


async def test_a_setup_error_puts_the_previous_code_back(hass, loaded_entry, keep_code):
    old = sys.modules[PKG]
    with _fail_setup_once(hass), pytest.raises(HomeAssistantError, match="did not set up"):
        await _call(hass)

    assert loaded_entry.state is ConfigEntryState.LOADED
    assert sys.modules[PKG] is old


def test_syntax_error_names_the_file_and_line(tmp_path):
    module = sys.modules[PKG]
    (tmp_path / "__init__.py").write_text("x = 1\n")
    with patch.object(module, "__file__", str(tmp_path / "__init__.py")):
        assert module._syntax_error() is None
        (tmp_path / "bad.py").write_text("x = 1\ndef (:\n")
        assert module._syntax_error().startswith("bad.py line 2: ")


async def test_a_syntax_error_unloads_nothing(hass, loaded_entry, keep_code):
    old = sys.modules[PKG]
    events = _events(hass)
    with (
        patch.object(old, "_syntax_error", lambda: "x.py line 3: bad"),
        pytest.raises(HomeAssistantError, match=r"not reloaded: x.py line 3"),
    ):
        await _call(hass)
    await hass.async_block_till_done()

    assert loaded_entry.state is ConfigEntryState.LOADED
    assert sys.modules[PKG] is old
    assert [e["ok"] for e in events] == [False]


async def test_overlapping_reloads_are_refused(hass, loaded_entry):
    hass.data[f"{DOMAIN}_reloading"] = True  # as while another call imports
    with pytest.raises(HomeAssistantError, match="already reloading"):
        await _call(hass)
    assert loaded_entry.state is ConfigEntryState.LOADED


async def test_a_refused_unload_sets_the_earlier_entries_up_again(hass, loaded_entry, keep_code):
    second = MockConfigEntry(domain=DOMAIN, title="Second", entry_id="second_entry_id")
    second.add_to_hass(hass)
    old = sys.modules[PKG]
    with (
        _refuse_unload(hass, second.entry_id),
        pytest.raises(HomeAssistantError, match="Second did not unload"),
    ):
        await _call(hass)

    assert loaded_entry.state is ConfigEntryState.LOADED
    assert sys.modules[PKG] is old
    with pytest.raises(HomeAssistantError, match="last rollback left"):
        await _call(hass)  # latched: the stuck entry may be partly torn down


async def test_a_refused_unload_names_entries_that_stay_down(hass, loaded_entry, keep_code):
    second = MockConfigEntry(domain=DOMAIN, title="Second", entry_id="second_entry_id")
    second.add_to_hass(hass)
    real_setup = hass.config_entries.async_setup

    async def setup(eid, *args, **kwargs):
        if eid == loaded_entry.entry_id:
            raise RuntimeError("boom")
        return await real_setup(eid, *args, **kwargs)

    with (
        _refuse_unload(hass, second.entry_id),
        patch.object(hass.config_entries, "async_setup", setup),
        pytest.raises(HomeAssistantError, match="did not set up again either"),
    ):
        await _call(hass)


async def test_entities_left_after_an_unload_block_the_swap(hass, loaded_entry, keep_code):
    old = sys.modules[PKG]
    leftover = SimpleNamespace(config_entry=loaded_entry, entities={"sensor.x": object()})
    with (
        patch.object(old, "async_get_platforms", lambda *a: [leftover]),
        pytest.raises(HomeAssistantError, match="left entities behind"),
    ):
        await _call(hass)

    assert sys.modules[PKG] is old
    with pytest.raises(HomeAssistantError, match="last rollback left"):
        await _call(hass)


@pytest.mark.parametrize("failure", [False, OperationNotAllowed("nope")])
async def test_a_refused_unload_in_the_rollback_keeps_the_new_code_and_guards(hass, loaded_entry, keep_code, failure):
    old = sys.modules[PKG]
    swapped = []

    def fail(*_args) -> None:
        swapped.append(True)
        raise ImportError("boom")

    with (
        patch.object(old, "_import_code", fail),
        _refuse_unload(hass, loaded_entry.entry_id, lambda: bool(swapped), failure),
        pytest.raises(HomeAssistantError, match="did not unload, so the previous code was not"),
    ):
        await _call(hass)

    with pytest.raises(HomeAssistantError, match="last rollback left"):
        await _call(hass)  # the guard replaced the candidate's handler


async def test_failed_platform_cleanup_in_the_rollback_keeps_the_new_code(hass, loaded_entry, keep_code):
    old = sys.modules[PKG]
    leftover = SimpleNamespace(config_entry=loaded_entry, domain="sensor", entities={"sensor.x": object()})

    real_unload = hass.config_entries.async_forward_entry_unload

    async def forward_unload(*args):
        if loaded_entry.state is ConfigEntryState.SETUP_ERROR:  # the rollback's own cleanup
            raise RuntimeError("cannot unload")
        return await real_unload(*args)

    def platforms(*_args):  # the new code's platform is up once its setup has failed
        return [leftover] if loaded_entry.state is ConfigEntryState.SETUP_ERROR else []

    with (
        _fail_setup_once(hass),
        patch.object(old, "async_get_platforms", platforms),
        patch.object(hass.config_entries, "async_forward_entry_unload", forward_unload),
        pytest.raises(HomeAssistantError, match="did not unload"),
    ):
        await _call(hass)

    with pytest.raises(HomeAssistantError, match="last rollback left"):
        await _call(hass)


async def test_an_entry_removed_during_the_reload_is_skipped(hass, loaded_entry, keep_code):
    other = MockConfigEntry(domain=DOMAIN, title="Second", entry_id="second_entry_id")
    other.add_to_hass(hass)
    real_setup = hass.config_entries.async_setup

    async def setup(entry_id, *args, **kwargs):
        if entry_id == loaded_entry.entry_id:  # first to be set up: the other goes away meanwhile
            await hass.config_entries.async_remove(other.entry_id)
        return await real_setup(entry_id, *args, **kwargs)

    with patch.object(hass.config_entries, "async_setup", setup):
        await _call(hass)

    assert hass.config_entries.async_get_entry(other.entry_id) is None
    assert loaded_entry.state is ConfigEntryState.LOADED


async def test_a_setup_that_raises_after_the_swap_puts_the_previous_code_back(hass, loaded_entry, keep_code):
    old = sys.modules[PKG]
    real_setup = hass.config_entries.async_setup
    raised = []

    async def setup(entry_id, *args, **kwargs):
        if not raised:  # the new code's setup call
            raised.append(True)
            raise OperationNotAllowed("state changed")
        return await real_setup(entry_id, *args, **kwargs)

    with (
        patch.object(hass.config_entries, "async_setup", setup),
        pytest.raises(HomeAssistantError, match="previous code is running again"),
    ):
        await _call(hass)

    assert sys.modules[PKG] is old
    assert loaded_entry.state is ConfigEntryState.LOADED


# The Marketplace's "Restart required" repair.


def _repair(hass, version: str, issue_domain: str = DOMAIN) -> str:
    issue_id = f"restart_required_{issue_domain}/{version}"
    ir.async_create_issue(
        hass,
        "marketplace",
        issue_id,
        is_fixable=True,
        issue_domain=issue_domain,
        severity=ir.IssueSeverity.WARNING,
        translation_key="restart_required",
    )
    return issue_id


def _repairs(hass) -> set[str]:
    return {i for (d, i) in ir.async_get(hass).issues if d == "marketplace"}


async def test_an_update_with_no_python_change_clears_its_repair(hass, loaded_entry):
    other = _repair(hass, "9.9.9", issue_domain="someone_else")
    issue = _repair(hass, "9.9.9")
    await hass.async_block_till_done()
    assert _repairs(hass) == {other}  # another integration's repair is left alone
    assert issue not in _repairs(hass)


async def test_a_repair_for_changed_code_waits(hass, loaded_entry):
    with patch.object(sys.modules[PKG], "_RUNNING_CODE", "changed"):
        issue = _repair(hass, "9.9.9")
        await hass.async_block_till_done()
    assert issue in _repairs(hass)


async def test_a_repair_is_left_when_the_code_cannot_be_hashed(hass, loaded_entry):
    with patch.object(sys.modules[PKG], "_RUNNING_CODE", None):
        issue = _repair(hass, "9.9.9")
        await hass.async_block_till_done()
    assert issue in _repairs(hass)


def test_code_signature_is_none_when_a_file_cannot_be_read():
    with patch.object(Path, "read_bytes", side_effect=OSError):
        assert sys.modules[PKG]._code_signature() is None


async def test_one_listener_and_it_goes_with_the_last_entry(hass, loaded_entry):
    data = hass.data[f"{DOMAIN}_hot_reload"]
    assert "unsub" in data
    other = MockConfigEntry(domain=DOMAIN, title="Second", entry_id="second_entry_id")
    sys.modules[PKG]._unload_entry_done(hass, other)  # the loaded entry is still there
    assert "unsub" in data
    assert await hass.config_entries.async_unload(loaded_entry.entry_id)
    await hass.async_block_till_done()
    assert "unsub" not in data


async def test_a_second_entry_setup_keeps_the_one_listener(hass, loaded_entry):
    data = hass.data[f"{DOMAIN}_hot_reload"]
    unsub = data["unsub"]
    await sys.modules[PKG]._async_setup_entry_done(hass)
    assert data["unsub"] is unsub


async def test_a_failed_unload_keeps_listening(hass, loaded_entry):
    async def refuse(*_args):
        return False

    with patch.object(hass.config_entries, "async_unload_platforms", refuse):
        assert not await sys.modules[PKG].async_unload_entry(hass, loaded_entry)
    assert "unsub" in hass.data[f"{DOMAIN}_hot_reload"]


def _manifest(**changes):
    """Make the package's manifest.json read back with `changes`, as an update would leave it."""
    real = Path.read_text

    def read_text(self, *args, **kwargs):
        text = real(self, *args, **kwargs)
        if self.name == "manifest.json" and self.parent.name == PKG.rpartition(".")[2]:
            return json.dumps(json.loads(text) | changes)
        return text

    return patch.object(Path, "read_text", read_text)


async def test_a_rollback_leaves_the_restart_repair(hass, loaded_entry, keep_code):
    MockConfigEntry(domain=DOMAIN, title="Second", entry_id="second_entry_id").add_to_hass(hass)
    with patch.object(sys.modules[PKG], "_RUNNING_CODE", "changed"):  # so it is not cleared at once
        waiting = _repair(hass, sys.modules[PKG]._CODE_VERSION)
        await hass.async_block_till_done()
    real_setup = ConfigEntries.async_setup

    async def setup(self, entry_id, *args, **kwargs):
        if entry_id == "second_entry_id":  # the second entry's setup fails on the new code
            self.async_get_entry(entry_id)._async_set_state(hass, ConfigEntryState.SETUP_ERROR, "boom")
            return False
        return await real_setup(self, entry_id, *args, **kwargs)

    with (
        patch.object(ConfigEntries, "async_setup", setup),
        pytest.raises(HomeAssistantError),
    ):
        await _call(hass)
    assert waiting in _repairs(hass)


@pytest.mark.parametrize("text", ["{", "[]"])
def test_an_unreadable_manifest_gives_no_signature(text):
    real = Path.read_text

    def read_text(self, *args, **kwargs):
        return text if self.name == "manifest.json" else real(self, *args, **kwargs)

    with patch.object(Path, "read_text", read_text):
        assert sys.modules[PKG]._code_signature() is None
        assert sys.modules[PKG]._requirements() is None


async def test_a_repair_raised_during_the_check_is_not_cleared(hass, loaded_entry):
    with patch.object(sys.modules[PKG], "_RUNNING_CODE", "changed"):
        first = _repair(hass, "1.0.1")
        await hass.async_block_till_done()
    late: list[str] = []
    real = hass.async_add_executor_job

    def job(func, *args):  # a future, as the real one returns
        return asyncio.ensure_future(run(func, *args))

    async def run(func, *args):
        result = await real(func, *args)
        late.append(_repair(hass, "9.9.9"))  # raised while the check ran
        return result

    with patch.object(hass, "async_add_executor_job", job):
        await sys.modules[PKG]._async_clear_if_same_code(hass)

    assert _repairs(hass) == set(late)
    assert first not in _repairs(hass)


async def test_changed_requirements_leave_the_restart_repair(hass, loaded_entry):
    with patch.object(sys.modules[PKG], "_requirements", lambda: ["some-new-package==1.0"]):
        waiting = _repair(hass, "1.0.1")
        await hass.async_block_till_done()
    assert waiting in _repairs(hass)


async def test_a_reload_with_new_requirements_leaves_the_restart_repair(hass, loaded_entry, keep_code):
    with _manifest(version="2.0.0", requirements=["some-new-package==1.0"]):
        with patch.object(sys.modules[PKG], "_RUNNING_CODE", "changed"):
            waiting = _repair(hass, "v2.0.0")
            await hass.async_block_till_done()
        await _call(hass)
        assert loaded_entry.state is ConfigEntryState.LOADED
        assert waiting in _repairs(hass)  # the new package is installed only by a restart
        # A later entry setup (a retrying one that finally loads) keeps it too.
        await sys.modules[PKG]._async_setup_entry_done(hass)
        assert waiting in _repairs(hass)


async def test_a_reload_sweeps_a_frontend_only_repair_raised_during_it(hass, loaded_entry, keep_code):
    real_setup = hass.config_entries.async_setup

    async def setup(entry_id, *args, **kwargs):
        _repair(hass, "1.0.1")  # raised while the new code is being set up
        return await real_setup(entry_id, *args, **kwargs)

    with patch.object(hass.config_entries, "async_setup", setup):
        await _call(hass)

    assert _repairs(hass) == set()


async def test_a_check_started_before_a_reload_does_not_clear_during_it(hass, loaded_entry):
    module = sys.modules[PKG]
    with patch.object(module, "_RUNNING_CODE", "changed"):
        waiting = _repair(hass, "1.0.1")
        await hass.async_block_till_done()
    real = hass.async_add_executor_job

    def job(func, *args):  # a future, as the real one returns
        return asyncio.ensure_future(run(func, *args))

    async def run(func, *args):
        result = await real(func, *args)
        hass.data[f"{DOMAIN}_reloading"] = True  # a reload begins while the check runs
        return result

    with patch.object(hass, "async_add_executor_job", job):
        await module._async_clear_if_same_code(hass)
    hass.data.pop(f"{DOMAIN}_reloading", None)

    assert waiting in _repairs(hass)
    assert hass.data[f"{DOMAIN}_hot_reload"].pop("recheck")


async def test_a_repair_raised_during_the_reload_is_checked_again(hass, loaded_entry):
    hass.data[f"{DOMAIN}_reloading"] = True  # as while a reload runs
    waiting = _repair(hass, "1.0.1")
    await hass.async_block_till_done()
    assert waiting in _repairs(hass)  # left to the reload's own check
    hass.data.pop(f"{DOMAIN}_reloading")


async def test_a_repair_raised_during_the_final_check_is_checked_again(hass, loaded_entry, keep_code):
    real = hass.async_add_executor_job
    late: list[str] = []

    def job(func, *args):  # a future, as the real one returns
        return asyncio.ensure_future(run(func, *args))

    async def run(func, *args):
        result = await real(func, *args)
        if getattr(func, "__name__", "") == "read" and not late:
            late.append(_repair(hass, "1.0.1"))  # during the reload's own check
        return result

    with patch.object(hass, "async_add_executor_job", job):
        await _call(hass)

    assert _repairs(hass) == set()


async def test_a_reload_with_no_entries_to_set_up_still_succeeds(hass, loaded_entry, keep_code):
    await hass.config_entries.async_set_disabled_by(loaded_entry.entry_id, config_entries.ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    await _call(hass)
    assert loaded_entry.state is ConfigEntryState.NOT_LOADED


async def test_reload_replaces_the_integration_record_and_a_rollback_restores_it(hass, loaded_entry, keep_code):
    from homeassistant.loader import DATA_INTEGRATIONS

    old_record = hass.data[DATA_INTEGRATIONS][DOMAIN]

    with (
        patch.object(sys.modules[PKG], "_import_code", _fail_import_after_flow),
        pytest.raises(HomeAssistantError, match="previous code is running again"),
    ):
        await _call(hass)
    assert hass.data[DATA_INTEGRATIONS][DOMAIN] is old_record  # rolled back

    await _call(hass)
    assert hass.data[DATA_INTEGRATIONS][DOMAIN] is not old_record  # rescanned from disk


async def test_reload_is_refused_when_home_assistant_rejects_the_files(hass, loaded_entry, keep_code):
    old = sys.modules[PKG]

    async def none_found(hass):
        return {}

    with (
        patch.object(sys.modules[PKG], "async_get_custom_components", none_found),
        pytest.raises(HomeAssistantError, match="does not accept the files"),
    ):
        await _call(hass)
    assert sys.modules[PKG] is old
    assert loaded_entry.state is ConfigEntryState.LOADED
