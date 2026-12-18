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

## Packet listener (`packet_listener`, off by default)

Fast sampling still reads habluetooth's latest advert per device and proxy, so it
misses packets that a newer one replaced within 250 ms, and every packet that shared
an ESPHome batch with a newer one. habluetooth's per-address advert callback cannot
fill the gap: it runs after the Apple noise pre-filter, which drops the Handoff (0x0C)
and 0x0B packets most in-use iPhones and Watches send.

With `packet_listener` on (it needs `fast_sampling_interval` set; on its own it logs a
warning and stays off), Bermuda adds one more handler for
`BluetoothLERawAdvertisementsResponse` to each ESPHome proxy's aioesphomeapi
connection (`packet_listener.py`). It sends nothing to the proxy and does not touch
Home Assistant's own subscription or handler.

- **What it takes.** Every packet from a tracked address (the fast step's set:
  tracked devices and the current source addresses of tracked iBeacon, Private BLE,
  FindMy and Tile metadevices, refreshed each cycle) goes into that proxy's
  `hist_rssi` / `hist_stamp`. Each packet is its own reading, stamped with its batch's
  arrival on the coarse monotonic clock, as habluetooth stamps it. Packets for a
  pair whose device or advert the poll has not created yet wait (the newest 16, for
  5 s); the new advert takes them before the poll's copy, which then only gives the
  other fields. In a burst, a pair takes at most half its history's length between
  two full cycles, so the cycle's median sees every reading it folds, and never a
  reading that would push out the last one old enough (`velocity_min_dt`) for the
  velocity gate to compare with; the rest of the burst is counted in
  `packets_skipped`.
- **No double counting.** The advert remembers the newest stamp the listener took
  (`packet_stamp`). When the poll later finds that packet in habluetooth's store
  (its stamp no more than `PACKET_STAMP_SLACK`, 1 s, after the listener's: the two
  clocks are read a handler call apart, plus any garbage-collection pause between the
  calls), it adds no reading but still reads the advert's other fields
  (names, manufacturer data) once (`meta_stamp`). A newer stamp the listener never saw
  (a proxy it is not attached to, or one reconnected since the last cycle) is the
  poll's to take, as before. Bermuda's start-up advert callback, which can run a full
  cycle from inside a proxy's batch, waits until the batch is handled when the
  listener is on, so the poll never takes a packet before the listener does. When
  the listener stops hearing a pair (its proxy detached or reloaded, the listener
  stopped after an error, the address no longer tracked) the pair goes back to the
  poll at once: its window shrinks to the listener's last packet plus a clock tick
  (`PACKET_RELEASE_SLACK`, 20 ms), so the packets it took are never counted again and
  everything newer is the poll's, and its packets still waiting for an advert are
  dropped. The full cycle checks the proxies' connections before it gathers, so a
  reconnected proxy's new packets are the poll's in that same cycle. Known limits: a
  fast step that runs between a reconnect and the next full cycle skips the new
  connection's packets within 1 s of the listener's last one (a reconnect normally
  takes longer than 1 s), and a stall over 1 s between the two handlers of one batch
  would count one packet twice.
- **Reconnects and reloads.** Each full cycle, before the gather, it checks every loaded ESPHome entry's
  current connection, attaches to new ones and removes its handler from replaced ones.
  Disconnected or unloaded proxies are left to the poll. Every handler is removed on
  unload, on an options reload and on `reload_code`.
- **Failure modes.** It reads ESPHome's `entry.runtime_data.client` and aioesphomeapi's
  private `APIClient._connection`. If either is missing, or the message class cannot
  be imported, it logs one warning and that proxy (or all of them) stays on the poll.
  Each ESPHome entry is read on its own, so one odd entry leaves the others attached,
  and handlers on gone entries come off whatever happened. The message class is
  looked up at the first loaded ESPHome entry, when ESPHome has already imported it.
  Nothing in the handler can raise into aioesphomeapi's read path: the first error
  logs one warning, stops the listener, and the next cycle removes its handlers.
- **Cost** (`BENCH_PACKETS=1` with the fast-sampling bench command above, dev
  container): 2.4-2.9 µs per tracked packet (mostly the reading itself: the distance
  and the list inserts), 0.2 µs per untracked packet (one dict lookup). At the house's
  estimated 500-1,000 tracked packets a second, that is ~1.5-3 ms of main-loop time a
  second. The fast step keeps running beside it as the fallback.
- **Expected gain** (from the 2026-12-18 supply study, floors): all tracked pairs
  388 → at least 446 readings a second; phones on wired / dual-radio proxies
  2.1 → at least 3.1 a second; phones on single-radio proxies 0.62 → at least 0.70;
  collars roughly unchanged. Single-radio proxies still hear only ~12-14 % of packets.

### Checking it on the box (read-only, after install and switch-on)

1. **Diagnostics** (Bermuda's config entry, Download diagnostics): `packet_listener`
   shows `active: true`, `failed: false`, `proxies_attached` close to the number of
   ESPHome Bluetooth proxies (~148), and `packets_taken` rising between two downloads a
   minute apart. `packets_skipped` counts tracked packets not taken: burst packets
   past the cap, packets that waited over 5 s for an advert, and packets dropped when a
   pair went back to the poll. A large share means a device sending faster than the cap
   allows, adverts made late, or proxies that reconnect often.
2. **Log**: no `Packet listener` warnings after the reload.
3. **Readings per pair**: a `bermuda.dump_devices` with `configured_devices: true`,
   counted with the supply study's `rates.py` / `totals.py`, against `supply.md`'s
   table. Wired phone pairs should rise from ~2.1 to 3 or more readings a second.
4. **Double-count check**: collars on single-radio proxies lose nothing to the poll
   today (0.13 readings a second per pair). They must stay near 0.13; about 0.26 would
   mean the poll is counting the listener's readings again. In the same dump, tracked
   adverts on ESPHome proxies have `packet_stamp` equal to `stamp` or within a second
   of it.
5. **Cost**: `sensor.home_assistant_core_cpu_percent`, an hour before against an hour
   after; expect under ~1 point more.
6. **Undo**: `bermuda.set_options` with `packet_listener: false` (Bermuda reloads).

## Not verified

- Not run on the house (Home Assistant 10.2.3.6), nor on habluetooth 7.2.1.
  The fast step reads habluetooth's private `_previous_service_info` (there is
  no public per-address stamp lookup); a proxy without it is skipped, so a
  habluetooth change would quietly turn fast sampling off rather than break.
- Real main-loop cost on the HA box, and how many devices the house tracks.
- Whether the per-cycle median improves Sextant's positions in practice.
- The packet listener: not run against a real ESPHome connection (tests use a fake one),
  not on the house, and not with the box's aioesphomeapi 46.30.0 beyond reading its code.
