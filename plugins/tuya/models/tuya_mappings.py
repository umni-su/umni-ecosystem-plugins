# Copyright (C) 2025 Mikhail Sazanov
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
"""Маппинг data points (DP) Tuya на типы сенсоров UMNI.

Tuya описывает каждый DP через тип (Boolean, Integer, Value, Enum, String,
Raw, Fault, Bitmap) и код (например switch_1, temp_current). На основе типа
и кода мы выбираем ближайший по смыслу тип сенсора из DeviceSensorTypeEnum.
"""

from umni_plugin_sdk import DeviceSensorTypeEnum

# Базовое соответствие типов DP Tuya типам сенсоров UMNI
TYPE_BASE_MAPPING = {
    "Boolean": DeviceSensorTypeEnum.BOOLEAN,
    "Integer": DeviceSensorTypeEnum.NUMBER,
    "Value": DeviceSensorTypeEnum.FLOAT,
    "Enum": DeviceSensorTypeEnum.STRING,
    "String": DeviceSensorTypeEnum.STRING,
    "Raw": DeviceSensorTypeEnum.STRING,
    "Fault": DeviceSensorTypeEnum.STRING,
    "Bitmap": DeviceSensorTypeEnum.NUMBER,
}

# Семантическое переопределение по коду DP для типовых случаев.
# Позволяет поднять сенсор с generic типа до осмысленного (температура,
# влажность, свет, переключатель и т.д.).
CODE_OVERRIDES = {
    # Переключатели
    "switch": DeviceSensorTypeEnum.SWITCH,
    "switch_1": DeviceSensorTypeEnum.SWITCH,
    "switch_2": DeviceSensorTypeEnum.SWITCH,
    "switch_3": DeviceSensorTypeEnum.SWITCH,
    "switch_4": DeviceSensorTypeEnum.SWITCH,
    "switch_usb": DeviceSensorTypeEnum.SWITCH,
    "switch_backlight": DeviceSensorTypeEnum.SWITCH,
    "child_lock": DeviceSensorTypeEnum.SWITCH,
    # Температура и влажность
    "temp_current": DeviceSensorTypeEnum.TEMPERATURE,
    "temp_set": DeviceSensorTypeEnum.SETPOINT,
    "temp_set_f": DeviceSensorTypeEnum.SETPOINT,
    "temp_correction": DeviceSensorTypeEnum.SETPOINT,
    "lower_temp": DeviceSensorTypeEnum.SETPOINT,
    "upper_temp": DeviceSensorTypeEnum.SETPOINT,
    "hum_current": DeviceSensorTypeEnum.HUMIDITY,
    "humidity_value": DeviceSensorTypeEnum.HUMIDITY,
    "hum_set": DeviceSensorTypeEnum.SETPOINT,
    "dew_point": DeviceSensorTypeEnum.TEMPERATURE,
    # Valencia-датчики (TH/TRV) используют префикс va_
    "va_temperature": DeviceSensorTypeEnum.TEMPERATURE,
    "va_humidity": DeviceSensorTypeEnum.HUMIDITY,
    "va_battery": DeviceSensorTypeEnum.BATTERY,
    "va_temp_unit_convert": DeviceSensorTypeEnum.STRING,
    "va_temp_alarm": DeviceSensorTypeEnum.STRING,
    "va_hum_alarm": DeviceSensorTypeEnum.STRING,
    "temp_unit_convert": DeviceSensorTypeEnum.STRING,
    "temp_alarm": DeviceSensorTypeEnum.STRING,
    "hum_alarm": DeviceSensorTypeEnum.STRING,
    "battery_state": DeviceSensorTypeEnum.STRING,
    # Свет
    "bright_value": DeviceSensorTypeEnum.BRIGHTNESS,
    "bright_value_v2": DeviceSensorTypeEnum.BRIGHTNESS,
    "brightness": DeviceSensorTypeEnum.BRIGHTNESS,
    "color": DeviceSensorTypeEnum.COLOR_HEX,
    "colour_data": DeviceSensorTypeEnum.COLOR_HEX,
    "colour_data_v2": DeviceSensorTypeEnum.COLOR_HEX,
    "color_temp": DeviceSensorTypeEnum.COLOR_TEMP,
    "colour_temperature": DeviceSensorTypeEnum.COLOR_TEMP,
    "temp_value": DeviceSensorTypeEnum.COLOR_TEMP,
    "temp_value_v2": DeviceSensorTypeEnum.COLOR_TEMP,
    # Режимы и состояния
    "work_mode": DeviceSensorTypeEnum.STRING,
    "mode": DeviceSensorTypeEnum.STRING,
    "countdown": DeviceSensorTypeEnum.NUMBER,
    "countdown_1": DeviceSensorTypeEnum.NUMBER,
    "fan_speed": DeviceSensorTypeEnum.FAN,
    "fan_level": DeviceSensorTypeEnum.FAN,
    "lock": DeviceSensorTypeEnum.LOCK,
    "remote_lock": DeviceSensorTypeEnum.LOCK,
    # Счётчики/энергопотребление
    "power": DeviceSensorTypeEnum.POWER,
    "power_energy": DeviceSensorTypeEnum.ENERGY,
    "ele_energy": DeviceSensorTypeEnum.ENERGY,
    "voltage": DeviceSensorTypeEnum.VOLTAGE,
    "current": DeviceSensorTypeEnum.CURRENT,
    "battery_percentage": DeviceSensorTypeEnum.BATTERY,
    # Окружение
    "co2_current": DeviceSensorTypeEnum.CO2,
    "co2": DeviceSensorTypeEnum.CO2,
    "illuminance_value": DeviceSensorTypeEnum.ILLUMINANCE,
    "illuminance": DeviceSensorTypeEnum.ILLUMINANCE,
    # События
    "pir": DeviceSensorTypeEnum.MOTION,
    "motion": DeviceSensorTypeEnum.MOTION,
    "contact_state": DeviceSensorTypeEnum.CONTACT,
    "contact": DeviceSensorTypeEnum.CONTACT,
    "alarm": DeviceSensorTypeEnum.ALARM,
    "smoke": DeviceSensorTypeEnum.ALARM,
    "gas": DeviceSensorTypeEnum.ALARM,
    "water_leak": DeviceSensorTypeEnum.ALARM,
}


# DP-коды, которые не нужны ни в UI, ни в БД: при синхронизации не создаём.
# Это сервисные DP ламп (сцены, музыка, таймеры, режимы), единицы измерения,
# строки-тревоги и диагностика - они только засоряют список сенсоров.
DENY_DP_CODES = {
    # Лампы: сцены/музыка/таймеры/сервисные режимы
    "scene_data",
    "scene_data_v2",
    "music_data",
    "control_data",
    "cycle_timing",
    "rhythm_mode",
    "wakeup_mode",
    "sleep_mode",
    "power_memory",
    "random_timing",
    "do_not_disturb",
    "power_on_state",
    "countdown",
    "schedule",
    # Диагностика/сервис
    "fault",
    "dev_logs",
    "demo_mode",
    "factory_reset",
    "reset_energy",
    "temp_unit_convert",
    "va_temp_unit_convert",
    "adv_mode",
    "basic_anti_flicker",
    "gbk_tone",
    "led_beads_saturation",
    # Строковые тревоги (не события), дублируют показания
    "temp_alarm",
    "hum_alarm",
    "va_temp_alarm",
    "va_hum_alarm",
}

# Префиксы DP, которые не создаём (countdown_1..N, schedule_1..N и т.п.)
DENY_DP_PREFIXES = ("countdown_", "schedule_", "fault_", "left_time")


def map_sensor_type(dp_type: str, code: str, writable: bool) -> DeviceSensorTypeEnum:
    """Подобрать тип сенсора UMNI для DP Tuya.

    Args:
        dp_type: Тип DP Tuya (Boolean, Integer, Value, Enum, ...).
        code: Код DP (switch_1, temp_current, ...).
        writable: Управляется ли DP с устройства (есть в functions).

    Returns:
        Подходящий тип сенсора из DeviceSensorTypeEnum.
    """
    mapped = CODE_OVERRIDES.get(code)

    if mapped is None:
        mapped = TYPE_BASE_MAPPING.get(dp_type, DeviceSensorTypeEnum.STRING)
        # Логический DP, которым можно управлять - это переключатель
        if dp_type == "Boolean" and writable:
            mapped = DeviceSensorTypeEnum.SWITCH

    # DP только для чтения не должен использовать "пишущиеся" типы,
    # иначе UI позволит отправлять команды, которые не пройдут
    if not writable and getattr(mapped, "writable", False):
        mapped = TYPE_BASE_MAPPING.get(dp_type, DeviceSensorTypeEnum.STRING)

    return mapped
