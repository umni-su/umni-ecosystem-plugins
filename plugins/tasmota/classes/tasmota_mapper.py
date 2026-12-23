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
"""Преобразование статуса Tasmota и команд в модель сенсоров UMNI."""

import colorsys
import hashlib
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Tuple

from umni_plugin_sdk import DeviceSensorTypeEnum, _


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

    def schema_signature(self) -> Tuple[Any, ...]:
        return (
            self.sensor_type.value,
            self.name,
            self.unit,
            self.role,
            self.icon,
            self.options or {},
            self.active,
        )


_POWER_RE = re.compile(r"^POWER(\d+)$", re.IGNORECASE)
_BINARY_FIELD_RE = re.compile(r"^(switch|button|input|relay)\d*$", re.IGNORECASE)

# field lower -> (тип сенсора, единица измерения)
_FIELD_MAP: Dict[str, Tuple[str, str]] = {
    "temperature": ("TEMPERATURE", "°C"),
    "temp": ("TEMPERATURE", "°C"),
    "dewpoint": ("TEMPERATURE", "°C"),
    "humidity": ("HUMIDITY", "%"),
    "pressure": ("PRESSURE", "hPa"),
    "pressure2": ("PRESSURE", "hPa"),
    "illuminance": ("ILLUMINANCE", "lx"),
    "lux": ("ILLUMINANCE", "lx"),
    "co2": ("CO2", "ppm"),
    "eco2": ("CO2", "ppm"),
    "battery": ("BATTERY", "%"),
    "batterypercentage": ("BATTERY", "%"),
    "voltage": ("VOLTAGE", "V"),
    "current": ("CURRENT", "A"),
    "power": ("POWER", "W"),
    "total": ("ENERGY", "kWh"),
    "today": ("ENERGY", "kWh"),
    "yesterday": ("ENERGY", "kWh"),
    "energy": ("ENERGY", "kWh"),
    "frequency": ("FLOAT", "Hz"),
    "apparentpower": ("FLOAT", "VA"),
    "reactivepower": ("FLOAT", "var"),
    "reactiveenergy": ("FLOAT", "varh"),
    "factor": ("FLOAT", ""),
}

_PRETTY_FIELDS = {
    "temperature": _("Temperature"),
    "temp": _("Temperature"),
    "dewpoint": _("Dew Point"),
    "humidity": _("Humidity"),
    "pressure": _("Pressure"),
    "pressure2": _("Pressure 2"),
    "illuminance": _("Illuminance"),
    "lux": _("Lux"),
    "co2": _("CO2"),
    "eco2": _("eCO2"),
    "battery": _("Battery"),
    "batterypercentage": _("Battery"),
    "voltage": _("Voltage"),
    "current": _("Current"),
    "power": _("Power"),
    "total": _("Total"),
    "today": _("Today"),
    "yesterday": _("Yesterday"),
    "energy": _("Energy"),
    "frequency": _("Frequency"),
    "apparentpower": _("Apparent Power"),
    "reactivepower": _("Reactive Power"),
    "reactiveenergy": _("Reactive Energy"),
    "factor": _("Factor"),
    "pm1": _("PM1"),
    "pm2.5": _("PM2.5"),
    "pm10": _("PM10"),
    "uvindex": _("UV Index"),
    "uvlevel": _("UV Level"),
    "position": _("Position"),
    "direction": _("Direction"),
}


# ========== Идентификация устройства ==========

def normalize_mac(value: Any) -> str:
    text = str(value or "").strip().upper().replace("-", ":")
    if not text:
        return ""
    if ":" not in text and len(text) == 12 and re.fullmatch(r"[0-9A-F]{12}", text):
        text = ":".join(text[i:i + 2] for i in range(0, 12, 2))
    return text


def mac_short(mac: str) -> str:
    return normalize_mac(mac).replace(":", "")[-6:]


def looks_like_tasmota(status: Any) -> bool:
    if not isinstance(status, dict):
        return False
    net = status.get("StatusNET")
    if not isinstance(net, dict) or not net.get("Mac"):
        return False
    return any(
        key in status
        for key in ("StatusFWR", "StatusSTS", "StatusSNS", "Status")
    )


def extract_identity(status: Dict[str, Any]) -> Dict[str, Any]:
    status_block = status.get("Status") if isinstance(status.get("Status"), dict) else {}
    fwr = status.get("StatusFWR") if isinstance(status.get("StatusFWR"), dict) else {}
    net = status.get("StatusNET") if isinstance(status.get("StatusNET"), dict) else {}

    friendly = status_block.get("FriendlyName") or status_block.get("DeviceName")
    if isinstance(friendly, (list, tuple)):
        friendly = friendly[0] if friendly else None
    if not friendly:
        friendly = status_block.get("DeviceName") or status_block.get("Topic")

    identity = {
        "mac": normalize_mac(net.get("Mac")),
        "hostname": net.get("Hostname"),
        "ip": net.get("IPAddress"),
        "gateway": net.get("Gateway"),
        "subnet": net.get("Subnetmask"),
        "dns": net.get("DNSServer") or net.get("DNSServer1"),
        "version": fwr.get("Version"),
        "hardware": fwr.get("Hardware") or fwr.get("Module"),
        "module": status_block.get("Module"),
        "friendly_name": friendly,
        "device_name": status_block.get("DeviceName"),
        "topic": status_block.get("Topic"),
    }
    return {key: value for key, value in identity.items() if value not in (None, "")}


def build_scan_extra(status: Dict[str, Any], ip: Optional[str] = None, port: Optional[int] = None) -> Dict[str, Any]:
    extra = extract_identity(status)
    if ip:
        extra["ip"] = ip
    if port:
        extra["port"] = int(port)
    return extra


# ========== Сенсоры и актуаторы ==========

def _slug(value: Any) -> str:
    text = re.sub(r"[^a-z0-9]+", "_", str(value).lower()).strip("_")
    return text or "value"


def _clip_identifier(value: str, limit: int = 64) -> str:
    if len(value) <= limit:
        return value
    digest = hashlib.sha1(value.encode("utf-8")).hexdigest()[:8]
    return f"{value[:limit - 9]}.{digest}"


def _humanize(key: Any) -> str:
    text = str(key).strip()
    if not text:
        return ""
    low = text.lower()
    if low in _PRETTY_FIELDS:
        return _PRETTY_FIELDS[low]
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    spaced = spaced.replace("_", " ")
    spaced = re.sub(r"(?<=[A-Za-z])(?=\d)", " ", spaced)
    return " ".join(part[:1].upper() + part[1:] for part in spaced.split())


def _pretty_driver(key: Any) -> str:
    text = str(key).strip()
    if text.upper() == "ENERGY":
        return _("Energy")
    return text


def _pretty_path(path: Tuple[str, ...]) -> str:
    if not path:
        return ""
    if len(path) == 1:
        return _humanize(path[0])
    parts = [_pretty_driver(path[0])] + [_humanize(part) for part in path[1:]]
    return " ".join(part for part in parts if part)


def _to_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "on", "yes", "open", "high"):
            return True
        if text in ("0", "false", "off", "no", "closed", "low"):
            return False
    return None


def _to_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _clean_number(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        return round(value, 3)
    return value


def _clamp_number(value: Any, minimum: float, maximum: float) -> int:
    number = _to_number(value)
    if number is None:
        raise ValueError(_("Not a number: {value!r}", value=value))
    return int(round(max(minimum, min(maximum, number))))


def _convert_temperature(value: float, unit: str) -> float:
    if unit.strip().lower() in ("f", "°f", "fahrenheit"):
        return (value - 32.0) * 5.0 / 9.0
    return value


def _convert_pressure(value: float, unit: str) -> float:
    unit = (unit or "hPa").strip().lower()
    if unit == "mmhg":
        return value * 1.33322
    if unit == "inhg":
        return value * 33.8639
    if unit == "kpa":
        return value * 10.0
    if unit == "psi":
        return value * 68.9476
    return value


def _iter_sns_values(node: Dict[str, Any], path: Tuple[str, ...] = ()) -> Iterator[Tuple[Tuple[str, ...], Any]]:
    for key, value in node.items():
        key_str = str(key)
        low = key_str.lower()
        if low == "time" or low.endswith("unit"):
            continue
        next_path = path + (key_str,)
        if isinstance(value, dict):
            if len(path) < 3:
                yield from _iter_sns_values(value, next_path)
            continue
        if isinstance(value, (list, tuple)):
            continue
        yield next_path, value


def _actuator_specs(status: Dict[str, Any]) -> List[SensorSpec]:
    sts = status.get("StatusSTS")
    if not isinstance(sts, dict):
        return []

    specs: List[SensorSpec] = []
    numbered = []
    for key in sts.keys():
        match = _POWER_RE.match(str(key))
        if match:
            numbered.append((int(match.group(1)), key))

    if numbered:
        for index, key in sorted(numbered, key=lambda item: item[0]):
            flag = _to_bool(sts.get(key))
            if flag is None:
                continue
            capability = f"power{index}"
            specs.append(SensorSpec(
                capability=capability,
                identifier=capability,
                sensor_type=DeviceSensorTypeEnum.SWITCH,
                name=_("Relay {index}", index=index),
                value=flag,
                options={"command": f"Power{index}"},
            ))
    elif "POWER" in sts:
        flag = _to_bool(sts.get("POWER"))
        if flag is not None:
            specs.append(SensorSpec(
                capability="power",
                identifier="power",
                sensor_type=DeviceSensorTypeEnum.SWITCH,
                name=_("Relay"),
                value=flag,
                options={"command": "Power"},
            ))

    dimmer = _to_number(sts.get("Dimmer"))
    if dimmer is not None:
        specs.append(SensorSpec(
            capability="dimmer",
            identifier="dimmer",
            sensor_type=DeviceSensorTypeEnum.BRIGHTNESS,
            name=_("Brightness"),
            value=_clean_number(dimmer),
            unit="%",
            options={"command": "Dimmer"},
        ))

    white = _to_number(sts.get("White"))
    if white is not None:
        specs.append(SensorSpec(
            capability="white",
            identifier="white",
            sensor_type=DeviceSensorTypeEnum.BRIGHTNESS,
            name=_("White"),
            value=_clean_number(white),
            unit="%",
            options={"command": "White"},
        ))

    color = _color_hex(sts)
    if color:
        specs.append(SensorSpec(
            capability="color",
            identifier="color",
            sensor_type=DeviceSensorTypeEnum.COLOR_HEX,
            name=_("Color"),
            value=color,
            options={"command": "Color"},
        ))

    ct = _to_number(sts.get("CT"))
    if ct is not None:
        specs.append(SensorSpec(
            capability="ct",
            identifier="ct",
            sensor_type=DeviceSensorTypeEnum.COLOR_TEMP,
            name=_("Color temperature"),
            value=_clean_number(ct),
            options={
                "command": "CT",
                "values": {"min": 153, "max": 500},
            },
        ))

    return specs


def _color_hex(sts: Dict[str, Any]) -> Optional[str]:
    color = sts.get("Color")
    if isinstance(color, str):
        text = color.strip()
        hex_text = text.lstrip("#")
        if re.fullmatch(r"[0-9a-fA-F]{6,12}", hex_text) and len(hex_text) % 2 == 0:
            # Tasmota может отдавать Color как hex (6/8/10/12 символов, каналы RGBCCT).
            return "#" + hex_text[:6].lower()
        parts = [part.strip() for part in text.split(",") if part.strip()]
        if len(parts) >= 3:
            numbers = [_to_number(part) for part in parts[:3]]
            if all(number is not None for number in numbers):
                rgb = [int(round(max(0.0, min(255.0, number)))) for number in numbers]
                return "#" + "".join(f"{channel:02x}" for channel in rgb)

    hsb = sts.get("HSBColor")
    if isinstance(hsb, str):
        parts = [part.strip() for part in hsb.split(",")]
        if len(parts) >= 3:
            numbers = [_to_number(part) for part in parts[:3]]
            if all(number is not None for number in numbers):
                hue, saturation, brightness = numbers
                r, g, b = colorsys.hsv_to_rgb(
                    max(0.0, min(360.0, hue)) / 360.0,
                    max(0.0, min(100.0, saturation)) / 100.0,
                    max(0.0, min(100.0, brightness)) / 100.0,
                )
                return "#" + "".join(
                    f"{int(round(max(0.0, min(1.0, channel)) * 255)):02x}"
                    for channel in (r, g, b)
                )

    channel = sts.get("Channel")
    if isinstance(channel, (list, tuple)) and len(channel) >= 3:
        numbers = [_to_number(value) for value in channel[:3]]
        if all(number is not None for number in numbers):
            rgb = [int(round(max(0.0, min(100.0, number)) * 255 / 100.0)) for number in numbers]
            return "#" + "".join(f"{value:02x}" for value in rgb)

    return None


def _sns_specs(status: Dict[str, Any]) -> List[SensorSpec]:
    sns = status.get("StatusSNS")
    if not isinstance(sns, dict):
        return []

    temp_unit = str(sns.get("TempUnit") or "C")
    pressure_unit = str(sns.get("PressureUnit") or "hPa")
    specs: List[SensorSpec] = []

    for path, raw in _iter_sns_values(sns):
        capability = "sns_" + "_".join(_slug(part) for part in path)
        identifier = _clip_identifier(".".join(path))
        name = _pretty_path(path)
        field = path[-1].lower()

        if _BINARY_FIELD_RE.match(path[-1]):
            flag = _to_bool(raw)
            if flag is None:
                continue
            specs.append(SensorSpec(
                capability=capability,
                identifier=identifier,
                sensor_type=DeviceSensorTypeEnum.BOOLEAN,
                name=name,
                value=flag,
            ))
            continue

        number = _to_number(raw)
        if number is None:
            continue

        mapped = _FIELD_MAP.get(field)
        if mapped:
            type_name, unit = mapped
            sensor_type = getattr(DeviceSensorTypeEnum, type_name)
            if sensor_type == DeviceSensorTypeEnum.TEMPERATURE:
                number = _convert_temperature(number, temp_unit)
            elif sensor_type == DeviceSensorTypeEnum.PRESSURE:
                number = _convert_pressure(number, pressure_unit)
        else:
            sensor_type = DeviceSensorTypeEnum.FLOAT
            unit = ""

        specs.append(SensorSpec(
            capability=capability,
            identifier=identifier,
            sensor_type=sensor_type,
            name=name,
            value=_clean_number(number),
            unit=unit or None,
        ))

    return specs


def build_sensors(status: Dict[str, Any]) -> List[SensorSpec]:
    """Собрать актуальные сенсоры и значения из ответа Status 0."""
    specs: List[SensorSpec] = []
    seen = set()
    for spec in _actuator_specs(status) + _sns_specs(status):
        key = (spec.capability, spec.identifier)
        if key in seen:
            continue
        seen.add(key)
        specs.append(spec)
    return specs


# ========== Команды управления ==========

def normalize_hex(value: Any) -> str:
    if isinstance(value, (list, tuple)) and len(value) >= 3:
        numbers = [_to_number(item) for item in value[:3]]
        if all(number is not None for number in numbers):
            rgb = [int(round(max(0.0, min(255.0, number)))) for number in numbers]
            return "#" + "".join(f"{channel:02x}" for channel in rgb)
        raise ValueError(_("Invalid color: {value!r}", value=value))
    if isinstance(value, dict):
        if all(key in value for key in ("r", "g", "b")):
            return normalize_hex([value["r"], value["g"], value["b"]])
        if all(key in value for key in ("h", "s", "v")):
            hue = (_to_number(value["h"]) or 0.0) % 360.0
            saturation = max(0.0, min(100.0, _to_number(value["s"]) or 0.0)) / 100.0
            brightness = max(0.0, min(100.0, _to_number(value["v"]) or 0.0)) / 100.0
            r, g, b = colorsys.hsv_to_rgb(hue / 360.0, saturation, brightness)
            rgb = [int(round(channel * 255)) for channel in (r, g, b)]
            return "#" + "".join(f"{channel:02x}" for channel in rgb)
        raise ValueError(_("Invalid color: {value!r}", value=value))
    if isinstance(value, str):
        text = value.strip().lstrip("#")
        if len(text) == 3 and re.fullmatch(r"[0-9a-fA-F]{3}", text):
            text = "".join(ch * 2 for ch in text)
        if len(text) == 8 and re.fullmatch(r"[0-9a-fA-F]{8}", text):
            # Цветовой пикер может прислать #RRGGBBAA — альфа Tasmota не нужна.
            text = text[:6]
        if re.fullmatch(r"[0-9a-fA-F]{6}", text):
            return "#" + text.lower()
    raise ValueError(_("Invalid color: {value!r}", value=value))


def _default_command(capability: str) -> Optional[str]:
    cap = (capability or "").strip().lower()
    if cap == "power":
        return "Power"
    match = re.fullmatch(r"power(\d+)", cap)
    if match:
        return f"Power{match.group(1)}"
    if cap == "dimmer":
        return "Dimmer"
    if cap == "white":
        return "White"
    if cap == "color":
        return "Color"
    if cap == "ct":
        return "CT"
    return None


def encode_command(
        capability: Optional[str],
        sensor_type: Optional[DeviceSensorTypeEnum],
        value: Any,
        options: Optional[Dict[str, Any]] = None,
) -> str:
    """Преобразовать значение сенсора UMNI в команду Tasmota."""
    options = options or {}
    command = options.get("command") or _default_command(capability or "")
    if not command:
        raise ValueError(
            _("Unsupported sensor capability: {capability!r}", capability=capability)
        )

    lowered = str(command).strip().lower()
    if lowered.startswith("power"):
        flag = _to_bool(value)
        if flag is None:
            raise ValueError(_("Invalid switch value: {value!r}", value=value))
        return f"{command} {'ON' if flag else 'OFF'}"
    if lowered == "dimmer":
        return f"Dimmer {_clamp_number(value, 0, 100)}"
    if lowered == "white":
        return f"White {_clamp_number(value, 0, 100)}"
    if lowered == "ct":
        return f"CT {_clamp_number(value, 153, 500)}"
    if lowered == "color":
        return f"Color {normalize_hex(value)}"
    raise ValueError(_("Unsupported Tasmota command: {command!r}", command=command))


def normalize_display_value(
        sensor_type: Optional[DeviceSensorTypeEnum],
        value: Any,
) -> Any:
    """Нормализовать значение для оптимистичного обновления сенсора."""
    if sensor_type in (
            DeviceSensorTypeEnum.SWITCH,
            DeviceSensorTypeEnum.LIGHT,
            DeviceSensorTypeEnum.BOOLEAN,
            DeviceSensorTypeEnum.MOTION,
            DeviceSensorTypeEnum.CONTACT,
            DeviceSensorTypeEnum.ALARM,
            DeviceSensorTypeEnum.LOCK,
    ):
        flag = _to_bool(value)
        return flag if flag is not None else bool(value)
    if sensor_type == DeviceSensorTypeEnum.COLOR_HEX:
        try:
            return normalize_hex(value)
        except ValueError:
            return value
    if sensor_type in (
            DeviceSensorTypeEnum.BRIGHTNESS,
            DeviceSensorTypeEnum.COLOR_TEMP,
            DeviceSensorTypeEnum.SETPOINT,
            DeviceSensorTypeEnum.NUMBER,
            DeviceSensorTypeEnum.FLOAT,
    ):
        number = _to_number(value)
        return _clean_number(number) if number is not None else value
    return value
