"""Benchmark one Bermuda update cycle at house scale. Not a test: run with BENCH=1."""

import os
import random
import time
from collections import defaultdict
from types import SimpleNamespace

import pytest
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from habluetooth import BaseHaRemoteScanner

from custom_components.bermuda.const import CONF_DEVICES, CONF_FAST_SAMPLING_INTERVAL, UPDATE_INTERVAL

pytestmark = pytest.mark.skipif(not os.environ.get("BENCH"), reason="benchmark, set BENCH=1")

N_GHOST, GHOST_HEARD_BY = 300, 13
N_SCANNERS = int(os.environ.get("BENCH_SCANNERS", 128))
N_OTHER = int(os.environ.get("BENCH_DEVICES", 100))
N_TRACKED = int(os.environ.get("BENCH_TRACKED", 10))
HEARD_BY = int(os.environ.get("BENCH_HEARD_BY", 3))
BEACON_HEARD_BY, FRESH = 6, 0.7
FLEET = bytes.fromhex("0215fde3b1502f6443baaee9867f75ee4a6f0001")
CYCLES = int(os.environ.get("BENCH_CYCLES", 300))
FAST = float(os.environ.get("BENCH_FAST", 0))  # fast sampling interval; 0 = off
PACKETS = int(os.environ.get("BENCH_PACKETS", 0))  # with FAST: time the packet listener's per-packet work


class FakeScanner(BaseHaRemoteScanner):
    def __init__(self, source):  # pylint: disable=super-init-not-called
        self.source = source
        self.ts = {}
        self.data = {}
        self._previous_service_info = {}

    def hear(self, address, ble, adv, stamp):
        self.data[address] = (ble, adv)
        self.ts[address] = stamp
        self._previous_service_info[address] = SimpleNamespace(device=ble, advertisement=adv, time=stamp)

    @property
    def discovered_device_timestamps(self):
        return dict(self.ts)  # habluetooth builds a new dict on every call too

    @property
    def discovered_devices_and_advertisement_data(self):
        return self.data

    def get_discovered_device_advertisement_data(self, address):
        return self.data.get(address)

    def time_since_last_detection(self):
        return 0.1


def _mac(prefix, i):
    return f"{prefix}:{(i >> 16) & 255:02X}:{(i >> 8) & 255:02X}:{i & 255:02X}"


def _adv(rssi, name=None, mfr=b"\x10\x05\x01\x18\x00\x00\x00"):
    return AdvertisementData(
        local_name=name,
        manufacturer_data={76: mfr},
        service_data={},
        service_uuids=[],
        tx_power=None,
        rssi=rssi,
        platform_data=(),
    )


async def test_bench_cycle(hass, setup_bermuda_entry):
    rng = random.Random(1)
    coordinator = setup_bermuda_entry.runtime_data.coordinator
    coordinator._waitingfor_load_manufacturer_ids = False
    others = [_mac("D2:00:00", i) for i in range(N_OTHER)]
    coordinator.options[CONF_DEVICES] = [d.upper() for d in others[:N_TRACKED]]
    if FAST:
        coordinator.options[CONF_FAST_SAMPLING_INTERVAL] = FAST
    fast_steps = round(UPDATE_INTERVAL / FAST) if FAST else 0  # the timer runs beside the cycle, not instead of one
    tracked = others[:N_TRACKED]
    scanners = [FakeScanner(_mac("CC:8D:A2", i)) for i in range(N_SCANNERS)]
    devices = others + [s.source.lower() for s in scanners]
    mfr = {d: b"\x10\x05\x01\x18\x00\x00\x00" for d in others}
    for i, s in enumerate(scanners):
        mfr[s.source.lower()] = FLEET + i.to_bytes(2, "big") + b"\xc5"
    for s in scanners:
        coordinator._get_or_create_device(s.source).async_as_scanner_init(s)
    coordinator._refresh_scanners = lambda force=False: None
    coordinator._apply_scanner_radii = lambda: None
    coordinator._hascanners = scanners
    heard = {
        d: rng.sample(
            [s for s in scanners if s.source.lower() != d],
            BEACON_HEARD_BY if d in mfr and d not in others else HEARD_BY,
        )
        for d in devices
    }
    ghosts = [_mac("E4:00:00", i) for i in range(N_GHOST)]
    for g in ghosts:
        for s in rng.sample(scanners, GHOST_HEARD_BY):
            s.hear(g.upper(), BLEDevice(g.upper(), None, {}), _adv(-90), time.monotonic() - 100)
    ble = {d: BLEDevice(d.upper(), None, {}) for d in devices}

    phases = defaultdict(float)
    for name in ("_async_gather_advert_data", "update_metadevices", "prune_devices"):
        orig = getattr(coordinator, name)

        def timed(*a, _orig=orig, _name=name, **k):
            t = time.perf_counter()
            try:
                return _orig(*a, **k)
            finally:
                phases[_name] += time.perf_counter() - t

        setattr(coordinator, name, timed)

    total, fast = [], []
    for _cycle in range(CYCLES):
        now = time.monotonic()
        for d in devices:
            for s in heard[d]:
                if _cycle == 0 or rng.random() < FRESH:
                    s.hear(
                        d.upper(),
                        ble[d],
                        _adv(rng.randint(-95, -50), "Phone" if d in others[:50] else None, mfr[d]),
                        now,
                    )
        t = time.perf_counter()
        coordinator._async_update_data_internal()
        total.append(time.perf_counter() - t)
        for _step in range(fast_steps):
            # Tracked devices advertise again before the next full cycle.
            now = time.monotonic()
            for d in tracked:
                for s in heard[d]:
                    if rng.random() < FRESH:
                        s.hear(d.upper(), ble[d], _adv(rng.randint(-95, -50), "Phone", mfr[d]), now)
            t = time.perf_counter()
            coordinator._async_fast_collect()
            fast.append(time.perf_counter() - t)
    total = sorted(total[20:])
    n = len(total)
    print(
        f"\ncycle ms: mean {sum(total) / n * 1000:.2f} p50 {total[n // 2] * 1000:.2f} "
        f"p90 {total[int(n * 0.9)] * 1000:.2f} max {total[-1] * 1000:.2f}"
    )
    for k, v in phases.items():
        print(f"  {k}: {v / CYCLES * 1000:.2f} ms/cycle")
    if fast:
        fast = sorted(fast[20 * fast_steps :])
        f = len(fast)
        print(
            f"  fast collect ms: mean {sum(fast) / f * 1000:.3f} p90 {fast[int(f * 0.9)] * 1000:.3f}"
            f" x{fast_steps}/cycle, {len(coordinator._fast_addresses)} addresses;"
            f" {sum(len(a.hist_rssi) for d in tracked for a in coordinator._get_device(d).adverts.values()) / max(1, sum(len(coordinator._get_device(d).adverts) for d in tracked)):.1f} rssi samples/advert"
        )
    print(f"  devices {len(coordinator.devices)} remembered {sum(len(s.data) for s in scanners)}")
    if PACKETS and FAST:
        _bench_packets(coordinator, scanners, tracked, others[N_TRACKED:], rng, heard)


def _bench_packets(coordinator, scanners, tracked, untracked, rng, heard):  # noqa: PLR0913
    """Per-packet cost of the listener's handler: batches of 1-16 packets, tracked and not, on every proxy."""
    from unittest.mock import patch  # noqa: PLC0415

    import custom_components.bermuda.packet_listener as pl  # noqa: PLC0415

    class Batch:
        def __init__(self, packets):
            self.advertisements = [SimpleNamespace(address=a, rssi=r) for a, r in packets]

    with patch.object(pl, "raw_advertisements_type", return_value=Batch):
        listener = pl.PacketListener(coordinator)
    listener.set_addresses(coordinator._fast_addresses)
    handlers = {s.source: listener._handler_for(s.source.lower()) for s in scanners}
    as_int = {d: pl.mac_to_int(d.upper()) for d in tracked + untracked}

    def make_batch(pool, size):
        # One proxy's batch: devices that proxy hears, as on the house.
        scanner = rng.choice(heard[rng.choice(pool)])
        near = [d for d in pool if scanner in heard[d]]
        packets = [(as_int[rng.choice(near)], rng.randint(-95, -50)) for _ in range(size)]
        return handlers[scanner.source], Batch(packets)

    adverts = [a for d in tracked if (dev := coordinator._get_device(d)) for a in dev.adverts.values()]
    clock = [max([time.monotonic()] + [a.stamp for a in adverts])]  # after the cycles' simulated stamps
    for label, pool, size in (("tracked", tracked, 2), ("untracked", untracked, 2), ("tracked", tracked, 16)):
        batches = [make_batch(pool, size) for _ in range(20000 // size)]
        dt = 0.0
        chunk = max(1, 20 // size)
        with patch.object(pl, "monotonic_time_coarse", lambda: clock[0]):
            # ~20 packets per 2 s step, each step a new cycle, so add_packet's per-cycle burst
            # and velocity-reference limits do not turn the timed work into refusals.
            for start in range(0, len(batches), chunk):
                clock[0] += 2.0
                for advert in adverts:
                    advert.fresh_readings = 0
                t = time.perf_counter()
                for handler, batch in batches[start : start + chunk]:
                    handler(batch)
                dt += time.perf_counter() - t
        print(f"  packet listener, {label}, {size}/batch: {dt / (len(batches) * size) * 1e6:.2f} us/packet")
    print(
        f"  packet listener took {listener.packets}, refused {listener.packets_skipped},"
        f" waiting for an advert {sum(map(len, listener._pending.values()))}"
    )
