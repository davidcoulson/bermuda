"""Benchmark one Bermuda update cycle at house scale. Not a test: run with BENCH=1."""

import os
import random
import time
from collections import defaultdict

import pytest
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from habluetooth import BaseHaRemoteScanner

from custom_components.bermuda.const import CONF_DEVICES

pytestmark = pytest.mark.skipif(not os.environ.get("BENCH"), reason="benchmark, set BENCH=1")

N_GHOST, GHOST_HEARD_BY = 300, 13
N_SCANNERS, N_OTHER, N_TRACKED, HEARD_BY, BEACON_HEARD_BY, FRESH = 128, 100, 10, 3, 6, 0.7
FLEET = bytes.fromhex("0215fde3b1502f6443baaee9867f75ee4a6f0001")
CYCLES = 300


class FakeScanner(BaseHaRemoteScanner):
    def __init__(self, source):  # pylint: disable=super-init-not-called
        self.source = source
        self.ts = {}
        self.data = {}

    @property
    def discovered_device_timestamps(self):
        return self.ts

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
    heard = {d: rng.sample([s for s in scanners if s.source.lower() != d], BEACON_HEARD_BY if d in mfr and d not in others else HEARD_BY) for d in devices}
    ghosts = [_mac("E4:00:00", i) for i in range(N_GHOST)]
    for g in ghosts:
        for s in rng.sample(scanners, GHOST_HEARD_BY):
            s.data[g.upper()] = (BLEDevice(g.upper(), None, {}), _adv(-90))
            s.ts[g.upper()] = time.monotonic() - 100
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

    total = []
    for _cycle in range(CYCLES):
        now = time.monotonic()
        for d in devices:
            for s in heard[d]:
                if _cycle == 0 or rng.random() < FRESH:
                    s.data[d.upper()] = (ble[d], _adv(rng.randint(-95, -50), "Phone" if d in others[:50] else None, mfr[d]))
                    s.ts[d.upper()] = now
        t = time.perf_counter()
        coordinator._async_update_data_internal()
        total.append(time.perf_counter() - t)
    total = sorted(total[20:])
    n = len(total)
    print(
        f"\ncycle ms: mean {sum(total) / n * 1000:.2f} p50 {total[n // 2] * 1000:.2f} "
        f"p90 {total[int(n * 0.9)] * 1000:.2f} max {total[-1] * 1000:.2f}"
    )
    for k, v in phases.items():
        print(f"  {k}: {v / CYCLES * 1000:.2f} ms/cycle")
    print(f"  devices {len(coordinator.devices)} remembered {sum(len(s.data) for s in scanners)}")
