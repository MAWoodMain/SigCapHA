"""The private downloads API serves only an administrator's requested capture."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from homeassistant.components.http import KEY_HASS, KEY_HASS_USER
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers.http import KEY_AUTHENTICATED, request_handler_factory

from custom_components.sigcap.download import CaptureDownload, register_download

MAC = "00112233ABCD"
EVENT = "a" * 32


@pytest.fixture
def download(hass, tmp_path, monkeypatch):
    """Use a mock HTTP client and HA's actual authorization wrapper."""
    entry = SimpleNamespace(
        domain="sigcap", unique_id=MAC, state=ConfigEntryState.LOADED
    )
    monkeypatch.setattr(hass.config, "config_dir", str(tmp_path))
    monkeypatch.setattr(
        hass.config_entries, "async_get_entry", {"instrument": entry}.get
    )
    folder = tmp_path / "sigcap_captures" / MAC / EVENT
    folder.mkdir(parents=True)
    app = web.Application()
    app[KEY_HASS] = hass
    view = CaptureDownload()
    handler = request_handler_factory(hass, view, view.get)

    async def get(
        filename="event.json", event_id=EVENT, admin=True, entry_id="instrument"
    ):
        params = {"entry_id": entry_id, "event_id": event_id, "filename": filename}
        request = make_mocked_request("GET", "/", app=app, match_info=params)
        if admin is not None:
            request[KEY_AUTHENTICATED] = True
            request[KEY_HASS_USER] = SimpleNamespace(is_admin=admin)
        writer = request.writer
        response = await handler(request)
        return response, [call.args[0] for call in writer.write.call_args_list]

    return folder, entry, get


async def test_registration(hass, monkeypatch):
    monkeypatch.setattr(hass, "http", None)
    register_download(hass)
    monkeypatch.setattr(hass, "http", Mock())
    register_download(hass)
    hass.http.register_view.assert_called_once_with(CaptureDownload)


@pytest.mark.parametrize("admin", [None, False])
async def test_only_admins(download, admin):
    _, _, get = download
    with pytest.raises(web.HTTPUnauthorized):
        await get(admin=admin)


async def test_manifest_and_chunks(download):
    folder, _, get = download
    (folder / "event.json").write_bytes(b'{"result":"complete"}')
    response, chunks = await get()
    assert response.content_type == "application/json"
    assert "no-store" in response.headers["Cache-Control"]
    assert chunks == [b'{"result":"complete"}']
    raw = b"abcd" * 200000
    (folder / "part-00001.npz").write_bytes(raw)
    response, chunks = await get("part-00001.npz")
    assert response.content_type == "application/octet-stream"
    assert response.content_length == len(raw)
    assert len(chunks) > 1 and b"".join(chunks) == raw


async def test_narrow_route(download):
    folder, entry, get = download
    with pytest.raises(web.HTTPNotFound):
        await get()
    (folder / "event.json").write_bytes(b"{}")
    (folder / "other.json").write_bytes(b"{}")
    for filename in ("other.json", "../event.json", "part-0000.npz", "event.json.tmp"):
        with pytest.raises(web.HTTPNotFound):
            await get(filename)
    with pytest.raises(web.HTTPNotFound):
        await get(event_id=f"../{MAC}/{EVENT}")
    with pytest.raises(web.HTTPNotFound):
        await get(entry_id="unknown")
    entry.state = ConfigEntryState.NOT_LOADED
    with pytest.raises(web.HTTPNotFound):
        await get()
    entry.state = ConfigEntryState.LOADED
    entry.domain = "other"
    with pytest.raises(web.HTTPNotFound):
        await get()
    entry.domain = "sigcap"
    entry.unique_id = f"../sigcap_captures/{MAC}"
    with pytest.raises(web.HTTPNotFound):
        await get()


@pytest.mark.parametrize("level", [0, 1, 2, 3])
async def test_symlinks_rejected(download, level):
    folder, _, get = download
    file = folder / "event.json"
    file.write_bytes(b"{}")
    original = [file, folder, folder.parent, folder.parent.parent][level]
    moved = original.rename(original.with_name("moved"))
    original.symlink_to(moved)
    with pytest.raises(web.HTTPNotFound):
        await get()
