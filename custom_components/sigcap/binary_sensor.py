"""SigCap operating status."""

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory

from .coordinator import SigCapEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(
        Status(
            entry,
            BinarySensorEntityDescription(
                key=key, translation_key=key, entity_category=EntityCategory.DIAGNOSTIC
            ),
        )
        for key in ("calibrated", "streaming", "valid")
    )


class Status(SigCapEntity, BinarySensorEntity):
    @property
    def is_on(self):
        return (self.coordinator.data or {}).get(self.entity_description.key)
