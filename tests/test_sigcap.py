import json
from ipaddress import ip_address
from unittest.mock import Mock, patch

import pytest
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.sigcap.listener import listener
from custom_components.sigcap.telemetry import Window, decode

MAC = "00112233ABCD"
SECOND = "00112233CDEF"


def packet(**kwargs):
    data = {
        "device": "SigCap",
        "id": MAC,
        "fw": "0.7.0",
        "seq": 42,
        "uptime": 65,
        "mode": "idle",
        "rate": 4000,
        "samples": 4000,
        "wh": 1200,
        "drops": 0,
        "skipped": 0,
        "rssi": -60,
        "calibrated": True,
        "valid": True,
        "vrms": 230,
        "irms": 2,
        "watts": 230,
        "hz": 50,
    }
    return json.dumps(data | kwargs).encode()


@pytest.mark.parametrize(
    "raw",
    [
        b"?",
        b"[]",
        b"{}",
        b"z" * 1600,
        packet(vrms=float("nan")),
        packet(watts=True),
        packet(seq=-1),
        packet(device="unknown"),
        packet(samples=0),
        packet(id="watts"),
        packet(wh=float("inf")),
    ],
)
def test_malformed(raw):
    assert decode(raw) is None


def test_partial_windows():
    w = Window()
    w.add(decode(packet(samples=1000, watts=-100, vrms=100, hz=0)))
    w.add(decode(packet(samples=3000, watts=200, vrms=200)))
    r = w.readings()
    assert r["power"] == 125
    assert r["voltage"] == pytest.approx(32500**0.5)
    assert r["frequency"] == 50
    assert r["power_factor"] == pytest.approx(125 / (2 * 32500**0.5) * 100)


@pytest.fixture
def network(hass, enable_custom_integrations):
    with patch.object(hass.loop, "create_datagram_endpoint") as bind:
        bind.transport = Mock()
        bind.return_value = (bind.transport, None)
        yield bind


async def setup(hass, mac=MAC, interval=1):
    entry = MockConfigEntry(
        domain="sigcap",
        unique_id=mac,
        title=f"SigCap {mac[-4:]}",
        options={"report_interval": interval},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_shared_socket(hass, network):
    a = await setup(hass)
    b = await setup(hass, SECOND)
    network.assert_called_once()
    state = hass.states.get

    def send(**kwargs):
        listener(hass).datagram_received(packet(**kwargs), None)

    power = "sensor.sigcap_abcd_active_power"
    energy = "sensor.sigcap_abcd_net_energy"
    assert state(power).state == "unavailable"
    send()
    assert float(state(power).state) == 230
    assert float(state(energy).state) == 1.2
    assert state(energy).attributes["state_class"] == "total"
    reset = state(energy).attributes["last_reset"]
    assert state("sensor.sigcap_cdef_active_power").state == "unavailable"
    send(id=SECOND, watts=-100)
    send(watts=10)
    send(seq=41, uptime=64, watts=10)
    assert float(state(power).state) == 230
    send(seq=45, uptime=68, wh=1100, watts=-50)
    assert float(state(energy).state) == 1.1
    assert state(energy).attributes["last_reset"] == reset
    assert state("sensor.sigcap_abcd_missed_packets").state == "2"
    send(seq=46, uptime=69, valid=False, drops=3, wh=1100)
    assert state(power).state == "unavailable"
    assert state("binary_sensor.sigcap_abcd_valid_measurements").state == "off"
    send(seq=1, uptime=2, wh=0.5)
    assert state(energy).attributes["last_reset"] != reset
    a.runtime_data.expire()
    assert state(power).state == "unavailable"
    assert float(state("sensor.sigcap_cdef_active_power").state) == -100
    send(seq=2, uptime=3)
    assert float(state(power).state) == 230
    await hass.config_entries.async_unload(a.entry_id)
    network.transport.close.assert_not_called()
    await hass.config_entries.async_unload(b.entry_id)
    network.transport.close.assert_called_once()


async def test_zeroconf(hass, network):
    ip = ip_address("192.0.2.4")
    info = ZeroconfServiceInfo(
        ip_address=ip,
        ip_addresses=[ip],
        port=80,
        hostname="sigcap-abcd.local.",
        type="_sigcap._tcp.local.",
        name="SigCap Device._sigcap._tcp.local.",
        properties={"mac": "00:11:22:33:ab:cd", "board": "SigCap", "fw": "0.7.0"},
    )
    flow = hass.config_entries.flow
    result = await flow.async_init(
        "sigcap", context={"source": config_entries.SOURCE_ZEROCONF}, data=info
    )
    assert result["step_id"] == "confirm"
    result = await flow.async_configure(result["flow_id"], {})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.unique_id == MAC
    await hass.async_block_till_done()
    again = await flow.async_init(
        "sigcap", context={"source": config_entries.SOURCE_ZEROCONF}, data=info
    )
    assert again["reason"] == "already_configured"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_manual(hass, network):
    flow = hass.config_entries.flow
    result = await flow.async_init("sigcap", context={"source": "user"})
    result = await flow.async_configure(result["flow_id"], {"mac": "oops"})
    assert result["errors"]["mac"] == "invalid_mac"
    result = await flow.async_configure(result["flow_id"], {"mac": MAC})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = result["result"]
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    await options.async_configure(form["flow_id"], {"report_interval": "10"})
    await hass.async_block_till_done()
    assert entry.runtime_data.interval == 10
    await hass.config_entries.async_unload(entry.entry_id)
