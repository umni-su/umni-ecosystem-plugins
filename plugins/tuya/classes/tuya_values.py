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
"""Конвертация значений DP Tuya между протоколом и "человеческим" видом.

Устройства Tuya хранят значения в сыром формате протокола:
  * числа (Integer/Value) с масштабом: raw = значение * 10**scale
    (например temp_current = 220 при scale=1 это 22.0°C);
 *  яркость - в единицах диапазона (bright_value_v2: min=10, max=1000);
 *  цвет (colour_data, colour_data_v2) - строка HSV "hhh ssss vvv":
    hue 0..360 (4 hex), sat и val 0..1000 (по 4 hex);
 *  Boolean/Enum/String - как есть.

Плагин отдаёт UI и хранит в БД "человеческие" значения:
 *  числа - уже с плавающей точкой (22.0);
 *  яркость - проценты 0..100;
 *  цвет - hex "#RRGGBB" (допускается "#RRGGBBAA" на входе, альфа
    игнорируется - прозрачности в Tuya нет);
 *  цветовая температура - число (обычно mired);
 *  Boolean/Enum/String - как есть.

decode_value() применяется при записи статуса устройства в БД,
encode_value() - при отправке команды на устройство (LAN и облако).
"""

from typing import Any, Dict, Tuple

import json

from umni_plugin_sdk import DeviceSensorTypeEnum

# Коды DP, хранящие цвет в HSV-строке
COLOUR_CODES = {"color", "colour_data", "colour_data_v2"}

# Коды DP яркости с raw-диапазоном (не проценты)
BRIGHTNESS_CODES = {"brightness", "bright_value", "bright_value_v2"}

# Коды DP цветовой температуры (тёплый-холодный белый)
COLOUR_TEMP_CODES = {"color_temp", "colour_temperature",
                     "temp_value", "temp_value_v2"}


def _options(sensor: Any) -> Dict[str, Any]:
    return getattr(sensor, "options", None) or {}


def _values(sensor: Any) -> Dict[str, Any]:
    """Спека values из options сенсора.

    Облако Tuya отдаёт values как JSON-строку, поэтому при сохранении в
    options она попадает в БД строкой - распарсиваем её в dict.
    """
    values = _options(sensor).get("values") or {}
    if isinstance(values, str):
        try:
            values = json.loads(values)
        except (TypeError, ValueError):
            return {}
    return values if isinstance(values, dict) else {}


def _dp_type(sensor: Any) -> str:
    return _options(sensor).get("dp_type") or ""


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _to_number(value: Any) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"Cannot convert to number: {value!r}")


def _as_number(value: Any) -> Any:
    try:
        return _to_number(value)
    except ValueError:
        return value


def _scale(values: Dict[str, Any]) -> int:
    try:
        return int(values.get("scale") or 0)
    except (TypeError, ValueError):
        return 0


def _clamp(raw: float, values: Dict[str, Any]) -> Any:
    rmin = values.get("min")
    rmax = values.get("max")
    step = values.get("step")
    if rmin is not None:
        raw = max(raw, float(rmin))
    if rmax is not None:
        raw = min(raw, float(rmax))
    if step:
        raw = round(raw / float(step)) * float(step)
        if rmin is not None:
            raw = max(raw, float(rmin))
        if rmax is not None:
            raw = min(raw, float(rmax))
    return int(raw) if float(raw).is_integer() else raw


# ========== Яркость: raw-диапазон <-> проценты ==========

def _brightness_to_percent(raw: Any, values: Dict[str, Any]) -> Any:
    rmax = values.get("max")
    if not rmax:
        return raw
    try:
        return round(float(raw) / float(rmax) * 100)
    except (TypeError, ValueError):
        return raw


def _percent_to_brightness(value: Any, values: Dict[str, Any]) -> int:
    rmin = int(values.get("min") or 0)
    rmax = int(values.get("max") or 1000)
    pct = _to_number(value)
    raw = round(pct / 100 * rmax)
    return min(max(raw, rmin), rmax)


# ========== Цвет: HSV-строка Tuya <-> hex RGB ==========

def _colour_to_hex(raw: Any) -> str:
    """HSV-строка Tuya 'hhh ssss vvv' -> '#RRGGBB'.

    Поддерживает:
      - локальный формат: 12-hex-строка "0a0003e803e8" (hue4 + sat4 + val4);
      - облачный формат v2: JSON-строка/ объект {"h":..., "s":..., "v":...},
        где h 0-360, s и v 0-1000.
    Если формат не распознан — возвращает raw без изменений.
    """
    # локальный формат: 12 hex-символов
    if isinstance(raw, str):
        s = raw.strip()
        if len(s) == 12:
            try:
                hue = int(s[0:4], 16)
                sat = int(s[4:8], 16)
                val = int(s[8:12], 16)
            except ValueError:
                pass
            else:
                return _hsv_to_hex(hue, sat, val)
        # облачный JSON: '{"h":...,"s":...,"v":...}'
        if len(s) > 2 and s[0] == '{':
            try:
                parsed = json.loads(s)
            except (json.JSONDecodeError, ValueError):
                parsed = raw
            if isinstance(parsed, dict):
                return _dict_to_hex(parsed)
        return raw
    if isinstance(raw, dict):
        return _dict_to_hex(raw)
    return raw


def _dict_to_hex(d: dict) -> str:
    """Преобразует dict {'h':.., 's':.., 'v':..} или RAW-возвращает."""
    h = d.get('h')
    s = d.get('s')
    v = d.get('v')
    if None in (h, s, v):
        return d
    try:
        return _hsv_to_hex(int(h), int(s), int(v))
    except (TypeError, ValueError):
        return d


def _hsv_to_hex(hue: int, sat: int, val: int) -> str:
    """HSV (h 0-360, s 0-1000, v 0-1000) -> '#RRGGBB'."""
    r, g, b = _hsv_to_rgb(hue, sat / 1000, val / 1000)
    return f"#{r:02x}{g:02x}{b:02x}"


def _hex_to_colour(value: Any) -> str:
    """'#RRGGBB' | 'RRGGBB' | (r, g, b) -> HSV-строка Tuya 'hhh ssss vvv'."""
    r, g, b = _parse_rgb(value)
    hue, sat, val = _rgb_to_hsv(r, g, b)
    return f"{hue:04x}{sat:04x}{val:04x}"


def colour_hsv_with_brightness(hsv: Any, brightness: Any) -> Any:
    """HSV-строка Tuya с заменой V (яркости) на заданные проценты.

    Нужно при изменении яркости цветной лампы: берём текущий цвет и
    пересобираем colour_data с новой яркостью, иначе лампа применит цвет
    со старой яркостью (V из HSV) и вспыхнет белым.
    """
    if not isinstance(hsv, str) or len(hsv.strip()) != 12:
        return hsv
    try:
        hue = int(hsv[0:4], 16)
        sat = int(hsv[4:8], 16)
    except ValueError:
        return hsv
    val = round(_to_number(brightness) / 100 * 1000)
    val = min(max(val, 0), 1000)
    return f"{hue:04x}{sat:04x}{val:04x}"


def _parse_rgb(value: Any) -> Tuple[int, int, int]:
    if isinstance(value, (tuple, list)) and len(value) == 3:
        return int(value[0]), int(value[1]), int(value[2])
    if not isinstance(value, str):
        raise ValueError(f"Cannot parse colour: {value!r}")
    s = value.strip().lstrip("#")
    if len(s) == 6:
        return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    if len(s) == 8:
        # #RRGGBBAA - прозрачность (alpha) игнорируется, Tuya её не знает
        return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    if len(s) == 3:
        return int(s[0] * 2, 16), int(s[1] * 2, 16), int(s[2] * 2, 16)
    raise ValueError(f"Cannot parse colour: {value!r}")


def _rgb_to_hsv(r: int, g: int, b: int) -> Tuple[int, int, int]:
    r, g, b = r / 255, g / 255, b / 255
    hi, lo = max(r, g, b), min(r, g, b)
    delta = hi - lo
    if delta == 0:
        hue, sat = 0.0, 0.0
    else:
        sat = delta / hi
        if hi == r:
            hue = ((g - b) / delta) % 6
        elif hi == g:
            hue = (b - r) / delta + 2
        else:
            hue = (r - g) / delta + 4
        hue *= 60
    return round(hue) % 360, round(sat * 1000), round(hi * 1000)


def _hsv_to_rgb(h: float, s: float, v: float) -> Tuple[int, int, int]:
    h = (h % 360) / 60
    i = int(h)
    f = h - i
    p = v * (1 - s)
    q = v * (1 - f * s)
    t = v * (1 - (1 - f) * s)
    if i == 0:
        r, g, b = v, t, p
    elif i == 1:
        r, g, b = q, v, p
    elif i == 2:
        r, g, b = p, v, t
    elif i == 3:
        r, g, b = p, q, v
    elif i == 4:
        r, g, b = t, p, v
    else:
        r, g, b = v, p, q
    return int(round(r * 255)), int(round(g * 255)), int(round(b * 255))


# ========== Публичные функции ==========

def decode_value(sensor: Any, raw: Any) -> Any:
    """Raw-значение из устройства -> значение для UI и БД."""
    if raw is None:
        return raw

    code = getattr(sensor, "capability", "") or ""
    stype = getattr(sensor, "type", None)
    values = _values(sensor)

    if code in COLOUR_CODES or stype in (
            DeviceSensorTypeEnum.RGB, DeviceSensorTypeEnum.RGBA,
            DeviceSensorTypeEnum.COLOR_HEX):
        return _colour_to_hex(raw)
    if code in BRIGHTNESS_CODES or stype in (
            DeviceSensorTypeEnum.LIGHT, DeviceSensorTypeEnum.BRIGHTNESS):
        return _brightness_to_percent(raw, values)

    # Цветовая температура (тёплый-холодный) - Integer с scale как обычные числа
    if stype == DeviceSensorTypeEnum.COLOR_TEMP:
        scale = _scale(values)
        if not scale:
            return _as_number(raw)
        return round(_as_number(raw) / (10 ** scale), scale)

    dp_type = _dp_type(sensor)
    if dp_type in ("Integer", "Value"):
        scale = _scale(values)
        if not scale:
            return _as_number(raw)
        return round(_as_number(raw) / (10 ** scale), scale)
    if dp_type == "Boolean":
        return _to_bool(raw)
    return raw


def encode_value(sensor: Any, value: Any) -> Any:
    """Значение из UI/БД -> raw для протокола Tuya."""
    code = getattr(sensor, "capability", "") or ""
    stype = getattr(sensor, "type", None)
    values = _values(sensor)

    if code in COLOUR_CODES or stype in (
            DeviceSensorTypeEnum.RGB, DeviceSensorTypeEnum.RGBA,
            DeviceSensorTypeEnum.COLOR_HEX):
        return _hex_to_colour(value)
    if code in BRIGHTNESS_CODES or stype in (
            DeviceSensorTypeEnum.LIGHT, DeviceSensorTypeEnum.BRIGHTNESS):
        return _percent_to_brightness(value, values)
    if stype == DeviceSensorTypeEnum.COLOR_TEMP:
        scale = _scale(values)
        raw = _to_number(value) * (10 ** scale)
        return _clamp(raw, values)
    if stype in (DeviceSensorTypeEnum.SWITCH, DeviceSensorTypeEnum.BOOLEAN,
                 DeviceSensorTypeEnum.MOTION, DeviceSensorTypeEnum.CONTACT,
                 DeviceSensorTypeEnum.ALARM, DeviceSensorTypeEnum.LOCK):
        return _to_bool(value)
    if stype == DeviceSensorTypeEnum.STRING:
        return str(value)

    dp_type = _dp_type(sensor)
    if dp_type in ("Integer", "Value"):
        scale = _scale(values)
        raw = _to_number(value) * (10 ** scale)
        return _clamp(raw, values)
    return value


def is_colour_sensor(sensor: Any) -> bool:
    """Цветовой ли это сенсор (нужен work_mode='colour' при установке)."""
    code = getattr(sensor, "capability", "") or ""
    stype = getattr(sensor, "type", None)
    return code in COLOUR_CODES or stype in (
        DeviceSensorTypeEnum.RGB, DeviceSensorTypeEnum.RGBA,
        DeviceSensorTypeEnum.COLOR_HEX)


def is_brightness_sensor(sensor: Any) -> bool:
    """Сенсор яркости ли это (требует сохранения цвета при установке)."""
    code = getattr(sensor, "capability", "") or ""
    stype = getattr(sensor, "type", None)
    return code in BRIGHTNESS_CODES or stype in (
        DeviceSensorTypeEnum.LIGHT, DeviceSensorTypeEnum.BRIGHTNESS)


def is_colour_temp_sensor(sensor: Any) -> bool:
    """Сенсор цветовой температуры (CCT, тёплый-холодный белый).

    Для него при установке нужен work_mode='white', иначе лампа в цветовом
    режиме проигнорирует значение или переключится непредсказуемо.
    """
    code = getattr(sensor, "capability", "") or ""
    stype = getattr(sensor, "type", None)
    return code in COLOUR_TEMP_CODES or stype == DeviceSensorTypeEnum.COLOR_TEMP
