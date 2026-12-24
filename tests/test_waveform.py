"""Simulate SigCapFW replies without a network or instrument."""

import asyncio
import struct
from contextlib import aclosing
from unittest.mock import MagicMock
from zlib import crc32

import pytest

from custom_components.sigcap.waveform import frames

MAC = "00112233ABCD"
HOST = "192.0.2.1"
STATUS = b'{"ok":true,"mac":"00:11:22:33:ab:cd","board":"SigCap"}'


def prologue(version=3, rate=20000, reg=4, gain=0.04, polarity=-1):
    data = struct.pack(
        "<4sHHIIIIiHHBBHffffffI",
        b"SGCP",
        68,
        version,
        0,
        rate,
        rate,
        0,
        0,
        reg,
        8,
        3,
        2,
        1,
        32768,
        gain,
        polarity,
        32768,
        0.01,
        1,
        0,
    )
    return data + struct.pack("<I", crc32(data))


def chunk(seq=1, count=800, lost=0, last=0):
    return struct.pack("<4sIHHI", b"SCHK", seq, count, lost, last)


def response(raw, status=200):
    result = MagicMock(status=status, headers={"X-SigCap-OSR": "18"})
    result.__aenter__.return_value = result
    result.content = asyncio.StreamReader()
    result.content.feed_data(raw)
    result.content.feed_eof()
    return result


def session(*responses):
    client = MagicMock()
    client.get.side_effect = responses
    return client


@pytest.mark.parametrize(("version", "rate"), [(2, 20000), (3, 40000), (3, 80000)])
async def test_waveform(version, rate):
    count = rate // 25
    # Equal and opposite polarities of current cancel active power in the
    # second frame, even though RMS current and voltage are unchanged.
    pair = struct.pack("<HH", 33280, 33792)
    raw = pair * count
    alternating = (pair + struct.pack("<HH", 32256, 33792)) * (count // 2)
    last = 0 if version == 3 else 17250
    stream = response(
        prologue(version, rate)
        + chunk(1, count, last=last)
        + raw
        + chunk(2, count, last=last)
        + alternating
    )
    client = session(response(STATUS), stream)
    async with aclosing(frames(client, HOST, MAC, rate)) as source:
        first, second = await anext(source), await anext(source)
        assert first.metrics == pytest.approx(
            {"power": -19.2, "current": 1, "voltage": 19.2}
        )
        assert second.metrics == pytest.approx(
            {"power": 0, "current": 1, "voltage": 19.2}
        )
        assert first.raw == raw
        assert first.seq == 1 and second.seq == 2
        assert first.osr == 18
        assert first.header["format_version"] == version
        assert first.header["cal_valid"] is False
        assert first.header["i_range_name"] == "+/-2.560V (0.625*VREF)"
        assert first.header["v_range_reg"] == 8
        assert first.wall > 0 and second.mono >= first.mono
    status_call, stream_call = client.get.call_args_list
    assert status_call.args == (f"http://{HOST}/api/status",)
    assert stream_call.args == (f"http://{HOST}/api/stream/continuous",)
    assert stream_call.kwargs["params"] == {
        "rate_hz": rate,
        "chunk": count,
        "osr": 0,
        "gap_format": 3,
    }
    assert not status_call.kwargs["allow_redirects"]
    assert not stream_call.kwargs["allow_redirects"]
    assert stream_call.kwargs["timeout"].total is None
    assert stream_call.kwargs["timeout"].sock_read > 0
    stream.__aexit__.assert_awaited_once()


@pytest.mark.parametrize(
    "status",
    [
        STATUS.replace(b"SigCap", b"Other"),
        STATUS.replace(b"ab:cd", b"ab:cf"),
        b"[]",
        b"?" * 16385,
    ],
)
async def test_check_identity_before_acquiring_adc(status):
    client = session(response(status))
    with pytest.raises(ValueError):
        await anext(frames(client, HOST, MAC, 20000))
    client.get.assert_called_once()


@pytest.mark.parametrize(
    ("status", "data", "error"),
    [
        (500, b'{"message":"ESP_ERR_NO_MEM"}', "ESP_ERR_NO_MEM"),
        (500, b'{"error":"oom"}', "ESP_ERR_NO_MEM"),
        (500, b'{"message":"ESP_ERR_TIMEOUT"}', "ESP_ERR_TIMEOUT"),
        (409, b"{}", "busy"),
        (302, b"", "HTTP 302"),
        (500, b"?" * 1025, "Oversized"),
    ],
)
async def test_http_errors(status, data, error):
    client = session(response(STATUS), response(data, status))
    with pytest.raises(ValueError, match=error):
        await anext(frames(client, HOST, MAC, 20000))


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"!" + prologue()[1:], "CRC"),
        (prologue(version=1), "header"),
        (prologue(rate=80000), "sample rate"),
        (prologue(reg=7), "calibration"),
        (prologue(gain=float("nan")), "calibration"),
        (prologue(gain=0), "calibration"),
        (prologue(polarity=0), "calibration"),
        (prologue() + chunk(seq=2), "discontinuity"),
        (prologue() + chunk(count=799), "discontinuity"),
        (prologue() + chunk(count=65535), "discontinuity"),
        (prologue() + chunk(last=100000), "drops=100000"),
        (prologue(version=2) + chunk(lost=4, last=20000), "drops=4"),
        (prologue() + chunk() + bytes(3199), "ended"),
    ],
)
async def test_reject_invalid_stream(data, message):
    stream = response(data)
    client = session(response(STATUS), stream)
    with pytest.raises(ValueError, match=message):
        await anext(frames(client, HOST, MAC, 20000))
    stream.__aexit__.assert_awaited_once()
