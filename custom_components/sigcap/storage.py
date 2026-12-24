"""Persistent limits shared by integration options and admin actions."""

import asyncio

import voluptuous as vol
from homeassistant.helpers.storage import Store

from .retention import DEFAULT_COUNT, DEFAULT_DEVICE, DEFAULT_GLOBAL, MIB, Limits

GLOBAL = "global_limit_mib"
DEVICE = "device_limit_mib"
COUNT = "capture_limit"
KEY = "sigcap.capture_limits"
MAXIMUM = {GLOBAL: 1048576, DEVICE: 1048576, COUNT: 10000}


def positive_integer(maximum):
    def check(value):
        if (
            type(value) not in (int, float)
            or not 1 <= value <= maximum
            or int(value) != value
        ):
            raise vol.Invalid(f"Choose a whole number between 1 and {maximum}")
        return int(value)

    return check


_SAVED_LIMITS = vol.Schema(
    {
        vol.Optional(GLOBAL): positive_integer(MAXIMUM[GLOBAL]),
        vol.Optional("devices"): {
            str: {
                vol.Optional(DEVICE): positive_integer(MAXIMUM[DEVICE]),
                vol.Optional(COUNT): positive_integer(MAXIMUM[COUNT]),
            }
        },
    }
)


class Settings:
    """Global and per-MAC overrides survive entry reloads and HA restarts."""

    def __init__(self, hass):
        self.store = Store(hass, 1, KEY)
        self._lock = asyncio.Lock()
        self._data = {}

    async def load(self):
        self._data = _SAVED_LIMITS(await self.store.async_load() or {})

    def values(self, mac):
        return {
            GLOBAL: self._data.get(GLOBAL, DEFAULT_GLOBAL),
            DEVICE: DEFAULT_DEVICE,
            COUNT: DEFAULT_COUNT,
            **self._data.get("devices", {}).get(mac, {}),
        }

    def limits(self, mac):
        values = self.values(mac)
        return Limits(values[GLOBAL] * MIB, values[DEVICE] * MIB, values[COUNT])

    async def update(self, mac, changes):
        async with self._lock:
            values = self.values(mac)
            for field, value in changes.items():
                values[field] = positive_integer(MAXIMUM[field])(value)
            shared = values.pop(GLOBAL)
            data = {
                GLOBAL: shared,
                "devices": {**self._data.get("devices", {}), mac: values},
            }
            await self.store.async_save(data)
            self._data = data
