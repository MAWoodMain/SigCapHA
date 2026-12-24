"""Native firmware control, device validation and update interlocks."""

import hashlib
import json
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.sigcap import firmware as fw
from custom_components.sigcap.rules import HOST

MAC = "00112233ABCD"
KEY = "ab" * 32
IP = "10.1.2.3"
OPTIONS = {"report_interval": "5", HOST: IP}
BASE = {"slot": "ota_0", "pending": False, "version": "0.8.1"}
TRIAL = {"slot": "ota_1", "pending": True, "image": "23" * 32, "version": "0.10.0"}


def image():
    blob = bytearray(512)
    blob[0] = 0xE9
    blob[12] = 9
    blob[32:36] = bytes.fromhex("3254cdab")
    blob[48:54] = b"0.10.0"
    blob[80:86] = b"sigcap"
    blob[176:208] = bytes.fromhex(TRIAL["image"])
    return bytes(blob)


def metadata(blob):
    return {
        "tag_name": "v0.10.0",
        "draft": False,
        "prerelease": False,
        "body": "New firmware",
        "assets": [
            {
                "name": "sigcap.bin",
                "size": len(blob),
                "digest": "sha256:" + hashlib.sha256(blob).hexdigest(),
            }
        ],
    }


BLOB = image()
RELEASE = fw.Release.parse(metadata(BLOB))


@pytest.mark.parametrize("bad", ["1", "v1.2.3", "1.02.0", "1.0.0-beta", "99999999.0.0"])
def test_versions(bad):
    with pytest.raises(fw.UpdateError):
        fw.version_tuple(bad)


@pytest.mark.parametrize("offset", [0, 12, 32, 48, 80])
def test_wrong_application(offset):
    bad = bytearray(BLOB)
    bad[offset] ^= 1
    with pytest.raises(fw.UpdateError, match="SHA-256"):
        RELEASE.verify(bad)
    with pytest.raises(fw.UpdateError, match="Wrong application"):
        fw.Release.parse(metadata(bad)).verify(bad)


def test_assets():
    for change in (
        {"prerelease": True},
        {"draft": True},
        {"assets": []},
        {"assets": metadata(BLOB)["assets"] * 2},
    ):
        with pytest.raises(fw.UpdateError):
            fw.Release.parse(metadata(BLOB) | change)
    for change in ({"size": fw.MAX_IMAGE + 1}, {"digest": None}):
        data = metadata(BLOB)
        data["assets"][0].update(change)
        with pytest.raises(fw.UpdateError):
            fw.Release.parse(data)


async def test_status_proof():
    session = Mock()
    board = fw.Instrument(session, IP, MAC, KEY)
    response = AsyncMock(status=200, headers={})
    session.get.return_value = response
    response.__aenter__.return_value = response
    with (
        patch.object(fw, "bounded", new_callable=AsyncMock) as body,
        patch.object(fw.secrets, "token_hex", return_value="00" * 16),
    ):
        body.return_value = json.dumps(
            TRIAL | {"mac": MAC.lower(), "challenge": "ff" * 16}
        ).encode()
        with pytest.raises(fw.UpdateError, match="authentication"):
            await board.status()
        response.headers["X-SigCap-Proof"] = board.sign(
            b"status:" + b"00" * 16 + b":" + body.return_value
        )
        assert (await board.status())["slot"] == "ota_1"
        board.mac = "ffff11223344"
        with pytest.raises(fw.UpdateError, match="identity"):
            await board.status()


async def test_ambiguous_disconnect_never_retries_upload():
    board = fw.Instrument(None, IP, MAC, KEY)
    board.status = AsyncMock(
        side_effect=[BASE, BASE, TRIAL, TRIAL | {"pending": False}]
    )
    board.send = AsyncMock(side_effect=[aiohttp.ClientConnectionError(), None])
    progress = []
    with patch.object(fw.asyncio, "sleep", new_callable=AsyncMock):
        assert await board.install(RELEASE, BLOB, progress.append) == "0.10.0"
    assert board.send.await_count == 2
    assert board.send.await_args_list[0].args[1] == BLOB
    board.send.assert_awaited_with(TRIAL)
    assert progress == [80, 95, 100]


async def test_never_confirm_unexpected_image():
    board = fw.Instrument(None, IP, MAC, KEY)
    board.send = AsyncMock()
    for status in [TRIAL, BASE | {"version": "0.10.0"}, BASE | {"version": "1.0.0"}]:
        board.status = AsyncMock(return_value=status)
        with pytest.raises(fw.UpdateError, match="Trial pending"):
            await board.install(RELEASE, BLOB, Mock())
    board.send.assert_not_awaited()
    board.status = AsyncMock(side_effect=[BASE, TRIAL | {"image": "44" * 32}])
    with (
        patch.object(fw.asyncio, "sleep", new_callable=AsyncMock),
        pytest.raises(fw.UpdateError, match="Withholding"),
    ):
        await board.install(RELEASE, BLOB, Mock())
    board.send.assert_awaited_once()


async def options(hass, entry, **extra):
    flow = hass.config_entries.options
    form = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(form["flow_id"], OPTIONS | extra)
    await hass.async_block_till_done()
    return result


@pytest.fixture
async def device(hass, enable_custom_integrations):
    async def source(session, url, limit):
        if url == fw.LATEST:
            return json.dumps(metadata(BLOB)).encode()
        assert url.endswith("/v0.10.0/sigcap.bin")
        return BLOB

    with (
        patch.object(
            hass.loop, "create_datagram_endpoint", return_value=(Mock(), None)
        ),
        patch.object(fw, "github", side_effect=source) as github,
        patch.object(fw.Instrument, "status", return_value=BASE) as status,
    ):
        entry = MockConfigEntry(
            domain="sigcap", title="SigCap ABCD", unique_id=MAC, options={HOST: IP}
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert not hass.states.async_all("update")
        github.assert_not_awaited()
        status.assert_not_awaited()
        assert (await options(hass, entry, ota_key=KEY))["type"] == "create_entry"
        assert KEY not in str(entry.options)
        assert (await fw.credentials(hass, entry.entry_id).async_load())["key"] == KEY
        (state,) = hass.states.async_all("update")
        assert state.state == "on"
        assert state.attributes["device_class"] == "firmware"
        assert state.attributes["latest_version"] == "0.10.0"
        assert state.attributes["installed_version"] == "0.8.1"
        assert state.attributes["release_url"] == RELEASE.url
        yield entry, state.entity_id
        await hass.config_entries.async_unload(entry.entry_id)


async def test_pair_forget(hass, device):
    entry, eid = device
    assert (await options(hass, entry, ota_forget=True))["type"] == "create_entry"
    assert not entry.options.get(fw.PAIRED)
    assert await fw.credentials(hass, entry.entry_id).async_load() is None
    assert not hass.states.get(eid) or hass.states.get(eid).state == "unavailable"


async def test_native_install(hass, device):
    entry, eid = device
    recorder = entry.runtime_data.recorder

    async def install(release, blob, progress):
        assert recorder.updating and release == RELEASE and blob == BLOB
        progress(45)
        assert hass.states.get(eid).attributes["update_percentage"] == 45
        with pytest.raises(ServiceValidationError, match="installation"):
            recorder.arm({})
        fw.Instrument.status.return_value = TRIAL | {"pending": False}
        return release.version

    async def run():
        await hass.services.async_call(
            "update", "install", {"entity_id": eid}, blocking=True
        )

    with patch.object(fw.Instrument, "install", side_effect=install) as transfer:
        recorder.phase = "armed"
        with pytest.raises(HomeAssistantError, match="disarm"):
            await run()
        transfer.assert_not_awaited()
        recorder.phase = "disarmed"
        await run()
        transfer.assert_awaited_once()
        assert not recorder.updating
        state = hass.states.get(eid)
        assert state.state == "off"
        assert not state.attributes["in_progress"]
        assert state.attributes["installed_version"] == RELEASE.version


async def test_failed_install_releases_recorder(hass, device):
    entry, eid = device
    with (
        patch.object(
            fw.Instrument, "install", side_effect=fw.UpdateError("Bad release")
        ),
        pytest.raises(HomeAssistantError, match="Bad release"),
    ):
        await hass.services.async_call(
            "update", "install", {"entity_id": eid}, blocking=True
        )
    assert not entry.runtime_data.recorder.updating
    assert not hass.states.get(eid).attributes["in_progress"]
