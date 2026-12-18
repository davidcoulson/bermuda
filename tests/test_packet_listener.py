"""Packet listener (CONF_PACKET_LISTENER): a copy of every raw advert batch from each ESPHome proxy."""

import logging
import time
from functools import partial
from types import SimpleNamespace
from unittest.mock import patch

from bleak.backends.device import BLEDevice
from homeassistant.config_entries import ConfigEntryState
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.bermuda.bermuda_advert as ba
import custom_components.bermuda.packet_listener as pl
from custom_components.bermuda.const import (
    CONF_DEVICES,
    CONF_FAST_SAMPLING_INTERVAL,
    CONF_PACKET_LISTENER,
    DOMAIN,
    NAME,
)
from custom_components.bermuda.packet_listener import PacketListener

from .bench_cycle import FakeScanner, _adv
from .const import MOCK_CONFIG
from .test_fast_sampling import OPTS, _adv_data, _Rig

TRACKED = "D2:00:00:00:00:01"
UNTRACKED = "D2:00:00:00:00:02"
PROXY = "CC:8D:A2:00:00:01"


class FakeBatch:
    """Stands in for aioesphomeapi's BluetoothLERawAdvertisementsResponse."""

    def __init__(self, *packets):
        self.advertisements = [SimpleNamespace(address=int(a.replace(":", ""), 16), rssi=r) for a, r in packets]


class FakeConnection:
    """The two things the listener uses of aioesphomeapi's APIConnection."""

    def __init__(self):
        self.handlers: dict[type, set] = {}

    def add_message_callback(self, on_message, msg_types):
        for msg_type in msg_types:
            self.handlers.setdefault(msg_type, set()).add(on_message)
        return partial(self._remove, on_message, msg_types)

    def _remove(self, on_message, msg_types):
        for msg_type in msg_types:
            self.handlers[msg_type].discard(on_message)

    def count(self):
        return sum(len(h) for h in self.handlers.values())

    def deliver(self, batch):
        for handler in list(self.handlers.get(type(batch), ())):
            handler(batch)


ESPHOME_ENTRIES: list = []


@pytest.fixture(autouse=True)
def fake_esphome_entries():
    """ESPHome config entries as the listener reads them (a real one would make HA load ESPHome)."""
    ESPHOME_ENTRIES.clear()
    with (
        patch.object(PacketListener, "_esphome_entries", lambda self: list(ESPHOME_ENTRIES)),
        patch.object(pl, "raw_advertisements_type", return_value=FakeBatch),
    ):
        yield


def _esphome_entry(hass, connection, source=PROXY, entry_id="proxy1"):
    entry = SimpleNamespace(
        entry_id=entry_id,
        title=entry_id,
        state=ConfigEntryState.LOADED,
        runtime_data=SimpleNamespace(
            client=SimpleNamespace(_connection=connection),
            device_info=SimpleNamespace(bluetooth_mac_address=source, mac_address="AA:AA:AA:AA:AA:AA"),
        ),
    )
    ESPHOME_ENTRIES.append(entry)
    return entry


def _coordinator_with_scanner(entry):
    coordinator = entry.runtime_data.coordinator
    coordinator._waitingfor_load_manufacturer_ids = False
    coordinator.options[CONF_FAST_SAMPLING_INTERVAL] = 0.25
    coordinator.options[CONF_DEVICES] = [TRACKED]
    scanner = FakeScanner(PROXY)
    coordinator._get_or_create_device(scanner.source).async_as_scanner_init(scanner)
    coordinator._refresh_scanners = lambda force=False: None
    coordinator._apply_scanner_radii = lambda: None
    coordinator._hascanners = [scanner]
    return coordinator, scanner


def _hear(scanner, address, rssi, stamp, mfr=b"\x10\x05\x01\x18\x00\x00\x00"):
    scanner.hear(address, BLEDevice(address, None, {}), _adv(rssi, mfr=mfr), stamp)


# --- the advert: listener readings and the poll's hand-off -------------------------


def test_packets_in_one_batch_are_each_a_reading_and_the_poll_adds_none():
    rig = _Rig(OPTS | {CONF_FAST_SAMPLING_INTERVAL: 0.25})
    rig.hear(-60, 1000.0)
    advert = rig.advert
    assert advert.add_packet(-61, 1000.5)
    assert advert.add_packet(-62, 1000.5)  # same batch, own reading
    assert advert.hist_rssi[:3] == [-62, -61, -60]
    assert advert.hist_stamp[:3] == [1000.5, 1000.5, 1000.0]
    assert advert.new_stamp == 1000.5

    # habluetooth stamped the same batch a clock tick earlier: no second reading, but the
    # advert's other fields are read once.
    rig.scanner.async_as_scanner_get_stamp.return_value = 1000.496
    data = _adv_data(-62)
    data = data._replace(manufacturer_data={76: b"\x12\x19"})
    advert.update_advertisement(data, rig.scanner)
    assert advert.hist_rssi[:3] == [-62, -61, -60]
    assert advert.manufacturer_data[0] == {76: b"\x12\x19"}
    stale = advert.stale_update_count
    advert.update_advertisement(data, rig.scanner)  # the same stamp again: nothing at all
    assert advert.stale_update_count == stale + 1

    # The listener ran first and a garbage-collection pause came before habluetooth's clock
    # read: still the same packet.
    assert advert.add_packet(-63, 1001.0)
    rig.scanner.async_as_scanner_get_stamp.return_value = 1001.6
    advert.update_advertisement(_adv_data(-63), rig.scanner)
    assert advert.hist_rssi[:2] == [-63, -62]

    # A packet the listener never saw (a proxy it is not attached to yet) is the poll's to take.
    rig.scanner.async_as_scanner_get_stamp.return_value = 1002.5
    advert.update_advertisement(_adv_data(-70), rig.scanner)
    assert advert.hist_rssi[0] == -70
    assert advert.hist_stamp[0] == 1002.5


def test_add_packet_refuses_bad_rssi_and_old_stamps():
    rig = _Rig(OPTS | {CONF_FAST_SAMPLING_INTERVAL: 0.25})
    rig.hear(-60, 1000.0)
    for rssi in (127, -127, 21, None):
        assert not rig.advert.add_packet(rssi, 1000.5)
    assert not rig.advert.add_packet(-61, 999.0)
    assert rig.advert.hist_rssi == [-60]
    assert rig.advert.packet_stamp == 0  # nothing taken: the poll path stays exactly as main's


def test_readings_sharing_the_cycle_tick_all_go_into_the_median():
    rig = _Rig(OPTS | {CONF_FAST_SAMPLING_INTERVAL: 0.25})
    rig.hear(-60, 1000.0)
    rig.calc()
    advert = rig.advert
    for rssi in (-62, -62, -90):  # one batch, stamped the same tick the cycle ran in
        assert advert.add_packet(rssi, 1000.0)
    assert advert._cycle_reading() == advert.hist_distance[1]  # the median: a -62 reading, not the -90


def test_a_burst_keeps_half_the_history_from_before_the_cycle():
    rig = _Rig(OPTS | {CONF_FAST_SAMPLING_INTERVAL: 0.25})
    for i in range(30):
        rig.hear(-60, 990.0 + i * 0.25)
    rig.calc()
    advert = rig.advert
    cap = ba.HIST_KEEP_COUNT * advert.hist_scale // 2
    taken = sum(advert.add_packet(-90, 1000.0) for _ in range(cap + 10))
    assert taken == cap
    assert advert.hist_stamp[cap] < 1000.0  # an older reference survives for the velocity gate
    rig.calc()
    assert advert.add_packet(-61, 1001.0)  # a new cycle: taking again


def test_a_burst_never_pushes_out_the_velocity_reference():
    rig = _Rig(OPTS | {CONF_FAST_SAMPLING_INTERVAL: 0.5})
    rig.hear(-60, 1000.0)
    rig.calc()
    advert = rig.advert
    keep = ba.HIST_KEEP_COUNT * advert.hist_scale
    for _ in range(keep // 2):
        advert.add_packet(-60, 1001.9)
    rig.calc()
    for _ in range(keep // 2):
        advert.add_packet(-90, 1002.4)
    newest = advert.hist_stamp[0]
    kept = advert.hist_stamp[: len(advert.hist_distance)]
    assert any(newest - st >= advert.velocity_min_dt for st in kept[1:])


def test_dumps_keep_mains_fields_with_fast_sampling_and_the_listener_off():
    rig = _Rig(OPTS | {CONF_FAST_SAMPLING_INTERVAL: 0.25})
    rig.hear(-60, 1000.0)
    rig.calc()
    dump = rig.advert.to_dict()
    assert "calc_stamp" in dump
    assert "fresh_readings" not in dump


def test_listener_off_leaves_the_advert_as_main():
    """No packet ever taken: no new attributes, same readings (test_fast_sampling's golden test covers the values)."""
    rig = _Rig(OPTS | {CONF_FAST_SAMPLING_INTERVAL: 0.25})
    rig.hear(-60, 1000.0)
    rig.hear(-61, 1000.0)
    rig.hear(-62, 1000.25)
    assert rig.advert.hist_rssi == [-62, -60]
    assert "packet_stamp" not in vars(rig.advert)
    assert "packet_until" not in vars(rig.advert)
    assert "meta_stamp" not in vars(rig.advert)


# --- the coordinator: attach, take, reconnect, unload, fall back -------------------


async def _attached(hass, entry, connection=None):
    coordinator, scanner = _coordinator_with_scanner(entry)
    connection = connection or FakeConnection()
    _esphome_entry(hass, connection)
    coordinator.packet_listener = listener = PacketListener(coordinator)
    _hear(scanner, TRACKED, -60, time.monotonic())
    coordinator._async_update_data_internal()
    coordinator._async_update_data_internal()
    assert connection.count() == 1
    return coordinator, scanner, connection, listener


async def test_packets_before_the_advert_exists_wait_for_it(hass, setup_bermuda_entry):
    coordinator, scanner, connection, listener = await _attached(hass, setup_bermuda_entry)
    device = coordinator._get_device(TRACKED)
    device.adverts.clear()  # pruned, or a proxy that has not heard it before

    stamp = time.monotonic() + 1
    with patch.object(pl, "monotonic_time_coarse", return_value=stamp):
        connection.deliver(FakeBatch((TRACKED, -61), (TRACKED, -62)))
    assert listener.diagnostics()["pairs_waiting_for_advert"] == 1

    # The poll makes the advert from habluetooth's copy of the batch's last packet.
    _hear(scanner, TRACKED, -62, stamp - 0.004)
    coordinator._async_fast_collect()
    coordinator._async_update_data_internal()
    advert = next(iter(device.adverts.values()))
    assert advert.hist_rssi == [-62, -61]
    assert listener.diagnostics()["pairs_waiting_for_advert"] == 0


async def test_pairs_the_listener_stops_hearing_go_back_to_the_poll(hass, setup_bermuda_entry):
    coordinator, scanner, connection, listener = await _attached(hass, setup_bermuda_entry)
    advert = next(iter(coordinator._get_device(TRACKED).adverts.values()))
    stamp = time.monotonic() + 1

    def listener_takes_one():
        with patch.object(pl, "monotonic_time_coarse", return_value=stamp):
            connection.deliver(FakeBatch((TRACKED, -61)))
        assert advert.packet_stamp == stamp

    # The proxy's entry unloads: its later packets are the poll's again at once.
    listener_takes_one()
    ESPHOME_ENTRIES[0].state = ConfigEntryState.NOT_LOADED
    listener.refresh()
    assert advert.packet_until == stamp + pl.PACKET_RELEASE_SLACK
    _hear(scanner, TRACKED, -78, stamp + 0.4)
    coordinator._async_fast_collect()
    assert advert.hist_rssi[0] == -78

    # The address leaves the tracked set.
    ESPHOME_ENTRIES[0].state = ConfigEntryState.LOADED
    listener.refresh()
    stamp += 2
    listener_takes_one()
    listener.set_addresses(frozenset())
    assert advert.packet_until == stamp + pl.PACKET_RELEASE_SLACK


def test_a_released_pair_never_counts_a_taken_packet_again():
    rig = _Rig(OPTS | {CONF_FAST_SAMPLING_INTERVAL: 0.25})
    rig.hear(-60, 1000.0)
    advert = rig.advert
    assert advert.add_packet(-62, 1001.0)
    rig.hear(-62, 1001.004)  # habluetooth's copy: the fast step reads its other fields
    listener = PacketListener(SimpleNamespace(devices={rig.parent.address: rig.parent}))
    rig.parent.adverts = {(rig.parent.address, rig.scanner.address): advert}
    listener._targets = {1: rig.parent.address}
    listener._release()
    rig.hear(-62, 1001.004)  # the full cycle finds the same copy again
    assert advert.hist_rssi == [-62, -60]
    rig.hear(-62, 1001.01)  # a copy not read yet, a tick later: still the listener's
    assert advert.hist_rssi == [-62, -60]
    rig.hear(-80, 1001.3)  # a newer packet: the poll's
    assert advert.hist_rssi == [-80, -62, -60]


def test_a_copy_the_poll_has_read_is_not_counted_again_after_release():
    rig = _Rig(OPTS | {CONF_FAST_SAMPLING_INTERVAL: 0.25})
    rig.hear(-60, 1000.0)
    advert = rig.advert
    assert advert.add_packet(-62, 1001.0)
    rig.hear(-62, 1001.1)  # habluetooth's copy, stamped late: the fast step reads its other fields
    listener = PacketListener(SimpleNamespace(devices={rig.parent.address: rig.parent}))
    rig.parent.adverts = {(rig.parent.address, rig.scanner.address): advert}
    listener._targets = {1: rig.parent.address}
    listener._release()
    assert advert.packet_until < 1001.1  # outside the released window: only meta_stamp knows it
    rig.hear(-62, 1001.1)  # the full cycle finds the same copy again
    assert advert.hist_rssi == [-62, -60]


async def test_packets_that_wait_too_long_count_as_skipped(hass, setup_bermuda_entry):
    coordinator, _scanner, connection, listener = await _attached(hass, setup_bermuda_entry)
    coordinator._get_device(TRACKED).adverts.clear()
    skipped = listener.packets_skipped
    old = time.monotonic() - pl.PENDING_SECS - 1
    with patch.object(pl, "monotonic_time_coarse", return_value=old):
        connection.deliver(FakeBatch((TRACKED, -61), (TRACKED, -62)))
    pair = next(iter(listener._pending))
    listener.refresh()  # the full cycle drops them
    assert not listener._pending
    assert listener.packets_skipped == skipped + 2

    with patch.object(pl, "monotonic_time_coarse", return_value=old):
        connection.deliver(FakeBatch((TRACKED, -63)))
    taken = []
    listener.deliver_pending(  # an advert made first finds them too old
        SimpleNamespace(device_address=pair[0], scanner_address=pair[1], add_packet=lambda *a: taken.append(a))
    )
    assert not taken
    assert listener.packets_skipped == skipped + 3


async def test_a_new_proxy_is_attached_in_the_cycle_that_finds_it(hass, setup_bermuda_entry):
    coordinator = setup_bermuda_entry.runtime_data.coordinator
    coordinator._waitingfor_load_manufacturer_ids = False
    coordinator.options[CONF_FAST_SAMPLING_INTERVAL] = 0.25
    scanner = FakeScanner(PROXY)
    coordinator._refresh_scanners = lambda force=False: coordinator._get_or_create_device(
        scanner.source
    ).async_as_scanner_init(scanner)
    coordinator._apply_scanner_radii = lambda: None
    coordinator._hascanners = [scanner]
    connection = FakeConnection()
    _esphome_entry(hass, connection)
    coordinator.packet_listener = PacketListener(coordinator)
    coordinator._async_update_data_internal()  # Bermuda meets the proxy in this cycle's gather
    assert connection.count() == 1


class StickyConnection(FakeConnection):
    """A connection whose remove callable fails and leaves the handler in place."""

    def _remove(self, on_message, msg_types):
        raise RuntimeError("gone")


async def test_a_handler_that_could_not_be_removed_takes_no_more_packets(hass, setup_bermuda_entry):
    connection = StickyConnection()
    coordinator, _scanner, _connection, listener = await _attached(hass, setup_bermuda_entry, connection)
    advert = next(iter(coordinator._get_device(TRACKED).adverts.values()))
    old = listener._attached["proxy1"][3]
    ESPHOME_ENTRIES[0].state = ConfigEntryState.NOT_LOADED
    listener.refresh()  # detached, but the old handler is still on the connection
    ESPHOME_ENTRIES[0].state = ConfigEntryState.LOADED
    listener.refresh()  # attached again, to the same connection
    assert connection.count() == 2
    new = listener._attached["proxy1"][3]
    assert new is not old
    assert (old.live, new.live) == (False, True)
    n = len(advert.hist_rssi)
    stamp = time.monotonic() + 1
    with patch.object(pl, "monotonic_time_coarse", return_value=stamp):
        connection.deliver(FakeBatch((TRACKED, -66)))
    assert len(advert.hist_rssi) == n + 1  # once, not once per handler
    listener.close()
    assert not new.live
    with patch.object(pl, "monotonic_time_coarse", return_value=stamp + 1):
        connection.deliver(FakeBatch((TRACKED, -67)))
    assert len(advert.hist_rssi) == n + 1


async def test_a_replaced_connection_is_noticed_before_the_gather(hass, setup_bermuda_entry):
    coordinator, scanner, connection, _listener = await _attached(hass, setup_bermuda_entry)
    advert = next(iter(coordinator._get_device(TRACKED).adverts.values()))
    stamp = time.monotonic() + 1
    with patch.object(pl, "monotonic_time_coarse", return_value=stamp):
        connection.deliver(FakeBatch((TRACKED, -80)))
    ESPHOME_ENTRIES[0].runtime_data.client._connection = FakeConnection()  # reconnected
    _hear(scanner, TRACKED, -85, stamp + 0.3)  # on the new connection, before the next cycle
    coordinator._async_update_data_internal()
    assert advert.hist_rssi[:2] == [-85, -80]


async def test_handler_failure_gives_pairs_back_to_the_poll(hass, setup_bermuda_entry):
    coordinator, _scanner, connection, listener = await _attached(hass, setup_bermuda_entry)
    advert = next(iter(coordinator._get_device(TRACKED).adverts.values()))
    connection.deliver(FakeBatch((TRACKED, -61), ("4A:00:00:00:00:09", -70)))
    listener.set_addresses(frozenset({TRACKED, "4A:00:00:00:00:09"}))
    connection.deliver(FakeBatch(("4A:00:00:00:00:09", -70)))  # waits for a device
    assert listener._pending
    broken = FakeBatch()
    broken.advertisements = None
    connection.deliver(broken)
    assert listener.failed
    assert advert.packet_until == advert.packet_stamp + pl.PACKET_RELEASE_SLACK
    assert not listener._pending  # a later advert must not take them and reopen the window


async def test_packets_for_a_tracked_address_with_no_device_wait_too(hass, setup_bermuda_entry):
    _coordinator, _scanner, connection, listener = await _attached(hass, setup_bermuda_entry)
    listener.set_addresses(frozenset({TRACKED, "4A:00:00:00:00:09"}))  # a restored Tile source, not heard yet
    connection.deliver(FakeBatch(*[("4A:00:00:00:00:09", -60 - i) for i in range(pl.PENDING_MAX + 2)]))
    waiting = listener._pending[("4a:00:00:00:00:09", PROXY.lower())]
    assert len(waiting) == pl.PENDING_MAX
    assert waiting[-1][0] == -60 - (pl.PENDING_MAX + 1)  # the newest kept
    assert listener.packets_skipped == 2


def test_the_advert_callback_works_before_init_sets_the_listener():
    """HA replays cached adverts into the callback while __init__ registers it."""
    from unittest.mock import MagicMock  # noqa: PLC0415

    from custom_components.bermuda.coordinator import BermudaDataUpdateCoordinator  # noqa: PLC0415

    coordinator = object.__new__(BermudaDataUpdateCoordinator)
    coordinator._listeners = {}
    coordinator.stamp_last_update = 0
    coordinator._async_update_data_internal = MagicMock()
    BermudaDataUpdateCoordinator.async_handle_advert(coordinator, MagicMock(), MagicMock())
    coordinator._async_update_data_internal.assert_called_once()


async def test_the_start_up_poll_waits_for_the_batch_dispatch(hass, setup_bermuda_entry):
    coordinator, _scanner, _connection, _listener = await _attached(hass, setup_bermuda_entry)
    coordinator.stamp_last_update = 0
    calls = []

    def update():
        calls.append(1)
        coordinator.stamp_last_update = time.monotonic()

    with (
        patch.object(coordinator, "_listeners", {}),
        patch.object(coordinator, "_async_update_data_internal", update),
    ):
        coordinator.async_handle_advert(None, None)
        coordinator.async_handle_advert(None, None)  # two packets of one batch
        assert calls == []  # not inside the dispatch
        await hass.async_block_till_done()
    assert calls == [1]


async def test_listener_takes_tracked_packets_and_follows_the_connection(hass, setup_bermuda_entry):
    coordinator, scanner = _coordinator_with_scanner(setup_bermuda_entry)
    connection = FakeConnection()
    esphome = _esphome_entry(hass, connection)
    with patch.object(pl, "raw_advertisements_type", return_value=FakeBatch):
        coordinator.packet_listener = listener = PacketListener(coordinator)

    _hear(scanner, TRACKED, -60, time.monotonic())
    _hear(scanner, UNTRACKED, -60, time.monotonic())
    coordinator._async_update_data_internal()
    coordinator._async_update_data_internal()  # the first cycle seeds the tracked device
    assert connection.count() == 1
    tracked = next(iter(coordinator._get_device(TRACKED).adverts.values()))
    untracked = next(iter(coordinator._get_device(UNTRACKED).adverts.values()))
    n_tracked, n_untracked = len(tracked.hist_rssi), len(untracked.hist_rssi)

    stamp = time.monotonic() + 1
    with patch.object(pl, "monotonic_time_coarse", return_value=stamp):
        connection.deliver(FakeBatch((TRACKED, -61), (UNTRACKED, -70), (TRACKED, -62)))
    assert tracked.hist_rssi[:2] == [-62, -61]
    assert tracked.hist_stamp[:2] == [stamp, stamp]
    assert len(untracked.hist_rssi) == n_untracked
    assert listener.packets == 2

    # habluetooth holds the batch's last packet: neither the fast step nor the full cycle counts it again.
    _hear(scanner, TRACKED, -62, stamp - 0.004, mfr=b"\x10\x05\x01\x18\x00\x00\x01")
    coordinator._async_fast_collect()
    coordinator._async_update_data_internal()
    assert len(tracked.hist_rssi) == n_tracked + 2
    assert tracked.manufacturer_data[0] == {76: b"\x10\x05\x01\x18\x00\x00\x01"}

    # Reconnect: a new connection is attached to at the next cycle, the old handler removed.
    new_connection = FakeConnection()
    esphome.runtime_data.client._connection = new_connection
    coordinator._async_update_data_internal()
    assert connection.count() == 0
    assert new_connection.count() == 1

    # The ESPHome entry reloads: new client and connection.
    reloaded = FakeConnection()
    esphome.runtime_data = SimpleNamespace(
        client=SimpleNamespace(_connection=reloaded), device_info=esphome.runtime_data.device_info
    )
    coordinator._async_update_data_internal()
    assert new_connection.count() == 0
    assert reloaded.count() == 1

    # Disconnected (no connection) or unloaded: nothing attached, the poll carries on.
    esphome.state = ConfigEntryState.NOT_LOADED
    coordinator._async_update_data_internal()
    assert reloaded.count() == 0
    assert listener.diagnostics()["proxies_attached"] == 0

    # A rotating address joins the tracked set at a cycle; the listener follows it.
    listener.set_addresses(frozenset({TRACKED, "4A:00:00:00:00:09"}))
    assert 0x4A0000000009 in listener._targets


async def test_listener_is_built_from_options_and_removed_on_unload(hass):
    connection = FakeConnection()
    _esphome_entry(hass, connection)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=MOCK_CONFIG,
        entry_id="test",
        title=NAME,
        options={CONF_FAST_SAMPLING_INTERVAL: 0.25, CONF_PACKET_LISTENER: True},
    )
    entry.add_to_hass(hass)
    with patch.object(pl, "raw_advertisements_type", return_value=FakeBatch):
        await async_setup_component(hass, DOMAIN, {})
    coordinator = entry.runtime_data.coordinator
    listener = coordinator.packet_listener
    assert listener is not None
    assert listener.active
    # Pretend a cycle attached it to the proxy.
    handler = listener._handler_for(PROXY.lower())
    remove = connection.add_message_callback(handler, (FakeBatch,))
    listener._attached["proxy1"] = (connection, remove, PROXY.lower(), handler)
    assert connection.count() == 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert listener.closed
    assert connection.count() == 0


async def test_listener_needs_fast_sampling_and_is_off_by_default(hass, setup_bermuda_entry, caplog):
    assert setup_bermuda_entry.runtime_data.coordinator.packet_listener is None
    entry = MockConfigEntry(
        domain=DOMAIN, data=MOCK_CONFIG, entry_id="other", title=NAME, options={CONF_PACKET_LISTENER: True}
    )
    entry.add_to_hass(hass)
    with caplog.at_level(logging.WARNING):
        await hass.config_entries.async_setup(entry.entry_id)
    assert entry.runtime_data.coordinator.packet_listener is None
    assert "needs fast_sampling_interval" in caplog.text


async def test_missing_internals_log_once_and_leave_the_poll(hass, setup_bermuda_entry, caplog):
    coordinator, scanner = _coordinator_with_scanner(setup_bermuda_entry)
    esphome = _esphome_entry(hass, None)
    esphome.runtime_data.client = SimpleNamespace()  # no _connection: aioesphomeapi changed
    with patch.object(pl, "raw_advertisements_type", return_value=FakeBatch):
        coordinator.packet_listener = listener = PacketListener(coordinator)
    _hear(scanner, TRACKED, -60, time.monotonic())
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            coordinator._async_update_data_internal()
            _hear(scanner, TRACKED, -61, time.monotonic())
            coordinator._async_fast_collect()
    assert caplog.text.count("no _connection") == 1
    assert listener.diagnostics()["proxies_attached"] == 0
    tracked = next(iter(coordinator._get_device(TRACKED).adverts.values()))
    assert len(tracked.hist_rssi) >= 3  # polled readings as without the listener

    # The message class itself gone: one warning, listener inactive, nothing attached.
    caplog.clear()
    with patch.object(pl, "raw_advertisements_type", return_value=None), caplog.at_level(logging.WARNING):
        off = PacketListener(coordinator)
        off.refresh()
    assert not off.active
    assert caplog.text.count("Packet listener is off") == 1


async def test_one_odd_esphome_entry_leaves_the_others_attached(hass, setup_bermuda_entry, caplog):
    coordinator, _scanner = _coordinator_with_scanner(setup_bermuda_entry)

    class Odd:
        entry_id = title = "odd"
        state = ConfigEntryState.LOADED

        @property
        def runtime_data(self):
            raise RuntimeError("changed")

    ESPHOME_ENTRIES.append(Odd())
    no_mac = _esphome_entry(hass, FakeConnection(), source=None, entry_id="nomac")
    no_mac.runtime_data.device_info.mac_address = None
    connection = FakeConnection()
    _esphome_entry(hass, connection)
    coordinator.packet_listener = listener = PacketListener(coordinator)
    with caplog.at_level(logging.WARNING):
        listener.refresh()
        listener.refresh()
    assert connection.count() == 1
    assert caplog.text.count("could not be read") == 1
    assert caplog.text.count("has no MAC address") == 1


def test_the_option_takes_only_real_booleans():
    from custom_components.bermuda.api import _MANAGED_OPTION_SCHEMA  # noqa: PLC0415

    for value in ("false", "off", "0", False):
        assert _MANAGED_OPTION_SCHEMA({"packet_listener": value}) == {"packet_listener": False}


async def test_a_handler_error_never_reaches_the_connection(hass, setup_bermuda_entry, caplog):
    coordinator, scanner = _coordinator_with_scanner(setup_bermuda_entry)
    connection = FakeConnection()
    _esphome_entry(hass, connection)
    with patch.object(pl, "raw_advertisements_type", return_value=FakeBatch):
        coordinator.packet_listener = listener = PacketListener(coordinator)
    _hear(scanner, TRACKED, -60, time.monotonic())
    coordinator._async_update_data_internal()
    coordinator._async_update_data_internal()
    assert connection.count() == 1

    broken = FakeBatch()
    broken.advertisements = None  # a batch of another shape
    with caplog.at_level(logging.WARNING):
        connection.deliver(broken)  # must not raise into aioesphomeapi's read path
        connection.deliver(broken)
    assert listener.failed
    assert caplog.text.count("Packet listener stopped") == 1
    coordinator._async_update_data_internal()  # the next cycle takes the handlers off
    assert connection.count() == 0


def test_untracked_packet_costs_one_lookup():
    """The handler's per-packet work for an address nobody tracks: a single dict.get on the targets."""
    coordinator = SimpleNamespace(devices={}, hass=None)
    with patch.object(pl, "raw_advertisements_type", return_value=FakeBatch):
        listener = PacketListener(coordinator)

    class CountingDict(dict):
        lookups = 0

        def get(self, key, default=None):
            CountingDict.lookups += 1
            return super().get(key, default)

    listener._targets = CountingDict()
    devices = coordinator.devices = CountingDict()
    handler = listener._handler_for("cc:8d:a2:00:00:01")
    handler(FakeBatch((UNTRACKED, -70), (UNTRACKED, -71)))
    assert CountingDict.lookups == 2  # one per packet, on the targets; devices never touched
    assert devices == {}


def test_mac_to_int():
    assert pl.mac_to_int("D2:00:00:00:00:01") == 0xD20000000001
    assert pl.mac_to_int("not a mac") is None
