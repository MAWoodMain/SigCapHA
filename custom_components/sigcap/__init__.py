"""SigCap telemetry and opt-in high speed recording."""

from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN
from .coordinator import SigCapCoordinator
from .download import register_download
from .listener import listener
from .recorder import Recorder
from .services import register_services
from .storage import KEY, Settings

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass, config):
    settings = Settings(hass)
    await settings.load()
    hass.data[KEY] = settings
    register_services(hass)
    register_download(hass)
    return True


async def async_setup_entry(hass, entry):
    coordinator = SigCapCoordinator(hass, entry)
    try:
        unsubscribe = await listener(hass).subscribe(coordinator.receive)
    except OSError as err:
        raise ConfigEntryNotReady(f"Cannot listen on UDP 49321: {err}") from err
    entry.runtime_data = coordinator
    coordinator.recorder = Recorder(hass, entry)

    async def shutdown(event):
        await coordinator.recorder.disarm()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, shutdown)
    )
    entry.async_on_unload(unsubscribe)
    entry.async_on_unload(coordinator.stop)
    entry.async_on_unload(entry.add_update_listener(_reload))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _reload(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass, entry):
    await entry.runtime_data.recorder.disarm()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
