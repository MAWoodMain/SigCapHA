"""Discover SigCap via Zeroconf or a short passive UDP scan."""

import asyncio

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .const import DEFAULT_INTERVAL, DOMAIN, INTERVAL, INTERVALS
from .listener import listener
from .rules import HOST, local_host
from .telemetry import device_id


def title(mac: str) -> str:
    return f"SigCap {mac[-4:]}"


class SigCapFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return Options()

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo):
        props = discovery_info.properties
        try:
            mac = device_id(props.get("mac"))
        except ValueError:
            return self.async_abort(reason="invalid_device")
        if props.get("board") != "SigCap":
            return self.async_abort(reason="invalid_device")
        await self.async_set_unique_id(mac)
        self._abort_if_unique_id_configured()
        self.context["title_placeholders"] = {"name": title(mac)}
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input=None):
        if user_input is not None:
            self._abort_if_unique_id_configured()
            return self.async_create_entry(title=title(self.unique_id), data={})
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={
                "name": title(self.unique_id),
                "mac": self.unique_id,
            },
        )

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                mac = device_id(user_input["mac"].strip())
            except ValueError:
                errors["mac"] = "invalid_mac"
            else:
                await self.async_set_unique_id(mac)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=title(mac), data={})

        if not hasattr(self, "found"):
            self.found = set()
            try:
                unsubscribe = await listener(self.hass).subscribe(
                    lambda p: self.found.add(p.mac)
                )
            except OSError:
                return self.async_abort(reason="port_busy")
            try:
                await asyncio.sleep(2.2)
            finally:
                unsubscribe()

        known = {entry.unique_id for entry in self._async_current_entries()}
        options = [
            {"label": f"{title(mac)} ({mac})", "value": mac}
            for mac in sorted(self.found - known)
        ]
        field = (
            selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=options,
                    custom_value=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
            if options
            else str
        )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required("mac"): field}),
            errors=errors,
        )


class Options(config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                host = local_host(user_input.get(HOST, ""))
            except ValueError, vol.Invalid:
                errors[HOST] = "invalid_host"
            else:
                return self.async_create_entry(
                    title="", data={INTERVAL: int(user_input[INTERVAL]), HOST: host}
                )
        current = self.config_entry.options.get(INTERVAL, DEFAULT_INTERVAL)
        return self.async_show_form(
            step_id="init",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required(INTERVAL, default=str(current)): vol.In(
                        {str(n): f"{n} s" for n in INTERVALS}
                    ),
                    vol.Optional(
                        HOST,
                        description={
                            "suggested_value": self.config_entry.options.get(HOST, "")
                        },
                    ): str,
                }
            ),
        )
