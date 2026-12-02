"""Scanner radius controls must not leave an empty device per proxy."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from homeassistant.helpers.entity_registry import RegistryEntryDisabler

from custom_components.bermuda import _remove_orphan_radius_entities
from custom_components.bermuda.number import _radius_entity_wanted


def test_orphan_radius_entity_and_empty_device_are_removed():
    radius = SimpleNamespace(entity_id="number.p", unique_id="aa_max_radius", disabled_by=RegistryEntryDisabler.INTEGRATION)
    keep = SimpleNamespace(entity_id="number.q", unique_id="bb_max_radius", disabled_by=None)
    ent_reg, dev_reg = MagicMock(), MagicMock()
    empty, used = SimpleNamespace(id="d1"), SimpleNamespace(id="d2")
    entry = SimpleNamespace(entry_id="e")
    with (
        patch("custom_components.bermuda.er.async_get", return_value=ent_reg),
        patch("custom_components.bermuda.dr.async_get", return_value=dev_reg),
        patch("custom_components.bermuda.er.async_entries_for_config_entry", return_value=[radius, keep]),
        patch("custom_components.bermuda.dr.async_entries_for_config_entry", return_value=[empty, used]),
        patch("custom_components.bermuda.er.async_entries_for_device", side_effect=lambda _r, i, **_k: [] if i == "d1" else [keep]),
    ):
        _remove_orphan_radius_entities(MagicMock(), entry)
    ent_reg.async_remove.assert_called_once_with("number.p")
    dev_reg.async_update_device.assert_called_once_with("d1", remove_config_entry_id="e")


def test_radius_entity_only_when_enabled_in_registry():
    ent_reg = MagicMock()
    scanner = SimpleNamespace(unique_id="aa")
    with patch("custom_components.bermuda.number.er.async_get", return_value=ent_reg):
        ent_reg.async_get_entity_id.return_value = None
        assert not _radius_entity_wanted(MagicMock(), scanner)
        ent_reg.async_get_entity_id.return_value = "number.p"
        ent_reg.async_get.return_value = SimpleNamespace(disabled=True)
        assert not _radius_entity_wanted(MagicMock(), scanner)
        ent_reg.async_get.return_value = SimpleNamespace(disabled=False)
        assert _radius_entity_wanted(MagicMock(), scanner)
