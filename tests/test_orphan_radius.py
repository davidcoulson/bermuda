"""Per-proxy max radius lives in options; old number entities migrate and clean up after themselves."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from custom_components.bermuda import _migrate_radius_entities
from custom_components.bermuda.const import CONF_SCANNER_RADII
from custom_components.bermuda.coordinator import BermudaDataUpdateCoordinator


class _Scanner(SimpleNamespace):
    __hash__ = object.__hash__


def _scanner(**kw):
    base = {
        "address": "aa:aa",
        "unique_id": "aa:aa",
        "address_ble_mac": None,
        "address_wifi_mac": None,
        "max_radius": 0,
    }
    s = _Scanner(**{**base, **kw})
    s.set_max_radius = lambda v: setattr(s, "max_radius", v or 0)
    return s


def test_options_radius_applied_by_any_known_id():
    a = _scanner(address="aa:aa", unique_id="ww:ww", address_wifi_mac="ww:ww")
    b = _scanner(address="bb:bb", unique_id="bb:bb")
    coord = SimpleNamespace(_scanners={a, b}, options={CONF_SCANNER_RADII: {"WW:WW": 3.5}})
    BermudaDataUpdateCoordinator._apply_scanner_radii(coord)
    assert (a.max_radius, b.max_radius) == (3.5, 0)
    coord.options[CONF_SCANNER_RADII] = {}
    BermudaDataUpdateCoordinator._apply_scanner_radii(coord)
    assert a.max_radius == 0


def _run_migration(entities, values, scanners, remaining_for_device):
    ent_reg, dev_reg, hass = MagicMock(), MagicMock(), MagicMock()
    entry = SimpleNamespace(
        entry_id="e",
        options={},
        runtime_data=SimpleNamespace(coordinator=SimpleNamespace(get_scanners=scanners, options={})),
    )
    with (
        patch("custom_components.bermuda.er.async_get", return_value=ent_reg),
        patch("custom_components.bermuda.dr.async_get", return_value=dev_reg),
        patch("custom_components.bermuda.er.async_entries_for_config_entry", return_value=entities),
        patch("custom_components.bermuda._bermuda_owned_untracked", return_value=True),
        patch(
            "custom_components.bermuda.er.async_entries_for_device",
            side_effect=lambda _r, d, **_k: remaining_for_device[d],
        ),
        patch("custom_components.bermuda._entity_number", side_effect=lambda _h, e: values[e]),
    ):
        _migrate_radius_entities(hass, entry)
    return hass, ent_reg, dev_reg, entry


def _ent(eid, uid, dev):
    return SimpleNamespace(entity_id=eid, unique_id=uid, device_id=dev)


def test_migration_keeps_value_across_id_change_and_sweeps_only_emptied_devices():
    # Entity was made under the old wifi mac; the scanner now answers to a new ble address.
    scanner = _scanner(address="new:ble", unique_id="new:ble", address_wifi_mac="old:wifi")
    ents = [
        _ent("number.set", "old:wifi_max_radius", "d1"),
        _ent("number.unset", "cc:cc_max_radius", "d2"),
        _ent("number.keep", "dd:dd_ref_power", "d3"),
    ]
    values = {"number.set": 4.0, "number.unset": 0}
    hass, ent_reg, dev_reg, entry = _run_migration(ents, values, {scanner}, {"d1": [], "d2": []})
    assert hass.config_entries.async_update_entry.call_args.kwargs["options"][CONF_SCANNER_RADII] == {"new:ble": 4.0}
    assert {c.args[0] for c in ent_reg.async_remove.call_args_list} == {"number.set", "number.unset"}
    assert {c.args[0] for c in dev_reg.async_remove_device.call_args_list} == {"d1", "d2"}


def test_sweep_spares_devices_that_still_have_entities():
    hass, _e, dev_reg, _entry = _run_migration(
        [_ent("number.r", "aa_max_radius", "d1")], {"number.r": 0}, set(), {"d1": [object()]}
    )
    dev_reg.async_remove_device.assert_not_called()
    hass.config_entries.async_update_entry.assert_not_called()


def test_restore_cache_lookup_new_and_old_api():
    from custom_components.bermuda import _entity_number

    stored = SimpleNamespace(extra_data=None, state=SimpleNamespace(state="7.5", entity_id="number.r"))
    hass = MagicMock()
    hass.states.get.return_value = None
    for data in (
        SimpleNamespace(async_get_stored_state=lambda eid: stored),
        SimpleNamespace(async_get_stored_states=lambda: [stored]),
        SimpleNamespace(last_states={"number.r": stored}),
        SimpleNamespace(last_states_by_entity_id={"number.r": stored}),  # HA 2026.11
    ):
        with patch("custom_components.bermuda.restore_state.async_get", return_value=data):
            assert _entity_number(hass, "number.r") == 7.5


def test_device_cleanup_never_touches_foreign_or_tracked_devices():
    from custom_components.bermuda import _bermuda_owned_untracked
    from custom_components.bermuda.const import DOMAIN

    entry = SimpleNamespace(
        entry_id="e",
        runtime_data=SimpleNamespace(
            coordinator=SimpleNamespace(
                devices={"aa": SimpleNamespace(is_scanner=True), "tt": SimpleNamespace(is_scanner=False)}
            )
        ),
    )

    def dev(ids, owners):
        return SimpleNamespace(identifiers=ids, config_entries=owners)

    assert _bermuda_owned_untracked(dev({(DOMAIN, "aa")}, {"e"}), entry)
    assert not _bermuda_owned_untracked(dev({(DOMAIN, "tt")}, {"e"}), entry)  # tracked
    assert not _bermuda_owned_untracked(dev({(DOMAIN, "aa"), ("private_ble_device", "x")}, {"e"}), entry)  # composite
    assert not _bermuda_owned_untracked(dev({(DOMAIN, "aa")}, {"e", "esphome"}), entry)  # shared


def test_form_merge_keeps_offline_and_clears_on_zero():
    from custom_components.bermuda.util import merge_scanner_radius

    s = _scanner(address="aa:aa", unique_id="ww:ww")
    radii = {"ww:ww": 3.0, "offline": 5.0}
    assert merge_scanner_radius(radii, s, 4.0) == {"offline": 5.0, "aa:aa": 4.0}
    assert merge_scanner_radius(radii, s, 0) == {"offline": 5.0}
