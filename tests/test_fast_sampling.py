"""Fast sampling (CONF_FAST_SAMPLING_INTERVAL): a cheap collect step between full update cycles."""

import time
from statistics import median
from unittest.mock import MagicMock, patch

import pytest
import voluptuous as vol
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

import custom_components.bermuda.bermuda_advert as ba
from custom_components.bermuda.bermuda_device import BermudaDevice
from custom_components.bermuda.const import (
    CONF_ATTENUATION,
    CONF_DEVICES,
    CONF_FAST_SAMPLING_INTERVAL,
    CONF_MAX_VELOCITY,
    CONF_REF_POWER,
    CONF_RSSI_OFFSETS,
    CONF_SMOOTHING_SAMPLES,
    HIST_RSSI_KEEP_COUNT,
    UPDATE_INTERVAL,
)

from .bench_cycle import FakeScanner, _adv

OPTS = {
    CONF_RSSI_OFFSETS: {},
    CONF_REF_POWER: -55,
    CONF_ATTENUATION: 3.0,
    CONF_MAX_VELOCITY: 3.0,
    CONF_SMOOTHING_SAMPLES: 10,
}

# One reading per cycle (None: nothing new that cycle), and the rssi_distance
# main (36bb23c) produced for it after each cycle.
SEQ = [-60, -62, -75, -61, -59, -80, -58, None, None, -63, -64, -90, -65, -66, -62, None, -61, -70, -60, -59]
GOLDEN = [
    1.467799, 1.589564, 2.606905, 1.55562, 1.359356, 1.359356, 1.258925, 1.258925, 1.258925, 1.317818,
    1.391452, 1.465085, 1.554636, 1.661374, 1.530367, 1.575607, 1.5197, 1.710035, 1.467799, 1.359356,
]  # fmt: skip
# The advert's own attributes on main: dump_devices serialises exactly these.
MAIN_ATTRS = {
    "_device", "conf_attenuation", "conf_max_velocity", "conf_ref_power", "conf_rssi_offset",
    "conf_smoothing_samples", "device_address", "hist_distance", "hist_distance_by_interval", "hist_interval",
    "hist_rssi", "hist_stamp", "hist_velocity", "local_name", "manufacturer_data", "new_stamp", "options",
    "ref_power", "rssi", "rssi_distance", "rssi_distance_raw", "scanner_address", "scanner_device",
    "scanner_sends_stamps", "service_data", "service_uuids", "stale_update_count", "stamp", "tx_power",
}  # fmt: skip


def _adv_data(rssi):
    return AdvertisementData(
        local_name=None,
        manufacturer_data={},
        service_data={},
        service_uuids=[],
        tx_power=None,
        rssi=rssi,
        platform_data=(),
    )


class _Rig:
    """One advert on a mocked device and scanner, with a controllable clock."""

    def __init__(self, options):
        self.now = 1000.0
        self.parent = MagicMock(spec=BermudaDevice)
        self.parent.configure_mock(address="aa:bb:cc:dd:ee:ff", ref_power=0, name_bt_local_name=None, name="dev")
        self.parent.create_sensor = True
        self.scanner = MagicMock(spec=BermudaDevice)
        self.scanner.configure_mock(address="11:22:33:44:55:66", is_remote_scanner=True, last_seen=0.0, name="s")
        self.options = options
        self.advert = None

    def hear(self, rssi, stamp):
        self.scanner.async_as_scanner_get_stamp.return_value = stamp
        if self.advert is None:
            self.advert = ba.BermudaAdvert(self.parent, _adv_data(rssi), self.options, self.scanner)
        else:
            self.advert.update_advertisement(_adv_data(rssi), self.scanner)

    def calc(self):
        with patch.object(ba, "monotonic_time_coarse", lambda: self.now):
            self.advert.calculate_data()


@pytest.mark.parametrize("options", [OPTS, OPTS | {CONF_FAST_SAMPLING_INTERVAL: 0}])
def test_default_reproduces_main(options):
    """With fast sampling off (absent or 0) distances and the dumped fields match main exactly."""
    rig = _Rig(options)
    out = []
    for i, rssi in enumerate(SEQ):
        rig.now = 1000.0 + i * UPDATE_INTERVAL
        if rssi is not None:
            rig.hear(rssi, rig.now - 0.3)
        rig.calc()
        out.append(round(rig.advert.rssi_distance, 6))
    assert out == GOLDEN
    # Besides those, the history counter and the velocity memo: neither is dumped.
    assert set(vars(rig.advert)) == MAIN_ATTRS | {"_hist_gen", "_velo_memo"}
    assert set(rig.advert.to_dict()) == MAIN_ATTRS - {"options"}


def test_fast_readings_fold_into_one_smoothing_entry_per_cycle():
    """Several readings in a cycle give one smoothing entry, their median; the raw lists keep them all."""
    rig = _Rig(OPTS | {CONF_FAST_SAMPLING_INTERVAL: 0.25})
    rig.hear(-60, 1000.0)
    rig.calc()
    assert rig.advert.hist_scale == 6  # ceil(1.05 / 0.25) fast readings + the full cycle's own

    rig.now = 1000.0 + UPDATE_INTERVAL
    for k, rssi in enumerate((-61, -62, -60, -63)):
        rig.hear(rssi, 1000.25 + k * 0.25)
    assert rig.advert.hist_rssi[:5] == [-63, -60, -62, -61, -60]
    cycle_distances = rig.advert.hist_distance[:4]
    rig.calc()
    assert len(rig.advert.hist_distance_by_interval) == 2  # one entry per cycle, not per reading
    assert rig.advert.hist_distance_by_interval[0] == pytest.approx(median(cycle_distances))

    # Nothing new next cycle: the usual repeat of the last value, not another median.
    rig.now += UPDATE_INTERVAL
    rig.calc()
    assert len(rig.advert.hist_distance_by_interval) == 3


def test_fast_history_keeps_the_same_time_span():
    """The raw rssi/stamp lists scale with the sampling rate, so they still cover ~16 s for Sextant."""
    rig = _Rig(OPTS | {CONF_FAST_SAMPLING_INTERVAL: 0.25})
    for k in range(200):
        rig.now = 1000.0 + k * 0.25
        rig.hear(-60 - (k % 3), rig.now)
        if k % 4 == 3:
            rig.calc()
    advert = rig.advert
    assert len(advert.hist_rssi) == len(advert.hist_stamp) == HIST_RSSI_KEEP_COUNT * 6
    span = advert.hist_stamp[0] - advert.hist_stamp[-1]
    assert span == pytest.approx((HIST_RSSI_KEEP_COUNT * 6 - 1) * 0.25)
    # Even at ~5.2 readings a second (4.2 from the fast step, 0.95 from the full cycle)
    # the lists still cover the ~16 s they did at one reading per cycle.
    assert HIST_RSSI_KEEP_COUNT * 6 / (1 / 0.25 + 1 / UPDATE_INTERVAL) >= HIST_RSSI_KEEP_COUNT * UPDATE_INTERVAL * 0.9


def test_fast_velocity_gate_compares_across_a_cycle():
    """A retreat measured over 0.25 s is not mistaken for a sprint: velocity uses a reading a cycle older."""
    rig = _Rig(OPTS | {CONF_FAST_SAMPLING_INTERVAL: 0.25})
    for k in range(8):
        rig.now = 1000.0 + k * 0.25
        rig.hear(-60, rig.now)
    rig.calc()
    near = rig.advert.hist_distance[0]
    rig.now += 0.25
    rig.hear(-66, rig.now)  # ~0.86 m further: 3.4 m/s over 0.25 s, 0.7 m/s over the 1.25 s back to a cycle-old reading
    far = rig.advert.hist_distance[0]
    rig.calc()
    assert (far - near) / 0.25 > OPTS[CONF_MAX_VELOCITY]  # what comparing neighbours would have made of it
    assert rig.advert.hist_velocity[0] == pytest.approx((far - near) / 1.25)
    assert rig.advert.hist_velocity[0] < OPTS[CONF_MAX_VELOCITY]
    assert rig.advert.hist_distance_by_interval[0] != rig.advert.hist_distance_by_interval[1]


def test_fast_velocity_gate_checks_the_median():
    """A run of far readings whose median is an implausible retreat is rejected, even if the latest is near."""
    rig = _Rig(OPTS | {CONF_FAST_SAMPLING_INTERVAL: 0.25})
    for k in range(5):
        rig.now = 1000.0 + k * 0.25
        rig.hear(-55, rig.now)  # 1 m
    rig.calc()
    before = rig.advert.hist_distance_by_interval[0]
    for rssi in (-78, -78, -78, -55):  # ~6 m, 6, 6, then 1 m, within the next second
        rig.now += 0.25
        rig.hear(rssi, rig.now)
    rig.calc()
    assert rig.advert.hist_velocity[0] > OPTS[CONF_MAX_VELOCITY]
    assert rig.advert.hist_distance_by_interval[0] == before  # the cycle's entry repeats the last one


TRACKED = "D2:00:00:00:00:01"
UNTRACKED = "D2:00:00:00:00:02"


async def test_fast_collect_lands_readings_between_cycles(hass, setup_bermuda_entry):
    """New adverts for tracked devices reach their history between full cycles; others wait for the cycle."""
    coordinator = setup_bermuda_entry.runtime_data.coordinator
    coordinator._waitingfor_load_manufacturer_ids = False
    coordinator.options[CONF_FAST_SAMPLING_INTERVAL] = 0.25
    coordinator.options[CONF_DEVICES] = [TRACKED]
    scanner = FakeScanner("CC:8D:A2:00:00:01")
    coordinator._get_or_create_device(scanner.source).async_as_scanner_init(scanner)
    coordinator._refresh_scanners = lambda force=False: None
    coordinator._apply_scanner_radii = lambda: None
    coordinator._hascanners = [scanner]

    def hear(address, rssi):
        scanner.hear(address, BLEDevice(address, None, {}), _adv(rssi), time.monotonic())

    hear(TRACKED, -60)
    hear(UNTRACKED, -60)
    coordinator._async_update_data_internal()
    coordinator._async_update_data_internal()  # the first cycle seeds the tracked device
    assert TRACKED in coordinator._fast_addresses
    assert UNTRACKED not in coordinator._fast_addresses
    tracked = next(iter(coordinator._get_device(TRACKED).adverts.values()))
    untracked = next(iter(coordinator._get_device(UNTRACKED).adverts.values()))
    before_tracked, before_untracked = len(tracked.hist_rssi), len(untracked.hist_rssi)

    for rssi in (-61, -62, -63):
        hear(TRACKED, rssi)
        hear(UNTRACKED, rssi)
        coordinator._async_fast_collect()
    assert tracked.hist_rssi[:3] == [-63, -62, -61]
    assert len(tracked.hist_rssi) == before_tracked + 3
    assert len(untracked.hist_rssi) == before_untracked

    # The full cycle does not count the collected readings twice, and still takes the untracked one.
    coordinator._async_update_data_internal()
    assert len(tracked.hist_rssi) == before_tracked + 3
    assert untracked.hist_rssi[0] == -63
    assert len(untracked.hist_rssi) == before_untracked + 1

    # Unchanged adverts are skipped before process_advertisement; a broken store does not escape the timer.
    with patch.object(BermudaDevice, "process_advertisement") as process:
        coordinator._async_fast_collect()
        process.assert_not_called()
    scanner._previous_service_info[TRACKED] = object()  # an entry habluetooth changed the shape of
    coordinator._async_fast_collect()


@pytest.mark.parametrize(("value", "ok"), [(0, True), (0.25, True), (0.5, True), (0.05, False), (0.7, False)])
def test_interval_limits(value, ok):
    """0 or 0.1-0.5 s: shorter would hog the loop, longer would not add a reading per cycle."""
    from custom_components.bermuda.api import _MANAGED_OPTION_SCHEMA  # noqa: PLC0415

    if ok:
        assert _MANAGED_OPTION_SCHEMA({CONF_FAST_SAMPLING_INTERVAL: value})
    else:
        with pytest.raises(vol.Invalid):
            _MANAGED_OPTION_SCHEMA({CONF_FAST_SAMPLING_INTERVAL: value})
    # A value stored before the limits existed is clamped, never a zero-length timer.
    assert ba.fast_sampling_scale({CONF_FAST_SAMPLING_INTERVAL: 1e-7}) == 12  # clamped to 0.1 s
    assert ba.fast_sampling_scale({CONF_FAST_SAMPLING_INTERVAL: 0.9}) == 4  # clamped to 0.5 s
