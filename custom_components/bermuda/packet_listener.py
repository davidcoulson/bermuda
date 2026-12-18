"""
Packet listener (CONF_PACKET_LISTENER): a copy of every advert packet ESPHome proxies send.

habluetooth keeps only each proxy's latest advert per device, so the poll (the full
cycle, and the fast step between cycles) misses every packet that a newer one
overwrote first, and every packet that shared a batch with a newer one. Its
per-address advert callback cannot help: it runs after habluetooth's Apple noise
filter, which drops the Handoff (0x0C) and 0x0B packets most in-use iPhones and
Watches send.

ESPHome proxies send adverts to Home Assistant in batches
(BluetoothLERawAdvertisementsResponse) over their API connection, and aioesphomeapi
calls every handler registered for that message type. This adds one more handler
per proxy. It sends nothing to the proxy and leaves Home Assistant's own
subscription and handler alone. Each packet from a tracked address goes into that
proxy's advert history, stamped like habluetooth stamps it: the batch's arrival on
the coarse monotonic clock.

shortcut: reads ESPHome's ``entry.runtime_data.client`` and aioesphomeapi's private
``APIClient._connection``; there is no public per-packet hook. Anything missing or of
another shape is logged once and that proxy is left to the poll, so a Home
Assistant update turns the listener off rather than breaking Bermuda. Upgrade to a
public hook if habluetooth's per-address callback ever runs before the Apple filter.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from bluetooth_data_tools import monotonic_time_coarse
from homeassistant.config_entries import ConfigEntryState

from .const import _LOGGER, PACKET_RELEASE_SLACK
from .util import mac_norm

if TYPE_CHECKING:
    from collections.abc import Callable

    from .coordinator import BermudaDataUpdateCoordinator

ESPHOME_DOMAIN = "esphome"


# Packets for a tracked device heard before the poll has made its advert for that proxy
# wait here, at most this many per pair and this long, for the advert to take them.
PENDING_MAX = 16
PENDING_SECS = 5.0


def raw_advertisements_type() -> type | None:
    """
    The raw advert batch message class of aioesphomeapi, or None when it cannot be had.

    Only called once a loaded ESPHome entry exists, so ESPHome has imported the module
    already and this does no import work on the event loop.
    """
    try:
        from aioesphomeapi import BluetoothLERawAdvertisementsResponse  # noqa: PLC0415
    except Exception:  # noqa: BLE001 - missing, or a version that fails to import: leave it to the poll
        return None
    return BluetoothLERawAdvertisementsResponse


def mac_to_int(address: str) -> int | None:
    """The 48-bit integer ESPHome sends for an address like AA:BB:CC:DD:EE:FF, or None."""
    digits = address.replace(":", "")
    if len(digits) != 12:
        return None
    try:
        return int(digits, 16)
    except ValueError:
        return None


class PacketListener:
    """One extra raw-advert handler on each ESPHome proxy's API connection."""

    def __init__(self, coordinator: BermudaDataUpdateCoordinator) -> None:
        self._coordinator = coordinator
        self._msg_type: type | None = None  # resolved at the first loaded ESPHome entry
        # ESPHome entry_id -> (the connection it is attached to, its remove callable, proxy address, its handler)
        self._attached: dict[str, tuple[Any, Callable[[], None], str, Any]] = {}
        # Integer address as ESPHome sends it -> Bermuda's device key (lower-case mac).
        self._targets: dict[int, str] = {}
        self._targets_from: frozenset[str] | None = None
        # (device address, proxy address) -> [(rssi, stamp)]: packets with no advert to go in yet.
        self._pending: dict[tuple[str, str], list[tuple[int, float]]] = {}
        self._warned: set[str] = set()
        self.failed = False
        self.closed = False
        self.packets = 0  # readings taken
        # Tracked packets not taken: refused by add_packet, pushed out of a full wait list,
        # waited too long for an advert, or dropped when their pair went back to the poll.
        self.packets_skipped = 0

    def _warn_once(self, key: str, msg: str, *args, exc_info: bool = False) -> None:
        if key not in self._warned:
            self._warned.add(key)
            _LOGGER.warning(msg + "; tracked devices keep their polled readings", *args, exc_info=exc_info)

    @property
    def active(self) -> bool:
        return not self.failed and not self.closed

    def set_addresses(self, addresses: frozenset[str]) -> None:
        """The tracked addresses (upper-case, as the fast step collects them, rotating ones included)."""
        if addresses is self._targets_from:
            return
        targets = {}
        for address in addresses:
            if (key := mac_to_int(address)) is not None:
                targets[key] = mac_norm(address)
        gone = set(self._targets.values()) - set(targets.values())
        self._targets, self._targets_from = targets, addresses
        if gone:
            self._release(keys=gone)

    def _release(self, scanner_address: str | None = None, keys=None) -> None:
        """
        Give pairs the listener stops hearing (detached, failed, address untracked) back to the poll.

        update_advertisement skips a poll reading up to an advert's packet_until (the
        listener's newest reading + PACKET_STAMP_SLACK). Cutting that to just after the
        listener's last packet keeps the packets it took from being counted again, but
        leaves every later one to the poll. Packets still waiting for an advert are
        dropped: a new advert taking them would open the window again.
        """
        devices = self._coordinator.devices
        for key in list(self._targets.values()) if keys is None else keys:
            if (device := devices.get(key)) is None:
                continue
            if scanner_address is None:
                adverts = device.adverts.values()
            else:
                adverts = (device.adverts.get((key, scanner_address)),)
            for advert in adverts:
                if advert is not None and advert.packet_stamp:
                    advert.packet_until = min(advert.packet_until, advert.packet_stamp + PACKET_RELEASE_SLACK)
        for pair in [
            k
            for k in self._pending
            if (keys is None or k[0] in keys) and (scanner_address is None or k[1] == scanner_address)
        ]:
            self.packets_skipped += len(self._pending.pop(pair))

    def refresh(self) -> None:
        """Attach to every loaded ESPHome proxy's current connection; drop handlers on gone ones. Never raises."""
        if not self.active:
            if self._attached:
                self.close()
            return
        try:
            self._refresh()
        except Exception:  # noqa: BLE001 - the listener must never break the update cycle
            self._warn_once("refresh", "Packet listener could not attach to the ESPHome proxies", exc_info=True)
        if self._pending:
            cutoff = monotonic_time_coarse() - PENDING_SECS
            for key in [k for k, v in self._pending.items() if v[-1][1] < cutoff]:
                self.packets_skipped += len(self._pending.pop(key))  # in place: the handlers hold this dict

    def deliver_pending(self, advert) -> None:
        """Give a new advert the packets heard for its pair before it existed, oldest first."""
        waiting = self._pending.pop((advert.device_address, advert.scanner_address), None)
        if not waiting:
            return
        cutoff = monotonic_time_coarse() - PENDING_SECS
        for rssi, stamp in waiting:
            if stamp < cutoff or not advert.add_packet(rssi, stamp):
                self.packets_skipped += 1
            else:
                self.packets += 1

    def _esphome_entries(self):
        return self._coordinator.hass.config_entries.async_entries(ESPHOME_DOMAIN)

    def _refresh(self) -> None:
        seen: set[str] = set()
        try:
            for entry in self._esphome_entries():
                try:
                    if self._refresh_entry(entry):
                        seen.add(entry.entry_id)
                except Exception:  # noqa: BLE001 - one odd entry must not stop the others
                    self._warn_once("entry_error", "Packet listener: an ESPHome entry could not be read", exc_info=True)
        finally:
            # Handlers on gone (or unreadable) entries come off whatever happened above.
            for entry_id in [e for e in self._attached if e not in seen]:
                self._detach(entry_id)

    def _refresh_entry(self, entry) -> bool:  # noqa: PLR0911 - one way out per internal it checks
        """Attach to this entry's current connection if it is a proxy Bermuda uses. True when attached."""
        if entry.state is not ConfigEntryState.LOADED:
            return False
        data = getattr(entry, "runtime_data", None)
        client = getattr(data, "client", None)
        info = getattr(data, "device_info", None)
        if client is None or info is None:
            self._warn_once("entry", "Packet listener: an ESPHome entry has no client/device_info (%s)", entry.title)
            return False
        if self._msg_type is None:
            # ESPHome is loaded, so aioesphomeapi is imported: no import work on the event loop here.
            self._msg_type = raw_advertisements_type()
            if self._msg_type is None:
                self.failed = True
                self._warn_once("import", "Packet listener is off: aioesphomeapi's raw advert message is not available")
                return False
        source = getattr(info, "bluetooth_mac_address", None) or getattr(info, "mac_address", None)
        if not source:
            self._warn_once("mac", "Packet listener: an ESPHome entry has no MAC address (%s)", entry.title)
            return False
        scanner = self._coordinator._get_device(source)  # noqa: SLF001
        if scanner is None or not scanner.is_remote_scanner:
            return False  # not a Bluetooth proxy, or not one Bermuda uses yet
        if not hasattr(client, "_connection"):
            self._warn_once("connection", "Packet listener: aioesphomeapi's client has no _connection")
            return False
        connection = client._connection  # noqa: SLF001
        if connection is None:
            return False  # disconnected: the poll carries on, a new connection is picked up next cycle
        current = self._attached.get(entry.entry_id)
        if current is not None and current[0] is connection:
            return True
        if current is not None:
            self._detach(entry.entry_id)
        add = getattr(connection, "add_message_callback", None)
        if add is None:
            self._warn_once("callback", "Packet listener: aioesphomeapi's connection has no add_message_callback")
            return False
        try:
            handler = self._handler_for(mac_norm(scanner.address))
            remove = add(handler, (self._msg_type,))
        except Exception:  # noqa: BLE001 - a changed signature: leave this proxy to the poll
            self._warn_once("add", "Packet listener could not add its handler", exc_info=True)
            return False
        self._attached[entry.entry_id] = (connection, remove, mac_norm(scanner.address), handler)
        return True

    def _detach(self, entry_id: str, *, release: bool = True) -> None:
        _connection, remove, scanner_address, handler = self._attached.pop(entry_id)
        handler.live = False  # if remove() fails below, a handler left on the connection takes nothing more
        if release:
            self._release(scanner_address)
        try:
            remove()
        except Exception:  # noqa: BLE001 - the connection may be gone already
            _LOGGER.debug("Packet listener: removing a handler failed", exc_info=True)

    def close(self) -> None:
        """Remove every handler (unload, reload, reload_code)."""
        self.closed = True
        self._release()  # every pair at once, not once per proxy
        for entry_id in list(self._attached):
            self._detach(entry_id, release=False)

    def _handler_for(self, scanner_address: str) -> Callable[[Any], None]:
        devices = self._coordinator.devices
        pending = self._pending

        def on_raw_advertisements(msg) -> None:
            # Runs inside aioesphomeapi's read path for every batch the proxy sends: nothing may escape.
            if self.failed or self.closed or not on_raw_advertisements.live:
                return
            try:
                now = monotonic_time_coarse()
                targets = self._targets
                advertisements = msg.advertisements
                # Indexed, not iterated: protobuf's repeated-field iterator logs at its end (as in bleak-esphome).
                for i in range(len(advertisements)):
                    adv = advertisements[i]
                    if (key := targets.get(adv.address)) is None:
                        continue
                    device = devices.get(key)
                    advert = device.adverts.get((key, scanner_address)) if device is not None else None
                    if advert is None:
                        # The poll makes the device and advert (it needs habluetooth's copy for the
                        # other fields); the new advert takes these first (BermudaAdvert.__init__).
                        waiting = pending.setdefault((key, scanner_address), [])
                        if len(waiting) >= PENDING_MAX:
                            del waiting[0]  # keep the newest: the poll's copy is the newest
                            self.packets_skipped += 1
                        waiting.append((adv.rssi, now))
                    elif advert.add_packet(adv.rssi, now):
                        self.packets += 1
                        device.last_seen = max(device.last_seen, advert.stamp)
                    else:
                        self.packets_skipped += 1
            except Exception:  # noqa: BLE001
                self.failed = True
                self._warn_once(
                    "handler", "Packet listener stopped: an advert batch had an unexpected shape", exc_info=True
                )
                try:
                    self._release()
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("Packet listener: releasing adverts failed", exc_info=True)

        on_raw_advertisements.live = True  # until _detach
        return on_raw_advertisements

    def diagnostics(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "failed": self.failed,
            "proxies_attached": len(self._attached),
            "tracked_addresses": len(self._targets),
            "pairs_waiting_for_advert": len(self._pending),
            "packets_taken": self.packets,
            "packets_skipped": self.packets_skipped,
        }
