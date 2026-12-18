"""The advert's two caches change no answer: calculate_data's velocity memo and the snapshot's history tuples."""

import hashlib
import random
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import custom_components.bermuda.bermuda_advert as ba
from custom_components.bermuda.api import async_get_advert_snapshot
from custom_components.bermuda.const import CONF_FAST_SAMPLING_INTERVAL, HIST_RSSI_KEEP_COUNT, UPDATE_INTERVAL

from .test_api import _make_hass
from .test_fast_sampling import OPTS, _Rig

FAST = OPTS | {CONF_FAST_SAMPLING_INTERVAL: 0.25}


def _script(seed, fast, cycles=400):
    """
    Per cycle, its time and what happens before calculate_data.

    Readings from the poll and (fast only) from the packet listener, some sharing a
    stamp; cycles with nothing; silences long enough to go away and come back; the odd
    ref_power change, which rewrites the newest distance without a new reading.
    """
    rng = random.Random(seed)
    out = [(1000.0, [("hear", -60, 999.7)])]
    quiet_until = 0
    for cycle in range(1, cycles):
        now = 1000.0 + cycle * UPDATE_INTERVAL
        events = []
        if rng.random() < 0.02:
            quiet_until = cycle + rng.choice([3, 40])
        if cycle > quiet_until:
            count = rng.choice([0, 1, 1, 2, 4, 7]) if fast else rng.choice([0, 1, 1])
            for k in range(count):
                reading = (rng.randint(-95, -45), now - 1.0 + (k + 1) / (count + 1))
                kind = "packet" if fast and rng.random() < 0.5 else "hear"
                events.append((kind, *reading))
                if kind == "packet" and rng.random() < 0.3:
                    events.append((kind, *reading))  # the same batch: same stamp, and here the same rssi
        if rng.random() < 0.03:
            events.append(("ref_power", rng.choice([-59.0, -55.0, -65.0]), None))
        out.append((now, events))
    return out


def _apply(rig, now, events):
    rig.now = now
    for kind, value, stamp in events:
        if kind == "ref_power":
            rig.advert.set_ref_power(value)
        elif kind == "packet":
            rig.advert.add_packet(value, stamp)
        else:
            rig.hear(value, stamp)


@pytest.mark.parametrize("options", [OPTS, FAST])
def test_velocity_memo_changes_nothing(options):
    """An advert that keeps its last velocity ends every cycle exactly like one that works it out each time."""
    walks = {}
    walk = ba.BermudaAdvert._peak_velocity

    def counted(self, raw):
        walks[id(self)] = walks.get(id(self), 0) + 1
        return walk(self, raw)

    memo, plain = _Rig(options), _Rig(options)
    with patch.object(ba.BermudaAdvert, "_peak_velocity", counted):
        for now, events in _script(1, fast=options is FAST):
            _apply(memo, now, events)
            _apply(plain, now, events)
            plain.advert._velo_memo = None  # forgets, so it walks the history every cycle
            memo.calc()
            plain.calc()
            for name in ("rssi_distance", "hist_velocity", "hist_distance_by_interval", "hist_distance", "hist_stamp"):
                assert getattr(memo.advert, name) == getattr(plain.advert, name), (now, name)
    assert 0 < walks[id(memo.advert)] < walks[id(plain.advert)]


# Every cycle's velocity and distance (to 9 places) as main (d47fd47) worked them out for
# _script(3), hashed: without fast sampling, and with it.
MAIN_VELOCITIES = {False: "e8b9af27520c6f6a892cb09e22fa7f0a059942d2", True: "7666cf6ea2d00f9b5dc11d94c0291a7823d924f3"}


@pytest.mark.parametrize("fast", [False, True])
def test_velocities_are_the_ones_main_worked_out(fast):
    """The walk moved to _peak_velocity as it was: approaches, retreats, shared stamps, arrivals after a silence."""
    rig = _Rig(FAST if fast else OPTS)
    out = []
    for now, events in _script(3, fast=fast):
        _apply(rig, now, events)
        rig.calc()
        distance = rig.advert.rssi_distance
        out.append(f"{[round(v, 9) for v in rig.advert.hist_velocity[:1]]} {distance and round(distance, 9)}")
    assert len({line.split("]")[0] for line in out}) > 100  # many different velocities, not a flat run
    assert hashlib.sha1("\n".join(out).encode(), usedforsecurity=False).hexdigest() == MAIN_VELOCITIES[fast]


def _columns(rig):
    """The advert's history columns as a snapshot gives them."""
    advert = rig.advert
    rig.scanner.configure_mock(area_id=None, area_name=None, unique_id=None, address_wifi_mac=None)
    device = SimpleNamespace(
        name="dev",
        address_type="bd_addr_other",
        area_id=None,
        area_name=None,
        create_sensor=True,
        adverts={(advert.device_address, advert.scanner_address): advert},
    )
    hass = _make_hass(SimpleNamespace(devices={advert.device_address: device}))
    snapshot = async_get_advert_snapshot(hass, tracked_only=True, include_history=True, history_columns=True)
    scanner = snapshot["devices"][advert.device_address]["scanners"][advert.scanner_address]
    return scanner["hist_rssi"], scanner["hist_stamp"]


def _pair_by_pair(advert):
    """The columns as the snapshot built them before it kept them: every sample that has an rssi and a stamp."""
    kept = [(r, t) for r, t in zip(advert.hist_rssi, advert.hist_stamp, strict=False) if r is not None and t]
    return tuple(r for r, _ in kept), tuple(t for _, t in kept)


@pytest.mark.parametrize("options", [OPTS, FAST])
def test_snapshot_columns_follow_every_change_to_the_history(options):
    """A snapshot after each reading, ref_power change and cycle gives what a fresh pair-by-pair build gives."""
    rig = _Rig(options)
    for now, events in _script(2, fast=options is FAST):
        for event in events:
            _apply(rig, now, [event])
            assert _columns(rig) == _pair_by_pair(rig.advert)
        rig.calc()
        assert _columns(rig) == _pair_by_pair(rig.advert)


def test_snapshot_keeps_the_columns_until_the_history_changes():
    rig = _Rig(FAST)
    rig.hear(-60, 1000.0)
    one = _columns(rig)
    assert one == ((-60,), (1000.0,))  # a single sample
    assert all(a is b for a, b in zip(_columns(rig), one, strict=True))  # nothing new: the same two tuples

    rig.hear(-61, 1000.5)
    assert _columns(rig) == ((-61, -60), (1000.5, 1000.0))

    # Full lists, then one more packet of the newest batch with the same rssi: the lengths
    # and the newest sample are as they were, and the columns still move on by one.
    for k in range(200):
        rig.hear(-60, 1001.0 + k * 0.3)
    rig.now = rig.advert.stamp + 0.1
    rig.calc()
    full = _columns(rig)
    assert len(full[0]) == len(full[1]) == HIST_RSSI_KEEP_COUNT * rig.advert.hist_scale
    assert rig.advert.add_packet(-60, rig.advert.stamp)
    assert _columns(rig) == _pair_by_pair(rig.advert) != full

    # A reading with no stamp is stored with stamp 0 and left out of both columns.
    rig.advert._take_reading(-70, None)
    assert rig.advert.hist_stamp[0] == 0
    assert _columns(rig) == _pair_by_pair(rig.advert)
    assert _columns(rig)[0][0] == -60

    # Lists cut short without a new reading (calculate_data trims them) are followed too, down to empty.
    del rig.advert.hist_rssi[5:], rig.advert.hist_stamp[3:]
    assert _columns(rig) == _pair_by_pair(rig.advert)
    assert len(_columns(rig)[0]) == 2
    rig.advert.hist_rssi.clear()
    rig.advert.hist_stamp.clear()
    assert _columns(rig) == ((), ())


def test_the_caches_stay_out_of_dump_devices():
    rig = _Rig(FAST)
    rig.hear(-60, 1000.0)
    rig.hear(-62, 1000.5)
    rig.calc()
    rig.now += UPDATE_INTERVAL
    rig.calc()
    _columns(rig)
    held = {"_hist_gen", "_velo_memo", "_hist_cols"}
    assert held <= set(vars(rig.advert))
    assert held.isdisjoint(rig.advert.to_dict())
