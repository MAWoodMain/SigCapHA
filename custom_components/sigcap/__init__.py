"""Read-only SigCap integration."""

from homeassistant.const import Platform
from homeassistant.exceptions import ConfigEntryNotReady

from .coordinator import SigCapCoordinator
from .listener import listener

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]


async def async_setup_entry(hass, entry):
    coordinator = SigCapCoordinator(hass, entry)
    try:
        unsubscribe = await listener(hass).subscribe(coordinator.receive)
    except OSError as err:
        raise ConfigEntryNotReady(f"Cannot listen on UDP 49321: {err}") from err
    entry.runtime_data = coordinator
    entry.async_on_unload(unsubscribe)
    entry.async_on_unload(coordinator.stop)
    entry.async_on_unload(entry.add_update_listener(_reload))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _reload(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass, entry):
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
