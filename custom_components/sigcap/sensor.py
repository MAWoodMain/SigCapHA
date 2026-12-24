"""Electrical and diagnostic measurements."""

from typing import ClassVar

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.components.sensor import SensorDeviceClass as DC
from homeassistant.components.sensor import SensorStateClass as SC
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfApparentPower,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTime,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import SigCapEntity


def measurement(key, device_class, unit, precision):
    return SensorEntityDescription(
        key=key,
        translation_key=key,
        device_class=device_class,
        state_class=SC.MEASUREMENT,
        native_unit_of_measurement=unit,
        suggested_display_precision=precision,
    )


def diagnostic(key, unit=None, device_class=None, enabled=False):
    return SensorEntityDescription(
        key=key,
        translation_key=key,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=enabled,
        native_unit_of_measurement=unit,
        device_class=device_class,
    )


SENSORS = (
    measurement("voltage", DC.VOLTAGE, UnitOfElectricPotential.VOLT, 2),
    measurement("current", DC.CURRENT, UnitOfElectricCurrent.AMPERE, 3),
    measurement("power", DC.POWER, UnitOfPower.WATT, 2),
    measurement(
        "apparent_power", DC.APPARENT_POWER, UnitOfApparentPower.VOLT_AMPERE, 2
    ),
    measurement("power_factor", DC.POWER_FACTOR, PERCENTAGE, 1),
    measurement("frequency", DC.FREQUENCY, UnitOfFrequency.HERTZ, 2),
    diagnostic("signal", SIGNAL_STRENGTH_DECIBELS_MILLIWATT, DC.SIGNAL_STRENGTH, True),
    diagnostic("uptime", UnitOfTime.SECONDS, DC.DURATION),
    diagnostic("sample_rate", "S/s"),
    diagnostic("drops"),
    diagnostic("skipped"),
    diagnostic("missing_packets", enabled=True),
)
ENERGY = SensorEntityDescription(
    key="net_energy",
    translation_key="net_energy",
    device_class=DC.ENERGY,
    state_class=SC.TOTAL,
    native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    suggested_display_precision=6,
)


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(
        [
            CaptureState(entry),
            NetEnergy(entry, ENERGY),
            *(Reading(entry, d) for d in SENSORS),
        ]
    )


class Reading(SigCapEntity, SensorEntity):
    @property
    def native_value(self):
        return (self.coordinator.data or {}).get(self.entity_description.key)


class NetEnergy(Reading, RestoreSensor):
    """Signed device total. Preserve the reset timestamp across HA restarts."""

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if (old := await self.async_get_last_state()) and (
            stamp := old.attributes.get("last_reset")
        ):
            self._restored = dt_util.parse_datetime(stamp)

    _restored = None

    @property
    def last_reset(self):
        boot = self.coordinator.boot
        if self._restored and boot and abs((self._restored - boot).total_seconds()) < 5:
            return self._restored
        return boot


class CaptureState(SensorEntity):
    """Recorder lifecycle is independent of UDP measurement availability."""

    _attr_has_entity_name = True
    _attr_translation_key = "capture_state"
    _attr_should_poll = False
    _attr_icon = "mdi:waveform"
    _attr_device_class = DC.ENUM
    _attr_options: ClassVar[list[str]] = [
        "disarmed",
        "connecting",
        "priming",
        "armed",
        "recording",
        "post_trigger",
        "waiting_clear",
        "finished",
        "retrying",
        "error",
    ]

    def __init__(self, entry):
        self.recorder = entry.runtime_data.recorder
        self._attr_unique_id = f"{entry.unique_id}_capture_state"
        self._attr_device_info = dr.DeviceInfo(identifiers={(DOMAIN, entry.unique_id)})

    async def async_added_to_hass(self):
        self.recorder.listeners.add(self.async_write_ha_state)
        self.async_on_remove(
            lambda: self.recorder.listeners.discard(self.async_write_ha_state)
        )

    @property
    def native_value(self):
        return self.recorder.phase

    @property
    def extra_state_attributes(self):
        last = self.recorder.last or {}
        return {
            "event_id": self.recorder.active_id,
            "interruptions": self.recorder.interruptions,
            "last_event_id": last.get("event_id"),
            "last_result": last.get("result"),
        }
