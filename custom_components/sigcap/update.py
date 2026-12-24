"""Native Home Assistant firmware update entity for USB-paired instruments."""

import logging
from datetime import timedelta

from aiohttp import ClientError
from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN
from .firmware import (
    PAIRED,
    Instrument,
    UpdateError,
    application,
    credentials,
    latest_release,
    version_tuple,
)
from .rules import HOST

SCAN_INTERVAL = timedelta(hours=4)
_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add_entities):
    if entry.options.get(PAIRED) and entry.options.get(HOST):
        async_add_entities([FirmwareUpdate(entry)], update_before_add=True)


class FirmwareUpdate(UpdateEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "firmware"
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_title = "SigCap firmware"
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.PROGRESS
        | UpdateEntityFeature.RELEASE_NOTES
    )

    def __init__(self, entry):
        self.entry = entry
        self.recorder = entry.runtime_data.recorder
        self._attr_unique_id = f"{entry.unique_id}_firmware"
        self._attr_device_info = dr.DeviceInfo(identifiers={(DOMAIN, entry.unique_id)})
        self.release = None
        self._attr_available = False

    async def _instrument(self):
        data = await credentials(self.hass, self.entry.entry_id).async_load()
        return Instrument(
            async_get_clientsession(self.hass),
            self.entry.options[HOST],
            self.entry.unique_id,
            (data or {}).get("key"),
        )

    async def async_update(self):
        if self.recorder.updating:
            return
        try:
            # A continuous capture owns the single HTTP server. Use the last
            # authenticated version until idle, and recheck just before install.
            installed = self._attr_installed_version
            if self.recorder.phase in ("disarmed", "error"):
                status = await (await self._instrument()).status()
                if status["pending"]:
                    raise UpdateError("Unconfirmed trial boot")
                installed = status["version"]
            if not installed:
                return
            release = await latest_release(async_get_clientsession(self.hass))
            if self.recorder.updating:
                return
            self.release = release
            self._attr_installed_version = installed
            newer = version_tuple(release.version) > version_tuple(installed)
            self._attr_latest_version = release.version if newer else installed
            self._attr_release_url = (
                release.url if newer or installed == release.version else None
            )
            self._attr_release_summary = (
                "Disarm waveform capture first. The instrument will restart and monitoring will pause."
                if newer
                else None
            )
            self._attr_available = True
        except (UpdateError, ClientError, TimeoutError, OSError) as err:
            self._attr_available = False
            _LOGGER.warning(
                "Cannot check SigCap firmware for %s (%s)",
                self.entry.title,
                err if isinstance(err, UpdateError) else type(err).__name__,
            )

    async def async_release_notes(self):
        if not self.release or self.release.version != self.latest_version:
            return None
        return (
            f"## SigCap REV A · {self.release.version}\n\n"
            "**Before installing** finish any open recording and disarm the recorder. Keep power and Wi-Fi connected. "
            "Home Assistant must reconnect and confirm the trial boot. Rearm after the update.\n\n"
            + self.release.notes
        )

    def _progress(self, percent):
        self._attr_update_percentage = percent
        self.async_write_ha_state()

    async def async_install(self, version, backup, **kwargs):
        if (
            self.recorder.updating
            or self.recorder.phase != "disarmed"
            or self.recorder.active_id
        ):
            raise HomeAssistantError(
                "Finish any recording and disarm SigCap before updating firmware"
            )
        if (
            not self.release
            or self.release.version != self.latest_version
            or backup
            or version not in (None, self.release.version)
        ):
            raise HomeAssistantError(
                "Refresh the SigCap firmware update before installing"
            )
        # Claim the recorder before the first await. Do not auto-resume stale rules.
        self.recorder.updating = True
        self._attr_in_progress = True
        try:
            self._progress(1)
            board = await self._instrument()
            session = async_get_clientsession(self.hass)
            release = await latest_release(session)
            if release != self.release:
                raise UpdateError(
                    "Release changed. Refresh and review the new firmware first"
                )
            self._progress(5)
            blob, _ = await application(session, release)
            self._progress(10)
            self._attr_installed_version = await board.install(
                release, blob, self._progress
            )
            self._attr_release_summary = None
        except UpdateError as err:
            raise HomeAssistantError(str(err)) from err
        except (ClientError, TimeoutError, OSError) as err:
            raise HomeAssistantError(
                "SigCap update connection failed. Check status before retrying"
            ) from err
        finally:
            self.recorder.updating = False
            self._attr_in_progress = False
            self._attr_update_percentage = None
            self.async_write_ha_state()
