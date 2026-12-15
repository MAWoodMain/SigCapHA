"""Per-device sequencing, aggregation and availability."""

import logging
from datetime import timedelta

from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)
from homeassistant.util import dt as dt_util

from .const import DEFAULT_INTERVAL, DOMAIN, INTERVAL, TIMEOUT
from .telemetry import Packet, Window


class SigCapCoordinator(DataUpdateCoordinator[dict]):
    def __init__(self, hass, entry):
        super().__init__(
            hass, logging.getLogger(__name__), name=entry.title, config_entry=entry
        )
        self.mac = entry.unique_id
        self.interval = entry.options.get(INTERVAL, DEFAULT_INTERVAL)
        self.last_update_success = False
        self.last: Packet | None = None
        self.boot = None
        self.window = Window()
        self._expiry = None
        self._publish_at = 0.0
        self._missed = 0
        self._firmware = None

    @callback
    def stop(self):
        if self._expiry:
            self._expiry.cancel()
            self._expiry = None

    @callback
    def expire(self):
        self.stop()
        self.window = Window()
        self.last_update_success = False
        self.async_update_listeners()

    @callback
    def receive(self, p: Packet) -> None:
        if p.mac != self.mac:
            return
        now = self.hass.loop.time()
        previous = self.last
        if previous:
            advance = (p.seq - previous.seq) & 0xFFFFFFFF
            # A delayed datagram also has lower uptime. Only accept a new
            # epoch when both counters have fallen and uptime is well behind.
            reboot = (
                p.uptime < previous.uptime
                and p.seq <= previous.seq
                and (previous.uptime - p.uptime > 3 or not self.last_update_success)
            )
            if reboot:
                self.window = Window()
                self._missed = 0
                self.boot = None
                self._publish_at = 0
            elif not 0 < advance < 0x80000000 or p.uptime < previous.uptime:
                return
            else:
                self._missed += advance - 1
        if self.boot is None:
            self.boot = dt_util.utcnow() - timedelta(seconds=p.uptime)
        self.last = p
        self.stop()
        self._expiry = self.hass.loop.call_later(TIMEOUT, self.expire)
        if self._firmware != p.firmware:
            registry = dr.async_get(self.hass)
            if device := registry.async_get_device_by_identifier(
                (DOMAIN, self.mac), self.config_entry.entry_id
            ):
                registry.async_update_device(device.id, sw_version=p.firmware)
                self._firmware = p.firmware

        self.window.add(p)
        if (
            self.last_update_success
            and p.valid
            and now < self._publish_at
            and self.interval > 1
        ):
            return
        w = self.window
        self.window = Window()
        self._publish_at = now + self.interval - 0.1 if p.valid else now
        self.async_set_updated_data(
            {
                **(w.readings() if p.valid else {}),
                "net_energy": p.wh / 1000,
                "signal": p.rssi or None,
                "uptime": p.uptime,
                "sample_rate": p.rate,
                "drops": w.drops,
                "skipped": w.skipped,
                "missing_packets": self._missed,
                "calibrated": p.calibrated,
                "streaming": p.mode == "stream",
                "valid": p.valid,
            }
        )

    async def async_request_refresh(self):
        """Push-only device. A manual refresh must never start a capture."""


class SigCapEntity(CoordinatorEntity[SigCapCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, entry, description):
        super().__init__(entry.runtime_data)
        mac = entry.unique_id
        self.entity_description = description
        self._attr_unique_id = f"{mac}_{description.key}"
        self._attr_device_info = dr.DeviceInfo(
            identifiers={(DOMAIN, mac)},
            connections={(dr.CONNECTION_NETWORK_MAC, dr.format_mac(mac))},
            name=entry.title,
            manufacturer="SigCap",
            model="REV A",
        )

    @property
    def available(self):
        return (
            super().available
            and self.coordinator.data.get(self.entity_description.key) is not None
        )
