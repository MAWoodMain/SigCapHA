"""Admin-only, response-capable actions shared by HA and external clients."""

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .const import DOMAIN
from .retention import storage_usage
from .rules import ARM, ENTRY, TARGET
from .storage import MAXIMUM, positive_integer

ACTIONS = {
    "storage_status": vol.Schema(TARGET),
    "set_storage_limits": vol.Schema(
        {
            **TARGET,
            **{
                vol.Optional(key): positive_integer(maximum)
                for key, maximum in MAXIMUM.items()
            },
        }
    ),
    "arm_capture": ARM,
    "start_capture": vol.Schema(TARGET),
    "stop_capture": vol.Schema(TARGET),
    "disarm_capture": vol.Schema(TARGET),
    "capture_status": vol.Schema({vol.Optional(ENTRY): cv.string}),
    "list_captures": vol.Schema(
        {
            **TARGET,
            vol.Optional("limit", default=10): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=100)
            ),
        }
    ),
}


@callback
def register_services(hass):
    async def handle(call):
        data = dict(call.data)
        if call.service == "capture_status" and ENTRY not in data:
            return {
                "devices": [
                    e.runtime_data.recorder.status()
                    for e in hass.config_entries.async_entries(DOMAIN)
                    if e.state is ConfigEntryState.LOADED
                ]
            }
        entry = hass.config_entries.async_get_entry(data[ENTRY])
        if (
            not entry
            or entry.domain != DOMAIN
            or entry.state is not ConfigEntryState.LOADED
        ):
            raise ServiceValidationError("Choose a loaded SigCap config entry")
        recorder = entry.runtime_data.recorder
        match call.service:
            case "set_storage_limits":
                data.pop(ENTRY)
                if not data:
                    raise ServiceValidationError("Specify at least one storage limit")
                await recorder.settings.update(recorder.mac, data)
                return recorder.settings.values(recorder.mac)
            case "storage_status":
                usage = await hass.async_add_executor_job(
                    storage_usage, recorder.root, recorder.settings.limits(recorder.mac)
                )
                return {ENTRY: entry.entry_id, "mac": recorder.mac, **usage}
            case "arm_capture":
                recorder.arm(data)
            case "start_capture":
                recorder.request("start")
            case "stop_capture":
                recorder.request("stop")
            case "disarm_capture":
                await recorder.disarm()
            case "list_captures":
                return {"captures": await recorder.captures(data["limit"])}
        return recorder.status()

    for name, schema in ACTIONS.items():
        async_register_admin_service(
            hass,
            DOMAIN,
            name,
            handle,
            schema,
            supports_response=SupportsResponse.ONLY
            if name in ("capture_status", "list_captures", "storage_status")
            else SupportsResponse.OPTIONAL,
        )
