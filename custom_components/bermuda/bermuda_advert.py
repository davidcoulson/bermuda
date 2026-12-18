"""
Bermuda's internal representation of a device to scanner relationship.

This can also be thought of as the representation of an advertisement
received by a given scanner, in that it's the advert that links the
device to a scanner. Multiple scanners will receive a given advert, but
each receiver experiences it (well, the rssi) uniquely.

Every bluetooth scanner is a BermudaDevice, but this class
is the nested entry that gets attached to each device's `scanners`
dict. It is a sub-set of a 'device' and will have attributes specific
to the combination of the scanner and the device it is reporting.
"""

from __future__ import annotations

import math
from itertools import islice
from statistics import median
from typing import TYPE_CHECKING, Final

from bluetooth_data_tools import monotonic_time_coarse

from .const import (
    _LOGGER,
    CONF_ATTENUATION,
    CONF_MAX_VELOCITY,
    CONF_REF_POWER,
    CONF_RSSI_OFFSETS,
    CONF_SMOOTHING_SAMPLES,
    DISTANCE_INFINITE,
    DISTANCE_TIMEOUT,
    HIST_KEEP_COUNT,
    HIST_RSSI_KEEP_COUNT,
    PACKET_STAMP_SLACK,
    TILE_SERVICE_UUIDS,
    UPDATE_INTERVAL,
    fast_sampling_scale,
)

# from .const import _LOGGER_SPAM_LESS
from .packet_listener import PacketListener
from .util import clean_charbuf, rssi_to_metres

if TYPE_CHECKING:
    from bleak.backends.scanner import AdvertisementData

    from .bermuda_device import BermudaDevice

# The if instead of min/max triggers PLR1730, but when
# split over two lines, ruff removes it, then complains again.
# so we're just disabling it for the whole file.
# https://github.com/astral-sh/ruff/issues/4244
# ruff: noqa: PLR1730


def advert_is_settled(advert) -> bool:
    """
    Whether an advert is away and already cleared, with no new reading.

    Every branch of BermudaAdvert.calculate_data would leave such an advert
    exactly as it is, so it returns at once - and BermudaDevice.calculate_data
    does not call it at all (one test, here, for both, so they cannot drift).
    The history lists need no trim either: they only grow alongside a new
    stamp, in update_advertisement or add_packet.
    """
    return advert.new_stamp is None and advert.rssi_distance is None and not advert.hist_distance_by_interval


# Instance attributes dump_devices leaves out (BermudaAdvert.to_dict): a counter and two caches.
NOT_DUMPED: Final = frozenset({"fresh_readings", "_hist_gen", "_velo_memo", "_hist_cols"})


class BermudaAdvert:
    """
    Represents details from a scanner relevant to a specific device.

    Effectively a link between two BermudaDevices, being the tracked device
    and the scanner device. So each transmitting device will have a collection
    of these BermudaDeviceScanner entries, one for each scanner that has picked
    up the advertisement.

    This is created (and updated) by the receipt of an advertisement, which represents
    a BermudaDevice hearing an advert from another BermudaDevice, if that makes sense!

    A BermudaDevice's "adverts" property will contain one of these for each
    scanner that has "seen" it.

    """

    # The coordinator update cycle this advert was last calculated in. A
    # metadevice holds the very same advert objects as its source devices
    # (update_metadevices copies the references), so without this the second
    # device to reach a shared advert in a cycle ran calculate_data again:
    # new_stamp was already consumed, so the "no new reading" branch pushed a
    # duplicate entry into hist_distance_by_interval and hist_velocity every
    # cycle, halving the smoothing window and the area hysteresis history for
    # every metadevice (iBeacon, Private BLE, FindMy, Tile).
    calc_cycle: int = -1

    # Fast sampling (CONF_FAST_SAMPLING_INTERVAL). Class defaults keep the
    # dump_devices shape unchanged when it is off; instances only override
    # them when it is on. hist_scale multiplies the history list lengths so
    # they cover the same time span; velocity_min_dt stops the velocity gate
    # comparing readings a fraction of a second apart, where RSSI noise alone
    # looks like a sprint; fresh_readings counts the readings since the last
    # calculate_data (a count, not a stamp: listener packets can share one), and
    # stays out of dump_devices, which still shows calc_stamp.
    hist_scale: int = 1
    velocity_min_dt: float = 0
    calc_stamp: float = 0
    fresh_readings: int = 0

    # Packet listener (CONF_PACKET_LISTENER). packet_stamp is the batch time of the
    # newest reading the listener took (add_packet); packet_until the newest poll stamp
    # that is still one of the listener's packets (cut short when the listener lets the
    # pair go, PacketListener._release); meta_stamp the newest stamp whose
    # advert the poll has read for its other fields since. Class defaults (0) while the
    # listener is off, so update_advertisement and dump_devices are unchanged.
    packet_stamp: float = 0
    packet_until: float = 0
    meta_stamp: float = 0

    # Caches, left out of dump_devices (NOT_DUMPED). _hist_gen counts the changes to the
    # rssi, stamp and distance histories: _take_reading and _update_raw_distance, the only
    # two that write them, bump it (calculate_data only cuts them shorter, and both caches
    # also go by the lengths). _velo_memo is calculate_data's last velocity with what it
    # was worked out from; _hist_cols the history tuples of the last snapshot
    # (api.async_get_advert_snapshot).
    _hist_gen: int = 0
    _velo_memo: tuple | None = None
    _hist_cols: tuple | None = None

    def __hash__(self) -> int:
        """The device-mac / scanner mac uniquely identifies a received advertisement pair."""
        return hash((self.device_address, self.scanner_address))

    def __init__(
        self,
        parent_device: BermudaDevice,  # The device being tracked
        advertisementdata: AdvertisementData,  # The advertisement info from the device, received by the scanner
        options,
        scanner_device: BermudaDevice,  # The scanner device that "saw" it.
    ) -> None:
        self.scanner_address: Final[str] = scanner_device.address
        self.device_address: Final[str] = parent_device.address
        self._device = parent_device
        self.ref_power: float = self._device.ref_power  # Take from parent at first, might be changed by metadevice l8r
        self.apply_new_scanner(scanner_device)

        self.options = options

        self.stamp: float = 0
        self.new_stamp: float | None = None  # Set when a new advert is loaded from update
        self.rssi: float | None = None
        self.tx_power: float | None = None
        self.rssi_distance: float | None = None
        self.rssi_distance_raw: float
        self.stale_update_count = 0  # How many times we did an update but no new stamps were found.
        self.hist_stamp: list[float] = []
        self.hist_rssi: list[int] = []
        self.hist_distance: list[float] = []
        self.hist_distance_by_interval: list[float] = []  # updated per-interval
        self.hist_interval = []  # WARNING: This is actually "age of ad when we polled"
        self.hist_velocity: list[float] = []  # Effective velocity versus previous stamped reading
        self.conf_rssi_offset = self.options.get(CONF_RSSI_OFFSETS, {}).get(self.scanner_address, 0)
        self.conf_ref_power = self.options.get(CONF_REF_POWER)
        self.conf_attenuation = self.options.get(CONF_ATTENUATION)
        self.conf_max_velocity = self.options.get(CONF_MAX_VELOCITY)
        self.conf_smoothing_samples = self.options.get(CONF_SMOOTHING_SAMPLES)
        if (scale := fast_sampling_scale(self.options)) > 1:
            self.hist_scale = scale
            self.velocity_min_dt = UPDATE_INTERVAL
        self.local_name: list[tuple[str, bytes]] = []
        self.manufacturer_data: list[dict[int, bytes]] = []
        self.service_data: list[dict[str, bytes]] = []
        self.service_uuids: list[str] = []

        # Packets the listener heard for this pair before the advert existed come first;
        # the poll's copy of the latest of them then only gives the advert's other fields.
        listener = getattr(getattr(parent_device, "_coordinator", None), "packet_listener", None)
        if isinstance(listener, PacketListener):
            listener.deliver_pending(self)

        # Just pass the rest on to update...
        self.update_advertisement(advertisementdata, self.scanner_device)

    def apply_new_scanner(self, scanner_device: BermudaDevice):
        self.scanner_device = scanner_device  # links to the source device
        if self.scanner_address != scanner_device.address:
            _LOGGER.error("Advert %s received new scanner with wrong address %s", self.__repr__(), scanner_device)
        # Only remote scanners log timestamps, local usb adaptors do not.
        self.scanner_sends_stamps = scanner_device.is_remote_scanner

    # The scanner's name and area are read through to the scanner device
    # rather than copied here: a copy was refreshed only when the scanner
    # object itself was replaced, so a proxy moved to another area (or
    # renamed) kept its old area on every live advert - and on every
    # metadevice sharing them - until the advert was pruned, up to ten
    # minutes later. The area election and the Nearest Scanner sensor read
    # these each cycle.

    @property
    def name(self) -> str:
        """The scanner's current name."""
        return self.scanner_device.name

    @property
    def area_id(self) -> str | None:
        """The scanner's current area id."""
        return self.scanner_device.area_id

    @property
    def area_name(self) -> str | None:
        """The scanner's current area name."""
        return self.scanner_device.area_name

    def update_advertisement(self, advertisementdata: AdvertisementData, scanner_device: BermudaDevice):
        """
        Update gets called every time we see a new packet or
        every time we do a polled update.

        This method needs to update all the history and tracking data for this
        device+scanner combination. This method only gets called when a given scanner
        claims to have data.
        """
        #
        # We might get called without there being a new advert to process, so
        # exit quickly if that's the case (ideally we will catch it earlier in future)
        #
        if scanner_device is not self.scanner_device:
            _LOGGER.debug(
                "Replacing stale scanner device %s with %s", self.scanner_device.__repr__(), scanner_device.__repr__()
            )
            self.apply_new_scanner(scanner_device)

        # BLE RSSI is -127..+20 dBm. Anything else is invalid, and 127 means "not available"
        # (Android sends it); either would turn into a bogus ~0 m distance, so drop the advert.
        if not (math.isfinite(advertisementdata.rssi) and -127 <= advertisementdata.rssi <= 20):
            _LOGGER.debug("Ignoring invalid rssi %s from %s", advertisementdata.rssi, scanner_device.name)
            return

        scanner = self.scanner_device
        new_stamp: float | None = None
        reading_taken = False

        if self.scanner_sends_stamps:
            new_stamp = scanner.async_as_scanner_get_stamp(self.device_address)

            if new_stamp is None:
                self.stale_update_count += 1
                _LOGGER.debug("Advert from %s for %s lacks stamp, unexpected.", scanner.name, self._device.name)
                return

            if self.packet_stamp and new_stamp <= self.meta_stamp:
                # The poll has read this advert already (the listener's readings make
                # self.stamp unfit for this test).
                self.stale_update_count += 1
                return

            if self.packet_stamp and new_stamp <= self.packet_until:
                # The packet listener already took this packet's reading (and any before it).
                # Still read the advert's other fields (names, manufacturer data), once per stamp.
                reading_taken = True

            elif self.stamp > new_stamp:
                # The existing stamp is NEWER, bail but complain on the way.
                self.stale_update_count += 1
                _LOGGER.debug("Advert from %s for %s is OLDER than last recorded", scanner.name, self._device.name)
                return

            elif self.stamp == new_stamp:
                # We've seen this stamp before. Bail.
                self.stale_update_count += 1
                return

        elif self.rssi != advertisementdata.rssi:
            # If the rssi has changed from last time, consider it "new". Since this scanner does
            # not send stamps, this is probably a USB bluetooth adaptor.
            new_stamp = monotonic_time_coarse() - 3.0  # age usb adaptors slightly, since they are not "fresh"
        else:
            # USB Adaptor has nothing new for us, bail.
            return

        # Update our parent scanner's last_seen if we have a new stamp.
        if new_stamp > self.scanner_device.last_seen + 0.01:  # some slight warp seems common.
            _LOGGER.debug(
                "Advert from %s for %s is %.6fs NEWER than scanner's last_seen, odd",
                self.scanner_device.name,
                self._device.name,
                new_stamp - self.scanner_device.last_seen,
            )
            self.scanner_device.last_seen = new_stamp

        if not reading_taken and (len(self.hist_stamp) == 0 or new_stamp is not None):
            # this is the first entry or a new one, bring in the new reading
            # and calculate the distance.
            self._take_reading(advertisementdata.rssi, new_stamp)

        # if self.tx_power is not None and scandata.advertisement.tx_power != self.tx_power:
        #     # Not really an erorr, we just don't account for this happening -
        #     # I want to know if it does.
        #     # AJG 2024-01-11: This does happen. Looks like maybe apple devices?
        #     # Changing from warning to debug to quiet users' logs.
        #     # Also happens with esphome set with long beacon interval tx, as it alternates
        #     # between sending some generic advert and the iBeacon advert. ie, it's bogus for that
        #     # case.
        #     _LOGGER.debug(
        #         "Device changed TX-POWER! That was unexpected: %s %sdB",
        #         self.parent_device_address,
        #         scandata.advertisement.tx_power,
        #     )
        self.tx_power = advertisementdata.tx_power

        # Store each of the extra advertisement fields in historical lists.
        # Track if we should tell the parent device to update its name
        _want_name_update = False
        if advertisementdata.local_name is not None:
            # It's not uncommon to find BT devices with nonascii junk in their
            # local_name (like nulls, \n, etc). Store a cleaned version as str
            # and the original as bytes.
            # Devices may also advert multiple names over time.
            nametuplet = (clean_charbuf(advertisementdata.local_name), advertisementdata.local_name.encode())
            if len(self.local_name) == 0 or self.local_name[0] != nametuplet:
                self.local_name.insert(0, nametuplet)
                del self.local_name[HIST_KEEP_COUNT:]
                # Lets see if we should pass the new name up to the parent device.
                if self._device.name_bt_local_name is None or len(self._device.name_bt_local_name) < len(nametuplet[0]):
                    self._device.name_bt_local_name = nametuplet[0]
                    _want_name_update = True

        if len(self.manufacturer_data) == 0 or self.manufacturer_data[0] != advertisementdata.manufacturer_data:
            self.manufacturer_data.insert(0, advertisementdata.manufacturer_data)

            # If manufacturing data changes, we call the update. This is because iBeacons might change their
            # sent details, in which case we need to re-match them.
            self._device.process_manufacturer_data(self)
            _want_name_update = True
            del self.manufacturer_data[HIST_KEEP_COUNT:]

        if len(self.service_data) == 0 or self.service_data[0] != advertisementdata.service_data:
            self.service_data.insert(0, advertisementdata.service_data)
            if advertisementdata.service_data not in self.manufacturer_data[1:]:
                _want_name_update = True
            del self.service_data[HIST_KEEP_COUNT:]

        for service_uuid in advertisementdata.service_uuids:
            if service_uuid not in self.service_uuids:
                self.service_uuids.insert(0, service_uuid)
                _want_name_update = True
                del self.service_uuids[HIST_KEEP_COUNT:]
                if service_uuid in TILE_SERVICE_UUIDS:
                    # Tiles carry no manufacturer data, so the manufacturer-data
                    # hook above never sees them; this is where they are recognised.
                    self._device.process_tile(self)

        if _want_name_update:
            self._device.make_name()

        # Finally, save the new advert timestamp (the listener already set it for its reading).
        if reading_taken:
            self.meta_stamp = new_stamp
        else:
            self.new_stamp = new_stamp
            if self.packet_stamp:
                self.meta_stamp = new_stamp or 0

    def _take_reading(self, rssi, new_stamp: float | None) -> None:
        """Add one rssi reading, heard at new_stamp, to the history lists."""
        self._hist_gen += 1
        self.rssi = rssi
        self.hist_rssi.insert(0, self.rssi)

        self._update_raw_distance(reading_is_new=True)

        # Note: this is not actually the interval between adverts,
        # but rather a function of our UPDATE_INTERVAL plus the packet
        # interval. The bluetooth integration does not currently store
        # interval data, only stamps of the most recent packet.
        # So it more accurately reflects "How much time passed between
        # the two last packets we observed" - which should be a multiple
        # of the true inter-packet interval. For stamps from local bluetooth
        # adaptors (usb dongles) it reflects "Which update cycle last saw a
        # different rssi", which will be a multiple of our update interval.
        if new_stamp is not None and self.stamp is not None:
            _interval = new_stamp - self.stamp
        else:
            _interval = None
        self.hist_interval.insert(0, _interval)

        self.stamp = new_stamp or 0
        self.hist_stamp.insert(0, self.stamp)
        if self.hist_scale > 1:
            self.fresh_readings += 1
        # calculate_data() only runs for tracked devices; bound the lists here too.
        keep, keep_rssi = HIST_KEEP_COUNT * self.hist_scale, HIST_RSSI_KEEP_COUNT * self.hist_scale
        del self.hist_rssi[keep_rssi:]
        del self.hist_stamp[keep_rssi:]
        del self.hist_interval[keep:]
        del self.hist_distance[keep:]

    def add_packet(self, rssi, stamp: float) -> bool:
        """
        Take one packet's reading from the packet listener: its rssi, stamped with its batch's arrival.

        Several packets of one batch share a stamp; each is its own reading. The poll later
        finds the same advert in habluetooth's store and only reads its other fields (see
        packet_stamp in update_advertisement). False when the reading is not taken.
        """
        # Same limits as update_advertisement, and -127 as the coordinator drops it (BlueZ's absent device).
        if not (isinstance(rssi, int) and -127 < rssi <= 20) or stamp < self.stamp:
            return False
        keep = HIST_KEEP_COUNT * self.hist_scale
        if self.fresh_readings >= keep // 2:
            # A burst: the cycle's median folds at most half the history, all of it still there.
            return False
        if len(self.hist_distance) >= keep and self.hist_stamp[keep - 2] > stamp - self.velocity_min_dt:
            # This reading would push out the last one old enough for the velocity gate to compare with.
            return False
        self.packet_stamp = stamp
        self.packet_until = stamp + PACKET_STAMP_SLACK
        if stamp > self.scanner_device.last_seen:
            self.scanner_device.last_seen = stamp
        self._take_reading(rssi, stamp)
        self.new_stamp = stamp
        return True

    def _update_raw_distance(self, reading_is_new=True) -> float:
        """
        Converts rssi to raw distance and updates history stack and
        returns the new raw distance.

        reading_is_new should only be called by the regular update
        cycle, as it creates a new entry in the histories. Call with
        false if you just need to set / override distance measurements
        immediately, perhaps between cycles, in order to reflect a
        setting change (such as altering a device's ref_power setting).
        """
        # Check if we should use a device-based ref_power
        if self.ref_power == 0:  # No user-supplied per-device value
            # use global default
            ref_power = self.conf_ref_power
        else:
            ref_power = self.ref_power

        distance = rssi_to_metres(self.rssi + self.conf_rssi_offset, ref_power, self.conf_attenuation)
        self.rssi_distance_raw = distance
        self._hist_gen += 1
        if reading_is_new:
            # Add a new historical reading
            self.hist_distance.insert(0, distance)
            # don't insert into hist_distance_by_interval, that's done by the caller.
        elif self.rssi_distance is not None:
            # We are over-riding readings between cycles.
            # We will force the new measurement, but only if we were
            # already showing a "current" distance, as we don't want
            # to "freshen" a measurement that was already out of date,
            # hence the elif not none above.
            self.rssi_distance = distance
            if len(self.hist_distance) > 0:
                self.hist_distance[0] = distance
            else:
                self.hist_distance.append(distance)
            if len(self.hist_distance_by_interval) > 0:
                self.hist_distance_by_interval[0] = distance
            # We don't else because we don't want to *add* a hist-by-interval reading, only
            # modify in-place.
        return distance

    def set_ref_power(self, value: float) -> float | None:
        """
        Set a new reference power and return the resulting distance.

        Typically called from the parent device when either the user changes the calibration
        of ref_power for a device, or when a metadevice takes on a new source device, and
        propagates its own ref_power to our parent.

        Note that it is unlikely to return None as its only returning the raw, not filtered
        distance = the exception being uninitialised entries.
        """
        # When the user updates the ref_power we want to reflect that change immediately,
        # and not subject it to the normal smoothing algo.
        # But make sure it's actually different, in case it's just a metadevice propagating
        # its own ref_power without need.
        if value != self.ref_power:
            self.ref_power = value
            if self.rssi is None:  # no valid reading yet (eg first advert had an invalid rssi)
                return None
            return self._update_raw_distance(False)
        return self.rssi_distance_raw

    def _cycle_reading(self) -> float:
        """
        The one distance this cycle adds to the smoothing history.

        Fast sampling may have brought in several readings since the last
        cycle. They are folded into one entry, so the smoothing window stays
        conf_smoothing_samples cycles long; the median keeps one reflection
        from dragging it. Otherwise it is simply the latest raw distance.
        """
        if self.hist_scale > 1:
            fresh = self.hist_distance[: self.fresh_readings]
            if len(fresh) > 1:
                return median(fresh)
        return self.rssi_distance_raw

    def _peak_velocity(self, raw) -> float:
        """The velocity gate's figure for ``raw`` against the reading history (see calculate_data)."""
        if len(self.hist_stamp) > 1:
            # How far (away) did it travel in how long?
            # we check this reading against the recent readings to find
            # the peak average velocity we are alleged to have reached.
            # With fast sampling, check the reading that will enter the
            # smoothing (the cycle's median), not just the latest one.
            velo_newdistance = raw if self.hist_scale > 1 else self.hist_distance[0]
            velo_newstamp = self.hist_stamp[0]
            peak_velocity = 0
            # walk through the history of distances/stamps, and find
            # the peak
            # The newest earlier reading to compare with: the previous one,
            # or with fast sampling the newest one at least a cycle older
            # (0: none is, so no velocity).
            first = 1
            if self.velocity_min_dt:
                first = next(
                    (
                        i
                        for i in range(1, min(len(self.hist_stamp), len(self.hist_distance)))
                        if velo_newstamp - self.hist_stamp[i] >= self.velocity_min_dt
                    ),
                    0,
                )
            if first:
                delta_t = velo_newstamp - self.hist_stamp[first]
                delta_d = velo_newdistance - self.hist_distance[first]
                if delta_t > 0:
                    peak_velocity = delta_d / delta_t
            # if our initial reading is an approach, we are done here
            if peak_velocity >= 0:
                # islice avoids copying the (small, HIST_KEEP_COUNT-bounded) lists
                # that a [2:] slice would allocate on every call.
                for old_distance, old_stamp in zip(
                    islice(self.hist_distance, first + 1, None),
                    islice(self.hist_stamp, first + 1, None),
                    strict=False,
                ):
                    if old_stamp is None:
                        continue  # Skip this iteration if hist_stamp[i] is None

                    delta_t = velo_newstamp - old_stamp
                    if delta_t <= 0 or delta_t < self.velocity_min_dt:
                        # Additionally, skip if delta_t is zero or negative
                        # to avoid division by zero
                        continue
                    delta_d = velo_newdistance - old_distance

                    velocity = delta_d / delta_t

                    # Don't use max() as it's slower.
                    if velocity > peak_velocity:  # noqa: RUF100, PLR1730
                        # but on subsequent comparisons we only care if they're faster retreats
                        peak_velocity = velocity
            # we've been through the history and have peak velo retreat, or the most recent
            # approach velo.
            velocity = peak_velocity
        else:
            # There's no history, so no velocity
            velocity = 0
        return velocity

    def calculate_data(self):
        """
        Filter and update distance estimates.

        All smoothing and noise-management of the distance between a scanner
        and a device should be done in this method, as it is
        guaranteed to be called on every update cycle, for every
        scanner that has ever reported an advert for this device
        (even if it is not reporting one currently).

        If new_stamp is None it implies that the scanner has not reported
        an updated advertisement since our last update cycle,
        so we may need to check if this device should be timed
        out or otherwise dealt with.

        If new_stamp is not None it means we just had an updated
        rssi_distance_raw value which should be processed.

        This is called by self.update, but should also be called for
        any remaining scanners that have not sent in an update in this
        cycle. This is mainly beacuse usb/bluez adaptors seem to flush
        their advertisement lists quicker than we time out, so we need
        to make sure we still update the scanner entry even if the scanner
        no longer carries advert history for this device.

        Note: Noise in RSSI readings is VERY asymmetric. Ultimately,
        a closer distance is *always* more accurate than a previous
        more distant measurement. Any measurement might be true,
        or it is likely longer than the truth - and (almost) never
        shorter.

        For a new, long measurement to be true, we'd want to see some
        indication of rising measurements preceding it, or at least a
        long time since our last measurement.

        It's tempting to treat no recent measurement as implying an increase
        in distance, but doing so would wreak havoc when we later try to
        implement trilateration, so better to simply cut a sensor off as
        "away" from a scanner when it hears no new adverts. DISTANCE_TIMEOUT
        is how we decide how long to wait, and should accommodate for dropped
        packets and for temporary occlusion (dogs' bodies etc)
        """
        new_stamp = self.new_stamp  # should have been set by update()

        if advert_is_settled(self):
            # Already away and already cleared, with nothing new: every branch
            # below would leave this advert exactly as it is. Most adverts are
            # in this state most of the time - on a 58-scanner install 16,500
            # adverts were walked every 1.05 s (975k calls a minute, ~3 % of
            # the event loop), nearly all of them long silent. The history
            # lists need no trim here either: they only grow alongside a new
            # stamp, in update_advertisement.
            return

        self.new_stamp = None  # Clear so we know if an update is missed next cycle

        if self.rssi_distance is None and new_stamp is not None:
            # DEVICE HAS ARRIVED!
            # We have just newly come into range (or we're starting up)
            # accept the new reading as-is.
            self.rssi_distance = self._cycle_reading()
            # And ensure the smoothing history gets a fresh start

            if self.rssi_distance is not None:
                # clear tends to be more efficient than re-creating
                # and might have fewer side-effects.
                self.hist_distance_by_interval.clear()
                self.hist_distance_by_interval.append(self.rssi_distance)

        elif new_stamp is None and (self.stamp is None or self.stamp < monotonic_time_coarse() - DISTANCE_TIMEOUT):
            # DEVICE IS AWAY!
            # Last distance reading is stale, mark device distance as unknown.
            self.rssi_distance = None
            # Clear the smoothing history
            if len(self.hist_distance_by_interval) > 0:
                self.hist_distance_by_interval.clear()

        else:
            # The reading this cycle adds to the smoothing history.
            raw = self._cycle_reading()

            # Add the current reading (whether new or old) to
            # a historical log that is evenly spaced by update_interval.

            # Verify the new reading is vaguely sensible. If it isn't, we
            # ignore it by duplicating the last cycle's reading.
            # The walk reads only the histories and ``raw`` (hist_scale and velocity_min_dt
            # are set once, in __init__). A cycle with no new reading asks the same question
            # again - most cycles, as an advert is walked until it times out - so the answer
            # is kept until one of them changes.
            velo_key = (self._hist_gen, raw, len(self.hist_distance), len(self.hist_stamp))
            memo = self._velo_memo
            if memo is not None and memo[0] == velo_key:
                velocity = memo[1]
            else:
                velocity = self._peak_velocity(raw)
                self._velo_memo = (velo_key, velocity)

            self.hist_velocity.insert(0, velocity)

            if velocity > self.conf_max_velocity:
                if self._device.create_sensor:
                    _LOGGER.debug(
                        "This sparrow %s flies too fast (%2fm/s), ignoring",
                        self._device.name,
                        velocity,
                    )

                # Discard the bogus reading by duplicating the last
                if len(self.hist_distance_by_interval) > 0:
                    self.hist_distance_by_interval.insert(0, self.hist_distance_by_interval[0])
                else:
                    # If nothing to duplicate, just plug in the raw distance.
                    self.hist_distance_by_interval.insert(0, raw)
            else:
                self.hist_distance_by_interval.insert(0, raw)

            # trim the log to length
            if len(self.hist_distance_by_interval) > self.conf_smoothing_samples:
                del self.hist_distance_by_interval[self.conf_smoothing_samples :]

            # Calculate a moving-window average, that only includes
            # historical values if they're "closer" (ie more reliable).
            #
            # This might be improved by weighting the values by age, but
            # already does a fairly reasonable job of hugging the bottom
            # of the noisy rssi data. A better way to control the maximum
            # slope angle (other than increasing bucket count) might be
            # helpful, but probably dependent on use-case.
            #
            # This rescans hist_distance_by_interval (bounded by
            # conf_smoothing_samples, default 20) from scratch every call rather
            # than updating a running total incrementally. That was profiled
            # against a real, fairly dense install (61 scanners / ~5600
            # device-scanner adverts): ~2.4ms per full update cycle, ~0.2% of the
            # default 1.05s update interval. An incremental version is possible
            # (a monotonic run-length stack of prefix-minimums), but it's
            # materially more complex and this is a physical positioning
            # calculation - not worth the correctness risk for a sub-1% saving
            # at that scale. Revisit if conf_smoothing_samples or the
            # device/scanner count grow much larger than that.
            dist_total: float = 0
            local_min: float = raw or DISTANCE_INFINITE
            for distance in self.hist_distance_by_interval:
                if distance is not None and distance <= local_min:
                    local_min = distance
                dist_total += local_min

            if (_hist_dist_len := len(self.hist_distance_by_interval)) > 0:
                movavg = dist_total / _hist_dist_len
            else:
                movavg = local_min

            # Finally, set the new, smoothed rssi_distance value.
            # The average is only helpful if it's lower than the actual reading.
            if raw is None or movavg < raw:
                self.rssi_distance = movavg
            else:
                self.rssi_distance = raw

        if self.hist_scale > 1:
            self.calc_stamp = self.stamp  # not used any more; kept so dump_devices keeps its fields
            self.fresh_readings = 0

        # Trim our history lists
        keep, keep_rssi = HIST_KEEP_COUNT * self.hist_scale, HIST_RSSI_KEEP_COUNT * self.hist_scale
        del self.hist_distance[keep:]
        del self.hist_interval[keep:]
        del self.hist_rssi[keep_rssi:]
        del self.hist_stamp[keep_rssi:]
        del self.hist_velocity[HIST_KEEP_COUNT:]

    def to_dict(self):
        """Convert class to serialisable dict for dump_devices."""
        # using "is" comparisons instead of string matching means
        # linting and typing can catch errors.
        out = {}
        for var, val in vars(self).items():
            if var in NOT_DUMPED:
                continue
            if val == self.options:
                # skip certain vars that we don't want in the dump output.
                continue
            if val in [self.options, self._device, self.scanner_device]:
                # objects we might want to represent but not fully iterate etc.
                out[var] = val.__repr__()
                continue
            if val is self.local_name:
                out[var] = {}
                for namestr, namebytes in self.local_name:
                    out[var][namestr] = namebytes.hex()
                continue
            if val is self.manufacturer_data:
                out[var] = {}
                for manrow in self.manufacturer_data:
                    for manid, manbytes in manrow.items():
                        out[var][manid] = manbytes.hex()
                continue
            if val is self.service_data:
                out[var] = {}
                for svrow in self.service_data:
                    for svid, svbytes in svrow.items():
                        out[var][svid] = svbytes.hex()
                continue
            if isinstance(val, str | int):
                out[var] = val
                continue
            if isinstance(val, float):
                out[var] = round(val, 4)
                continue
            if isinstance(val, list):
                out[var] = []
                for row in val:
                    if isinstance(row, float):
                        out[var].append(round(row, 4))
                    else:
                        out[var].append(row)
                continue
            out[var] = val.__repr__()
        return out

    def __repr__(self) -> str:
        """Help debugging by giving it a clear name instead of empty dict."""
        return f"{self.device_address}__{self.scanner_device.name}"
