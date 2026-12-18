# Fast sampling

`fast_sampling_interval` (global option, seconds, default `0` = off; when on, 0.1-0.5).
With `0.25`, Bermuda collects new adverts for **tracked** devices four times per
~1 s update cycle, so more readings reach the smoothing. Off, Bermuda behaves
exactly as before (checked against `main` in `tests/test_fast_sampling.py`).

## Why

Home Assistant's Bluetooth layer keeps only each proxy's latest advert per
device. Bermuda polls once every `UPDATE_INTERVAL` (1.05 s), so anything a
device sends between two polls is lost.

## Measurement

`tests/bench_cycle.py` (run with `BENCH=1`), on the dev container (Python 3.14,
habluetooth 7.2.2), not on the Home Assistant box. Load: 148 proxies, 1,000
devices plus the 148 proxies' own beacons and 300 stale adverts, every device
heard by 12 proxies, 70 % of them with a new advert each cycle, 100 cycles.

```
BENCH=1 BENCH_SCANNERS=148 BENCH_DEVICES=1000 BENCH_HEARD_BY=12 BENCH_TRACKED=50 BENCH_CYCLES=100 \
  BENCH_FAST=0.25 pytest tests/bench_cycle.py -s
```

| | 50 tracked | 150 tracked |
|---|---|---|
| Full cycle today | 60 ms | 66 ms |
| of which gather (pulling adverts from every proxy) | 58 ms | 59 ms |
| of which metadevices / pruning | 0.8 ms | 0.8 ms |
| of which distance, smoothing, area (per device) | ~1 ms | ~6 ms |
| Main-loop time per second today | 57 ms | 63 ms |
| (a) `UPDATE_INTERVAL` 0.25 s: per second | ~240 ms | ~265 ms |
| (b) fast collect, one step | 2.6 ms | 7.4 ms |
| (b) full cycle with fast sampling on | 63 ms | 73 ms |
| (b) per second (full cycle + 4 steps) | 70 ms (+23 %) | 97 ms (+54 %) |

The fast-step numbers are a worst case: every tracked device re-heard by most
of its 12 proxies every 250 ms. A step that finds nothing new only does the
dictionary lookups.

## Options compared

- **(a) Lower `UPDATE_INTERVAL`.** Runs the whole cycle, 90 % of which is
  walking every advert every proxy remembers, four times as often: ~4x the
  main-loop time. Rejected.
- **(b) Split cycle (chosen).** A timer runs `_async_fast_collect` between full
  cycles. It looks up only the tracked addresses (tracked devices plus the
  source addresses of tracked iBeacon / Private BLE / FindMy / Tile
  metadevices) in each proxy's latest-advert store, and loads any new one into
  that advert's history. Distance, smoothing and area work stays in the 1 s
  cycle. Cost scales with tracked devices, not with everything in range.
- **(c) Home Assistant advert callbacks.** The change-driven
  `bluetooth.async_register_callback` does not fire for adverts whose data is
  unchanged, so it misses most RSSI updates (Bermuda's own callback comment
  says the same). habluetooth 7.2.2 / HA 2026.10 do have
  `async_register_advertisement_callback`, which fires for every packet from
  every proxy, per address. It would give every packet, not just one per
  250 ms, but needs per-address registration kept in step with rotating
  private addresses, runs inside habluetooth's per-packet hot path, and was not
  checked on the house's habluetooth 7.2.1. A good follow-up, not the first step.

## How the extra readings are used

- **Raw history** (`hist_rssi`, `hist_stamp`, what Sextant's snapshot reads):
  every collected reading lands here. The list lengths are multiplied by the
  factor `ceil(1.05 / interval) + 1` (6 at 0.25 s: the fast step's readings
  plus the full cycle's own), so at the most readings a device can give
  (~5.2 a second) they still cover ~18 s: 96 entries instead of 16.
- **Smoothing** (`hist_distance_by_interval`): still one entry per full cycle,
  now the **median** of the readings since the last cycle (or the single
  reading, as before). `smoothing_samples` keeps meaning "cycles", so 10 still
  covers ~10.5 s; the gain is a less noisy entry per cycle.
- **Velocity gate**: checks the cycle's median (the value that enters the
  smoothing) against the newest reading at least one cycle (1.05 s) older,
  instead of the latest reading against the previous one. With readings
  0.25 s apart, normal RSSI noise would otherwise look like 4x the speed and
  get readings thrown away. `hist_distance` is scaled like the raw lists, so
  the gate looks back as far as before.
- `rssi_distance_raw` is still the latest single reading.

## What to expect

- Phones and watches (advertise several times a second, on wired and
  dual-radio proxies): up to 4 readings per proxy per cycle instead of 1.
- Pet collars (every 0.8 s): today the 1.05 s poll keeps ~0.95 of their 1.25
  adverts a second (about a quarter lost); a 250 ms poll catches nearly all,
  about 30 % more readings.
- Single-radio Wi-Fi proxies (hear a device every 4-8 s): no change.

## Compatibility

- Off: identical distances and identical `dump_devices` fields (the new
  per-advert values are class defaults and only appear on adverts when on).
- On: `dump_devices` adverts gain `hist_scale`, `velocity_min_dt`,
  `calc_stamp`, and their history lists are longer. The snapshot API shape is
  unchanged; `history` / `hist_rssi` carry up to 96 samples instead of 16, so
  Sextant's 15 s median gets more samples and its snapshot payload grows.
- Local USB adapters give no stamps and are left to the full cycle.
- Intervals outside 0.1-0.5 s are refused by the options flow and the API
  (shorter would hog the loop, longer would not add a reading per cycle); a
  stored value outside it is clamped.
- An exception inside the fast step is logged (rate-limited) and the step
  skipped; the full cycle is unaffected.

## Not verified

- Not run on the house (Home Assistant 10.2.3.6), nor on habluetooth 7.2.1.
  The fast step reads habluetooth's private `_previous_service_info` (there is
  no public per-address stamp lookup); a proxy without it is skipped, so a
  habluetooth change would quietly turn fast sampling off rather than break.
- Real main-loop cost on the HA box, and how many devices the house tracks.
- Whether the per-cycle median improves Sextant's positions in practice.
