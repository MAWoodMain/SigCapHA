"""Decode SigCapFW 0.7 datagrams and aggregate sample windows."""

import json
import math
import re
from dataclasses import dataclass


def device_id(value: str) -> str:
    """Canonical MAC used by discovery, packets and the device registry."""
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:[0-9a-fA-F]{12}|(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2})", value
    ):
        raise ValueError("Invalid device ID")
    return value.replace(":", "").replace("-", "").upper()


@dataclass(frozen=True, slots=True)
class Packet:
    mac: str
    seq: int
    uptime: int
    firmware: str
    mode: str
    rate: int
    rssi: int
    drops: int
    skipped: int
    calibrated: bool
    valid: bool
    seconds: float
    wh: float
    voltage: float = 0
    current: float = 0
    power: float = 0
    frequency: float = 0


def decode(raw: bytes) -> Packet | None:
    """Ignore unrelated UDP traffic and malformed or non-finite readings."""
    if len(raw) > 1400:
        return None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("device") != "SigCap":
            return None

        def number(key: str, low: float, high: float, integer=False):
            value = data[key]
            if type(value) not in (int, float) or not low <= value <= high:
                raise ValueError(key)
            if integer and type(value) is not int:
                raise ValueError(key)
            return value

        def uint(key):
            return number(key, 0, 0xFFFFFFFF, True)

        valid = data["valid"]
        if type(valid) is not bool or type(data["calibrated"]) is not bool:
            return None
        if data["mode"] not in ("idle", "stream"):
            return None
        if not isinstance(data["fw"], str) or not re.fullmatch(
            r"[\w.+-]{1,40}", data["fw"]
        ):
            return None
        rate = number("rate", 1, 1000000, True)
        samples = number("samples", 1 if valid else 0, rate, True)
        skipped, drops = uint("skipped"), uint("drops")
        if valid and (skipped or drops):
            return None
        return Packet(
            mac=device_id(data["id"]),
            seq=uint("seq"),
            uptime=uint("uptime"),
            firmware=data["fw"],
            mode=data["mode"],
            rate=rate,
            rssi=number("rssi", -128, 0, True),
            drops=drops,
            skipped=skipped,
            calibrated=data["calibrated"],
            valid=valid,
            seconds=samples / rate,
            wh=number("wh", -1e15, 1e15),
            voltage=number("vrms", 0, 1e7) if valid else 0,
            current=number("irms", 0, 1e7) if valid else 0,
            power=number("watts", -1e14, 1e14) if valid else 0,
            frequency=number("hz", 0, rate) if valid else 0,
        )
    except KeyError, ValueError, TypeError, RecursionError:
        return None


@dataclass(slots=True)
class Window:
    """Weight short stream transitions by measured time, never packet count."""

    seconds: float = 0
    v2: float = 0
    i2: float = 0
    ws: float = 0
    cycles: float = 0
    hz_seconds: float = 0
    skipped: int = 0
    drops: int = 0

    def add(self, packet: Packet) -> None:
        self.drops += packet.drops
        self.skipped += packet.skipped
        if not packet.valid:
            return
        t = packet.seconds
        self.seconds += t
        self.v2 += t * packet.voltage**2
        self.i2 += t * packet.current**2
        self.ws += t * packet.power
        if packet.frequency:
            self.cycles += t * packet.frequency
            self.hz_seconds += t

    def readings(self) -> dict:
        if not self.seconds:
            return {}
        v = math.sqrt(self.v2 / self.seconds)
        i = math.sqrt(self.i2 / self.seconds)
        w = self.ws / self.seconds
        va = v * i
        return {
            "voltage": v,
            "current": i,
            "power": w,
            "apparent_power": va,
            "power_factor": max(-100, min(100, 100 * w / va)) if va else None,
            "frequency": self.cycles / self.hz_seconds if self.hz_seconds else None,
        }
