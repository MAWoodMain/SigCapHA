"""Validated flat action fields shared by the visual editor and API callers."""

import math
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network

import voluptuous as vol
from homeassistant.helpers import config_validation as cv

FPS = 25
HOST = "capture_host"
ENTRY = "config_entry_id"
RATES = (20000, 40000, 80000)
SOURCES = ("manual", "power", "current", "voltage", "entity")
OPERATORS = ("above", "below", "equals", "not_equals")
TARGET = {vol.Required(ENTRY): cv.string}


def local_host(value):
    """Only administrators can opt into HTTP, via integration options."""
    if not value:
        return ""
    ip = IPv4Address(value.strip())
    if not any(
        ip in IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    ):
        raise vol.Invalid("Use a private LAN IPv4 address")
    return str(ip)


def number(value):
    if isinstance(value, bool):
        raise vol.Invalid("Expected a number")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as err:
        raise vol.Invalid("Expected a number") from err
    if not math.isfinite(result):
        raise vol.Invalid("Expected a finite number")
    return result


def seconds(low, high):
    return vol.All(number, vol.Range(min=low, max=high))


def fields(side):
    return {
        vol.Required(f"{side}_source"): vol.In(SOURCES),
        vol.Optional(f"{side}_entity"): cv.entity_id,
        vol.Optional(f"{side}_attribute"): vol.All(str, vol.Length(min=1, max=128)),
        vol.Optional(f"{side}_operator"): vol.In(OPERATORS),
        vol.Optional(f"{side}_value"): vol.Any(
            vol.All(str, vol.Length(min=1, max=255)), number
        ),
        vol.Optional(f"{side}_hold", default=0): seconds(
            0, 120 if side == "start" else 3600
        ),
    }


def validate(data):
    for side in ("start", "end"):
        key = f"{side}_"
        source = data[key + "source"]
        if (source == "entity") != (key + "entity" in data) or (
            source != "entity" and key + "attribute" in data
        ):
            raise vol.Invalid(f"Choose an entity only for {side} source entity")
        op = data.get(key + "operator")
        if source == "manual":
            if op or key + "value" in data or data[key + "hold"]:
                raise vol.Invalid(f"Remove conditions for manual {side}")
            continue
        if not op or key + "value" not in data:
            raise vol.Invalid(f"Set an operator and value for {side}")
        if op in ("above", "below"):
            data[key + "value"] = number(data[key + "value"])
        elif source != "entity" or not isinstance(data[key + "value"], str):
            raise vol.Invalid(
                "Use text equality for entities, above or below for numbers"
            )
    if data["start_hold"] >= data["max_seconds"]:
        raise vol.Invalid("Maximum duration must exceed start hold")
    return data


ARM = vol.All(
    vol.Schema(
        {
            **TARGET,
            **fields("start"),
            **fields("end"),
            vol.Optional("rate", default=20000): vol.All(
                number, vol.In(RATES), vol.Coerce(int)
            ),
            vol.Optional("pre_seconds", default=60): seconds(0, 120),
            vol.Optional("post_seconds", default=0): seconds(0, 600),
            vol.Optional("max_seconds", default=3600): seconds(1, 14400),
        }
    ),
    validate,
)


@dataclass
class Condition:
    """Compare a raw-frame measurement or sampled Home Assistant state."""

    source: str
    entity: str | None = None
    attribute: str | None = None
    operator: str | None = None
    value: float | str | None = None
    hold: float = 0

    @classmethod
    def from_config(cls, config, side):
        prefix = side + "_"
        return cls(
            **{k[len(prefix) :]: v for k, v in config.items() if k.startswith(prefix)}
        )

    def matches(self, hass, frame):
        """None breaks a hold without treating missing data as a release."""
        if self.source == "manual":
            return False
        if self.source == "entity":
            state = hass.states.get(self.entity)
            if state is None or state.state in ("unknown", "unavailable"):
                return None
            raw = (
                state.attributes.get(self.attribute) if self.attribute else state.state
            )
            if (
                raw is None
                or not isinstance(raw, (str, int, float, bool))
                or raw in ("unknown", "unavailable")
            ):
                return None
            if self.operator in ("equals", "not_equals"):
                return (str(raw) == self.value) == (self.operator == "equals")
            try:
                actual = number(raw)
            except vol.Invalid:
                return None
        else:
            actual = frame.metrics[self.source]
        return actual > self.value if self.operator == "above" else actual < self.value
