"""Admin-only access to private waveform archives."""

import os
import re
import stat
from contextlib import ExitStack
from typing import BinaryIO

from aiohttp import web
from homeassistant.components.http import KEY_HASS, HomeAssistantView, require_admin
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN


@callback
def register_download(hass: HomeAssistant) -> None:
    """Leave telemetry and recording available on installations without HTTP."""
    if hass.http is not None:
        hass.http.register_view(CaptureDownload)


def _open_capture(
    root: str, mac: str, event_id: str, filename: str
) -> tuple[BinaryIO, int]:
    """Pin each directory and the file so a later rename cannot redirect a read."""
    with ExitStack() as stack:
        parent = None
        for name in (root, mac, event_id):
            parent = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
            )
            stack.callback(os.close, parent)
        fd = os.open(
            filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
        )
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise FileNotFoundError
            return os.fdopen(fd, "rb"), info.st_size
        except BaseException:
            os.close(fd)
            raise


class CaptureDownload(HomeAssistantView):
    """Stream one immutable part or a snapshot of the event manifest."""

    url = "/api/sigcap/captures/{entry_id}/{event_id}/{filename}"
    name = "api:sigcap:captures"

    @require_admin
    async def get(
        self, request: web.Request, entry_id: str, event_id: str, filename: str
    ) -> web.StreamResponse:
        """Download an archive file for a loaded SigCap instrument."""
        hass = request.app[KEY_HASS]
        entry = hass.config_entries.async_get_entry(entry_id)
        if (
            entry is None
            or entry.domain != DOMAIN
            or entry.state is not ConfigEntryState.LOADED
            or not re.fullmatch(r"[0-9A-F]{12}", entry.unique_id or "")
            or not re.fullmatch(r"[0-9a-f]{32}", event_id)
            or not re.fullmatch(r"event\.json|part-[0-9]{5}\.npz", filename)
        ):
            raise web.HTTPNotFound
        try:
            stream, size = await hass.async_add_executor_job(
                _open_capture,
                hass.config.path("sigcap_captures"),
                entry.unique_id,
                event_id,
                filename,
            )
        except OSError:
            raise web.HTTPNotFound from None

        try:
            response = web.StreamResponse(
                headers={
                    "Cache-Control": "private, no-store",
                    "X-Content-Type-Options": "nosniff",
                    "Content-Disposition": f'attachment; filename="{filename}"',
                }
            )
            response.content_type = (
                "application/json"
                if filename == "event.json"
                else "application/octet-stream"
            )
            response.content_length = size
            await response.prepare(request)
            while chunk := await hass.async_add_executor_job(stream.read, 256 * 1024):
                await response.write(chunk)
            await response.write_eof()
            return response
        finally:
            await hass.async_add_executor_job(stream.close)
