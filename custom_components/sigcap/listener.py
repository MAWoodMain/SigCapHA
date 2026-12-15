"""One IPv4 socket shared by all config entries and temporary discovery scans."""

import asyncio
import socket
from collections.abc import Callable

from homeassistant.core import HomeAssistant

from .const import DOMAIN, PORT
from .telemetry import Packet, decode


class Listener(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._transport = None
        self._callbacks: set[Callable[[Packet], None]] = set()

    async def subscribe(self, callback: Callable[[Packet], None]) -> Callable[[], None]:
        async with self._lock:
            if self._transport is None:
                (
                    self._transport,
                    _,
                ) = await asyncio.get_running_loop().create_datagram_endpoint(
                    lambda: self, local_addr=("0.0.0.0", PORT), family=socket.AF_INET
                )
            self._callbacks.add(callback)

        def unsubscribe() -> None:
            self._callbacks.discard(callback)
            if not self._callbacks and self._transport is not None:
                self._transport.close()
                self._transport = None

        return unsubscribe

    def datagram_received(self, data, addr) -> None:
        if packet := decode(data):
            for callback in tuple(self._callbacks):
                callback(packet)


def listener(hass: HomeAssistant) -> Listener:
    if DOMAIN not in hass.data:
        hass.data[DOMAIN] = Listener()
    return hass.data[DOMAIN]
