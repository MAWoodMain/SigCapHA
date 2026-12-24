"""Continuous SigCapFW streams. See ads8681w_proto.h and handle_stream_continuous."""

import asyncio
import json
import math
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from struct import Struct
from zlib import crc32

import numpy as np
from aiohttp import ClientResponse, ClientSession, ClientTimeout

from .telemetry import device_id

_PROLOGUE = Struct("<4sHHIIIIiHHBBHffffffII")
_CHUNK = Struct("<4sIHHI")
# ADS8681W RANGE_SEL low nibble, full span in volts with a 4.096 V reference.
_RANGES = {
    0: (24.576, "+/-12.288V (3*VREF)"),
    1: (20.480, "+/-10.240V (2.5*VREF)"),
    2: (12.288, "+/-6.144V (1.5*VREF)"),
    3: (10.240, "+/-5.120V (1.25*VREF)"),
    4: (5.120, "+/-2.560V (0.625*VREF)"),
    8: (12.288, "0..12.288V (3*VREF)"),
    9: (10.240, "0..10.240V (2.5*VREF)"),
    10: (6.144, "0..6.144V (1.5*VREF)"),
    11: (5.120, "0..5.120V (1.25*VREF)"),
}


@dataclass(frozen=True, slots=True)
class Frame:
    """One contiguous 40 ms frame with receipt clocks and interleaved LE I,V codes."""

    seq: int
    raw: bytes
    wall: float
    mono: float
    metrics: dict[str, float]
    header: dict
    osr: int


def _channel(reg: int, zero: float, gain: float, polarity: float) -> tuple[str, float]:
    adc_range = _RANGES.get(reg & 0x0F)
    if (
        adc_range is None
        or not 0 <= zero <= 65535
        or not math.isfinite(gain)
        or gain <= 0
        or polarity not in (-1, 1)
    ):
        raise ValueError("Invalid SigCap ADC range or calibration")
    span, name = adc_range
    return name, polarity * span / (65536 * gain)


def _decode_header(raw: bytes, rate: int) -> tuple[dict, float, float]:
    """Validate the stream and retain the metadata used by SigCapCLI NPZ files."""
    (
        magic,
        size,
        version,
        count,
        requested,
        achieved,
        dropped,
        skew,
        i_range,
        v_range,
        mode,
        flags,
        cal_version,
        i_zero,
        i_gain,
        i_sign,
        v_zero,
        v_gain,
        v_sign,
        _,
        checksum,
    ) = _PROLOGUE.unpack(raw)
    if crc32(raw[:-4]) != checksum:
        raise ValueError("SigCap header CRC mismatch")
    if (
        magic != b"SGCP"
        or size != len(raw)
        or version not in (2, 3)
        or count
        or dropped
    ):
        raise ValueError("Invalid SigCap continuous stream header")
    if requested != rate or achieved != rate:
        raise ValueError(f"Unexpected SigCap sample rate {requested}/{achieved} Hz")
    i_name, i_scale = _channel(i_range, i_zero, i_gain, i_sign)
    v_name, v_scale = _channel(v_range, v_zero, v_gain, v_sign)
    header = {
        "format_version": version,
        "sample_count": count,
        "requested_rate_hz": requested,
        "achieved_rate_hz": achieved,
        "dropped_samples": dropped,
        "iv_skew_ns": skew,
        "i_range_reg": i_range,
        "i_range_name": i_name,
        "v_range_reg": v_range,
        "v_range_name": v_name,
        "capture_mode": mode,
        # Uncalibrated boards still send nominal scaling constants.
        "cal_valid": bool(flags & 1),
        "cal_version": cal_version,
        "i_zero_code": i_zero,
        "i_v_per_a": i_gain,
        "i_polarity": i_sign,
        "v_zero_code": v_zero,
        "v_v_per_v": v_gain,
        "v_polarity": v_sign,
    }
    return header, i_scale, v_scale


async def _bounded_body(response: ClientResponse, limit: int) -> bytes:
    """Read a small, finite status or error response without trusting its length."""
    try:
        await response.content.readexactly(limit + 1)
    except asyncio.IncompleteReadError as err:
        return err.partial
    raise ValueError(f"Oversized SigCap HTTP {response.status} response")


async def _check_status(response: ClientResponse) -> None:
    if response.status != 200:
        body = await _bounded_body(response, 1024)
        # Only report known device errors. Never echo an arbitrary response body.
        reason = ""
        if b"ESP_ERR_NO_MEM" in body or b'"oom"' in body:
            reason = " ESP_ERR_NO_MEM"
        elif b"ESP_ERR_TIMEOUT" in body:
            reason = " ESP_ERR_TIMEOUT"
        elif response.status == 409:
            reason = " ADC busy"
        raise ValueError(f"SigCap HTTP {response.status}{reason}")


async def frames(
    session: ClientSession, host: str, mac: str, rate: int
) -> AsyncIterator[Frame]:
    """Verify identity before acquiring the ADC. Stop on any loss of continuity."""
    if rate not in (20000, 40000, 80000):
        raise ValueError("Unsupported SigCap sample rate")
    url = f"http://{host}/api"
    async with session.get(
        f"{url}/status",
        timeout=ClientTimeout(total=10),
        allow_redirects=False,
        auto_decompress=False,
    ) as response:
        await _check_status(response)
        status = json.loads(await _bounded_body(response, 16384))
        if (
            not isinstance(status, dict)
            or status.get("board") != "SigCap"
            or device_id(status.get("mac")) != mac
        ):
            raise ValueError("SigCap device identity mismatch")

    chunk = rate // 25
    async with session.get(
        f"{url}/stream/continuous",
        params={"rate_hz": rate, "chunk": chunk, "osr": 0, "gap_format": 3},
        timeout=ClientTimeout(total=None, connect=10, sock_read=10),
        allow_redirects=False,
        auto_decompress=False,
    ) as response:
        await _check_status(response)
        osr = int(response.headers.get("X-SigCap-OSR", "1"))
        if not 1 <= osr <= 64:
            raise ValueError("Invalid SigCap oversampling factor")
        read = response.content.readexactly
        try:
            header, i_scale, v_scale = _decode_header(await read(_PROLOGUE.size), rate)
            expected = 1
            while True:
                magic, seq, count, lost, last = _CHUNK.unpack(await read(_CHUNK.size))
                # In v2 the final field estimates drain throughput, not sample
                # rate. In v3 it is the full loss count preceding the payload.
                dropped = last if header["format_version"] == 3 else lost
                if (
                    magic != b"SCHK"
                    or seq != expected
                    or lost
                    or dropped
                    or count != chunk
                ):
                    raise ValueError(
                        f"SigCap discontinuity seq={seq} expected={expected} "
                        f"pairs={count} drops={max(lost, dropped)}"
                    )
                raw = await read(chunk * 4)
                wall, mono = time.time(), time.monotonic()
                codes = np.frombuffer(raw, dtype="<u2")
                amps = (codes[0::2] - header["i_zero_code"]) * i_scale
                volts = (codes[1::2] - header["v_zero_code"]) * v_scale
                metrics = {
                    "power": float(np.mean(amps * volts)),
                    "current": math.sqrt(np.mean(amps * amps)),
                    "voltage": math.sqrt(np.mean(volts * volts)),
                }
                yield Frame(seq, raw, wall, mono, metrics, header, osr)
                expected = (seq + 1) & 0xFFFFFFFF
        except asyncio.IncompleteReadError as err:
            raise ValueError("SigCap stream ended unexpectedly") from err
