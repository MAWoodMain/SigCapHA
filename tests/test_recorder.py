"""Exercise the public action API with a deterministic waveform and real NPZ storage."""

import asyncio
import json
import struct
from unittest.mock import Mock, patch

import numpy as np
import pytest
import voluptuous as vol
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers.service import async_get_all_descriptions
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.sigcap.recorder import EVENT
from custom_components.sigcap.retention import Limits
from custom_components.sigcap.rules import ARM, HOST
from custom_components.sigcap.waveform import Frame

MAC = "00112233ABCD"
ID = "config_entry_id"
MANUAL = {"start_source": "manual", "end_source": "manual"}
POWER = {
    "start_source": "power",
    "start_operator": "above",
    "start_value": "11.4",
    "start_hold": 0.4,
    "end_source": "power",
    "end_operator": "below",
    "end_value": 9.4,
    "end_hold": 0.08,
}


async def call(hass, name, **data):
    return await hass.services.async_call(
        "sigcap", name, data, blocking=True, return_response=True
    )


async def until(check):
    async with asyncio.timeout(4):
        while not check():
            await asyncio.sleep(0.001)


@pytest.fixture
async def bench(hass, enable_custom_integrations, tmp_path):
    q = asyncio.Queue()

    async def stream(session, host, mac, rate):
        assert mac == MAC and host == "10.1.2.3" and rate == 20000
        while True:
            item = await q.get()
            if isinstance(item, Exception):
                raise item
            yield item

    with (
        patch.object(
            hass.loop, "create_datagram_endpoint", return_value=(Mock(), None)
        ),
        patch("custom_components.sigcap.recorder.frames", stream),
    ):
        entry = MockConfigEntry(
            domain="sigcap",
            title="SigCap ABCD",
            unique_id=MAC,
            options={HOST: "10.1.2.3"},
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        rec = entry.runtime_data.recorder
        rec.root = tmp_path / MAC
        seq = 0

        def emit(power=7.4, n=1, lag=0, shift=0):
            nonlocal seq
            for _ in range(n):
                seq += 1
                t = seq / 25 + lag
                raw = struct.pack("<HH", seq, 65535 - seq) * 800
                q.put_nowait(
                    Frame(
                        seq,
                        raw,
                        1700000000 + t + shift,
                        t,
                        {"power": power},
                        {"cal_valid": True},
                        18,
                    )
                )
            return seq

        yield rec, {ID: entry.entry_id}, emit, q
        if entry.state.value == "loaded":
            await hass.config_entries.async_unload(entry.entry_id)


async def test_actions_and_discovery(hass, bench, hass_read_only_user):
    rec, target, emit, _q = bench
    descriptions = (await async_get_all_descriptions(hass))["sigcap"]
    assert "entity" in descriptions["arm_capture"]["fields"]["start_entity"]["selector"]
    assert set(descriptions) == {
        "capture_status",
        "storage_status",
        "set_storage_limits",
        "arm_capture",
        "start_capture",
        "stop_capture",
        "disarm_capture",
        "list_captures",
    }
    status = await call(hass, "capture_status")
    assert status["devices"][0]["mac"] == MAC
    assert status["devices"][0]["state"] == "disarmed"
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            "sigcap",
            "arm_capture",
            target | MANUAL,
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    with pytest.raises(ServiceValidationError):
        await call(hass, "arm_capture", **{ID: "bad"}, **MANUAL)
    with pytest.raises(ServiceValidationError):
        await call(hass, "start_capture", **target)
    args = target | MANUAL | {"rate": "20000", "pre_seconds": 1}
    assert (await call(hass, "arm_capture", **args))["state"] == "connecting"
    task = rec.task
    await call(hass, "arm_capture", **args)
    assert rec.task is task
    with pytest.raises(ServiceValidationError):
        await call(hass, "arm_capture", **target, **POWER)
    emit(n=25)
    await until(lambda: rec.phase == "armed")
    assert hass.states.get("sensor.sigcap_abcd_capture_state").state == "armed"
    await call(hass, "start_capture", **target)
    emit()
    await until(lambda: rec.phase == "recording")
    await call(hass, "stop_capture", **target)
    emit()
    await until(lambda: rec.phase == "armed")
    summary = (await call(hass, "list_captures", **target))["captures"][0]
    assert summary["result"] == "complete" and summary["reason"] == "manual"
    assert summary["manifest_url"] == rec.last["manifest_url"]
    assert summary["part_count"] == 2 and summary["pairs"] == 27 * 800
    await call(hass, "disarm_capture", **target)
    assert rec.phase == "disarmed" and task.done()


async def test_preserve_full_hardware_lead(hass, bench):
    rec, target, emit, _q = bench
    events = []
    hass.bus.async_listen(EVENT, lambda e: events.append(e.data))
    await call(hass, "arm_capture", **target, **POWER, post_seconds=0.08)
    emit(n=1510)
    emit(12, 9)
    emit(7)
    emit(12, 10, lag=3, shift=4)
    await until(lambda: rec.phase == "recording")
    emit(8, 2)
    await until(lambda: rec.phase == "post_trigger")
    emit(8, 2)
    await until(lambda: rec.last is not None)
    await hass.async_block_till_done()
    folder = rec.root / rec.last["event_id"]
    data = json.loads((folder / "event.json").read_text())
    assert (
        data["full_lead"]
        and data["lead_seconds"] == 60
        and data["result"] == "complete"
    )
    assert data["onset"] == pytest.approx(1700000000 + 1520 / 25, abs=0.001, rel=0)
    assert data["utc_uncertain"] and data["peak_delivery_lag_s"] == pytest.approx(3)
    assert data["peak_clock_shift_s"] == pytest.approx(4)
    assert data["pairs"] == 1514 * 800
    with np.load(folder / "part-00000.npz") as z:
        np.testing.assert_array_equal(z["i_codes"][::800], np.arange(21, 1531))
        np.testing.assert_array_equal(z["v_codes"], 65535 - z["i_codes"])
    done = next(e for e in events if e["state"] == "finished")
    assert done["event_id"] == data["event_id"] and done["result"] == "complete"


async def test_independent_entities_holds_and_rearm(hass, bench):
    rec, target, emit, _q = bench
    await call(
        hass,
        "arm_capture",
        **target,
        start_source="entity",
        start_entity="climate.office",
        start_attribute="hvac_action",
        start_operator="equals",
        start_value="heating",
        end_source="entity",
        end_entity="sensor.pipe",
        end_operator="above",
        end_value="50",
        end_hold=0.08,
    )
    hass.states.async_set("climate.office", "heat", {"hvac_action": "heating"})
    hass.states.async_set("sensor.pipe", "unavailable")
    emit(n=3)
    await until(lambda: rec.phase == "recording" and rec.count == 3)
    for value in ("51", "unknown", "54", "bad", "55"):
        hass.states.async_set("sensor.pipe", value)
        n = emit()
        await until(lambda n=n: rec.count == n)
        assert rec.phase == "recording"
    emit(n=4)
    await until(lambda: rec.phase == "waiting_clear")
    assert not rec.last["full_lead"]
    hass.states.async_set("climate.office", "heat", {"hvac_action": "idle"})
    emit()
    await until(lambda: rec.phase == "priming")


async def test_gap_and_partial_capture(hass, bench):
    rec, target, emit, q = bench
    await call(hass, "arm_capture", **target, **POWER)
    emit(14, n=12)
    q.put_nowait(ValueError("SigCap discontinuity"))
    await until(lambda: rec.phase == "retrying")
    assert rec.interruptions == 1 and not rec.history
    assert rec.last["pairs"] == 12 * 800 and rec.last["result"] == "interrupted"
    assert not rec.last["full_lead"]
    await call(hass, "disarm_capture", **target)
    assert rec.task.done()


async def test_max_duration_and_unload(hass, bench):
    rec, target, emit, _q = bench
    await call(hass, "arm_capture", **target, **POWER, max_seconds=1)
    emit(14, n=30)
    await until(lambda: rec.phase == "waiting_clear")
    assert rec.last["pairs"] == 25 * 800 and rec.last["result"] == "limited"
    emit()
    emit(14, 12)
    await until(lambda: rec.phase == "recording")
    assert await hass.config_entries.async_unload(rec.entry.entry_id)
    assert rec.task.done() and rec.last["result"] == "interrupted"


async def test_disk_full_preserves_completed_parts(hass, bench):
    rec, target, emit, _q = bench
    await call(hass, "arm_capture", **target, **POWER)
    emit(14, 10)
    await until(lambda: rec.phase == "recording")
    with patch.object(rec.settings, "limits", return_value=Limits(device_bytes=37000)):
        emit(7, 2)
        await until(lambda: rec.phase == "error")
    assert "quota" in rec.error
    saved = (await rec.captures(1))[0]
    assert saved["result"] == "interrupted" and saved["pairs"] == 8000


async def test_options(hass, bench):
    rec, target, _emit, _q = bench
    opts = hass.config_entries.options
    form = await opts.async_init(rec.entry.entry_id)
    for invalid in ("http://10.1.1.1", "8.8.8.8", "127.0.0.1", "169.254.169.254"):
        form = await opts.async_configure(
            form["flow_id"], {HOST: invalid, "report_interval": "5"}
        )
        assert form["errors"][HOST] == "invalid_host"
    await opts.async_configure(form["flow_id"], {"report_interval": "5"})
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError):
        await call(hass, "arm_capture", **target, **POWER)


@pytest.mark.parametrize(
    "extra",
    [
        {"start_source": "entity"},
        {"start_operator": "equals"},
        {"end_value": "nan"},
        {"start_entity": "sensor.x"},
        {"end_hold": -1},
        {"rate": 1000000},
        {"max_seconds": 0},
        {"post_seconds": 601},
        {"pre_seconds": 121},
        {"start_source": "manual"},
    ],
)
def test_invalid_rules(extra):
    with pytest.raises(vol.Invalid):
        ARM({ID: "entry", **POWER, **extra})


async def test_repeated_oom_stops_and_rearm_is_clean(hass, bench):
    rec, target, emit, q = bench
    with patch.object(rec, "_wait_for_retry") as wait:
        await call(hass, "arm_capture", **target, **POWER)
        for _ in range(3):
            q.put_nowait(ValueError("SigCap HTTP 500 ESP_ERR_NO_MEM"))
        await until(lambda: rec.phase == "error")
        assert rec.interruptions == 3 and "ESP_ERR_NO_MEM" in rec.error
        assert [c.args[0] for c in wait.await_args_list] == [15, 30]
    await call(hass, "arm_capture", **target, **POWER)
    emit()
    await until(lambda: rec.phase == "priming")
    assert rec.interruptions == 0 and rec.error is None


async def test_reconnect_does_not_join_sessions(hass, bench):
    rec, target, emit, q = bench
    with patch.object(rec, "_wait_for_retry"):
        await call(hass, "arm_capture", **target, **POWER, pre_seconds=1)
        emit(n=30)
        emit(15, 10)
        q.put_nowait(TimeoutError())
        emit(14, 10)
        emit(8, 2)
        await until(lambda: rec.last and rec.last["result"] == "complete")
    saved = await rec.captures(2)
    assert len(saved) == 2 and rec.interruptions == 1
    partial = next(e for e in saved if e["result"] == "complete")
    interrupted = next(e for e in saved if e["result"] == "interrupted")
    assert partial["pairs"] == 12 * 800 and not partial["full_lead"]
    assert interrupted["full_lead"] and interrupted["pairs"] == 35 * 800


async def test_immediate_disarm(hass, bench):
    rec, target, _emit, _q = bench
    rec.arm(ARM(target | MANUAL))
    await rec.disarm()
    assert rec.phase == "disarmed" and rec.task.done()


async def test_mixed_conditions_and_missing_state(hass, bench):
    rec, target, emit, _q = bench
    await call(
        hass,
        "arm_capture",
        **target,
        start_source="entity",
        start_entity="binary_sensor.demand",
        start_operator="not_equals",
        start_value="off",
        end_source="power",
        end_operator="below",
        end_value=9.4,
    )
    emit(20, 3)
    await until(lambda: rec.count == 3)
    assert rec.phase == "priming"
    hass.states.async_set("binary_sensor.demand", "on")
    emit(20)
    emit(7)
    await until(lambda: rec.phase == "waiting_clear")
    assert rec.last["result"] == "complete"


async def test_storage_actions(hass, bench, hass_read_only_user):
    rec, target, emit, _q = bench
    usage = await call(hass, "storage_status", **target)
    assert usage["global_limit_bytes"] == 8 * 1024**3
    assert usage["device_captures"] == usage["device_used_bytes"] == 0
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            "sigcap",
            "set_storage_limits",
            target | {"capture_limit": 1},
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    with pytest.raises(ServiceValidationError):
        await call(hass, "set_storage_limits", **target)
    for bad in (0, -1, True, 1.5, 10001):
        with pytest.raises(vol.Invalid):
            await call(hass, "set_storage_limits", **target, capture_limit=bad)
    await call(hass, "arm_capture", **target, **POWER)
    emit(14, 10)
    emit(7, 2)
    await until(lambda: rec.last)
    first = rec.last["event_id"]
    assert (
        await call(
            hass,
            "set_storage_limits",
            **target,
            global_limit_mib=6,
            device_limit_mib=3,
            capture_limit=1,
        )
    )["capture_limit"] == 1
    assert (rec.root / first).exists()
    assert rec.settings.values("00112233CDEF") == {
        "global_limit_mib": 6,
        "device_limit_mib": 4096,
        "capture_limit": 100,
    }
    assert rec.phase == "priming"
    emit(14, 10)
    emit(7, 2)
    await until(lambda: rec.last["event_id"] != first)
    usage = await call(hass, "storage_status", **target)
    assert not (rec.root / first).exists()
    assert usage["device_captures"] == usage["capture_limit"] == 1
    assert usage["global_used_bytes"] == usage["device_used_bytes"] > 0
    assert usage["device_limit_bytes"] == 3 * 1024**2
    assert usage["global_limit_bytes"] == 6 * 1024**2
    restored = type(rec.settings)(hass)
    await restored.load()
    assert restored.limits(MAC) == rec.settings.limits(MAC)


async def test_options_keep_shared_limits(hass, bench):
    rec, target, emit, _q = bench
    await call(hass, "arm_capture", **target, **POWER)
    emit(14, 10)
    await until(lambda: rec.phase == "recording")
    opts = hass.config_entries.options
    form = await opts.async_init(rec.entry.entry_id)
    await call(hass, "set_storage_limits", **target, global_limit_mib=1000)
    await opts.async_configure(
        form["flow_id"],
        {
            "report_interval": "5",
            HOST: "10.1.2.3",
            "capture_limit": 8,
            "device_limit_mib": 512,
            "global_limit_mib": 8192,
        },
    )
    await hass.async_block_till_done()
    status = await call(hass, "capture_status", **target)
    assert status["state"] == "recording"
    assert status["storage_limits"] == {
        "global_limit_mib": 1000,
        "device_limit_mib": 512,
        "capture_limit": 8,
    }
