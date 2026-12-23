# Copyright (C) 2026 Mikhail Sazanov
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""Преобразование статуса Xiaomi-пылесоса в сенсоры UMNI."""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from umni_plugin_sdk import DeviceSensorTypeEnum, _

from .xiaomi_vacuum import G1State


@dataclass
class SensorSpec:
    capability: str
    identifier: str
    sensor_type: DeviceSensorTypeEnum
    name: str
    value: Any
    unit: Optional[str] = None
    options: Optional[Dict[str, Any]] = None
    role: Optional[str] = None
    icon: Optional[str] = None
    active: bool = True

    def __post_init__(self):
        if self.icon is None:
            self.icon = self.sensor_type.icon
        if self.role is None:
            self.role = self.sensor_type.default_role

    def to_upsert_payload(self) -> Dict[str, Any]:
        return {
            "type": self.sensor_type.value,
            "capability": self.capability,
            "identifier": self.identifier,
            "name": self.name,
            "visible_name": self.name,
            "unit": self.unit,
            "icon": self.icon,
            "options": self.options,
            "role": self.role,
            "active": self.active,
        }

    def schema_signature(self) -> tuple:
        return (
            self.sensor_type.value,
            self.name,
            self.unit,
            self.role,
            self.icon,
            self.options or {},
            self.active,
        )


_STATE_LABELS = {
    "Idle": _("Idle"),
    "Sweeping": _("Sweeping"),
    "Paused": _("Paused"),
    "Error": _("Error"),
    "Charging": _("Charging"),
    "GoCharging": _("Returning to dock"),
}

_MODE_LABELS = {
    "GlobalClean": _("Global clean"),
    "SpotClean": _("Spot clean"),
    "Wiping": _("Wiping"),
}


def _safe(getter, default=None):
    try:
        value = getter()
    except Exception:
        return default
    return default if value is None else value


def _enum_name(value: Any) -> Optional[str]:
    if value is None:
        return None
    return getattr(value, "name", str(value))


def _int_value(value: Any, default: Optional[int] = None) -> Optional[int]:
    try:
        return int(value.value)
    except Exception:
        try:
            return int(value)
        except Exception:
            return default


def _minutes(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        seconds = value.total_seconds()
    except Exception:
        return None
    return round(seconds / 60.0, 1)


def build_sensors(status: Any) -> List[SensorSpec]:
    specs: List[SensorSpec] = []

    battery = _safe(lambda: int(status.battery))
    if battery is not None:
        specs.append(SensorSpec(
            capability="battery",
            identifier="battery",
            sensor_type=DeviceSensorTypeEnum.BATTERY,
            name=_("Battery"),
            value=battery,
            unit="%",
        ))

    state_name = _enum_name(_safe(lambda: status.state))
    if state_name:
        state_label = _STATE_LABELS.get(state_name, state_name)
        specs.append(SensorSpec(
            capability="state",
            identifier="state",
            sensor_type=DeviceSensorTypeEnum.INPUT,
            name=_("State"),
            value=state_label,
            options={"values": list(_STATE_LABELS.values())},
            role="mode",
        ))

    mode_name = _enum_name(_safe(lambda: status.operating_mode))
    if mode_name:
        mode_label = _MODE_LABELS.get(mode_name, mode_name)
        specs.append(SensorSpec(
            capability="mode",
            identifier="mode",
            sensor_type=DeviceSensorTypeEnum.INPUT,
            name=_("Cleaning mode"),
            value=mode_label,
            options={"values": list(_MODE_LABELS.values())},
            role="mode",
        ))

    error_code = _safe(lambda: int(status.error_code))
    if error_code is not None:
        specs.append(SensorSpec(
            capability="error",
            identifier="error",
            sensor_type=DeviceSensorTypeEnum.ALARM,
            name=_("Error"),
            value=error_code != 0,
        ))

    fan_speed = _int_value(_safe(lambda: status.fan_speed))
    if fan_speed is not None:
        specs.append(SensorSpec(
            capability="fan_speed",
            identifier="fan_speed",
            sensor_type=DeviceSensorTypeEnum.SETPOINT,
            name=_("Fan speed"),
            value=fan_speed,
            options={
                "command": "fan_speed",
                "min": 0,
                "max": 3,
                "step": 1,
            },
            role="fan",
        ))

    water_level = _int_value(_safe(lambda: status.water_level))
    if water_level is not None:
        specs.append(SensorSpec(
            capability="water_level",
            identifier="water_level",
            sensor_type=DeviceSensorTypeEnum.SETPOINT,
            name=_("Water level"),
            value=water_level,
            options={
                "command": "water_level",
                "min": 1,
                "max": 3,
                "step": 1,
            },
        ))

    mop_state = _enum_name(_safe(lambda: status.mop_state))
    if mop_state:
        specs.append(SensorSpec(
            capability="mop",
            identifier="mop",
            sensor_type=DeviceSensorTypeEnum.BOOLEAN,
            name=_("Mop"),
            value=mop_state == "On",
        ))

    cleaning = state_name == G1State.Sweeping.name
    specs.append(SensorSpec(
        capability="cleaning",
        identifier="cleaning",
        sensor_type=DeviceSensorTypeEnum.SWITCH,
        name=_("Cleaning"),
        value=cleaning,
        options={"command": "cleaning"},
        role="power",
    ))

    specs.append(SensorSpec(
        capability="go_home",
        identifier="go_home",
        sensor_type=DeviceSensorTypeEnum.SWITCH,
        name=_("Return to dock"),
        value=False,
        options={"command": "go_home", "momentary": True},
        role="power",
    ))

    for capability, name, attr in (
            ("main_brush", _("Main brush"), "main_brush_life_level"),
            ("side_brush", _("Side brush"), "side_brush_life_level"),
            ("filter", _("Filter"), "filter_life_level"),
    ):
        level = _safe(lambda attr=attr: int(getattr(status, attr)))
        if level is not None:
            specs.append(SensorSpec(
                capability=capability,
                identifier=capability,
                sensor_type=DeviceSensorTypeEnum.FLOAT,
                name=name,
                value=level,
                unit="%",
            ))

    clean_area = _safe(lambda: float(status.clean_area))
    if clean_area is not None:
        specs.append(SensorSpec(
            capability="clean_area",
            identifier="clean_area",
            sensor_type=DeviceSensorTypeEnum.FLOAT,
            name=_("Cleaned area"),
            value=round(clean_area / 10000.0, 2),
            unit="m²",
        ))

    clean_time = _safe(lambda: _minutes(status.clean_time))
    if clean_time is not None:
        specs.append(SensorSpec(
            capability="clean_time",
            identifier="clean_time",
            sensor_type=DeviceSensorTypeEnum.FLOAT,
            name=_("Cleaning time"),
            value=clean_time,
            unit="min",
        ))

    return specs
