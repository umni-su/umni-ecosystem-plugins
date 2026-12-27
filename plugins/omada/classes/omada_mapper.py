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
"""Преобразование данных Omada Open API в модель сенсоров UMNI."""

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from umni_plugin_sdk import DeviceSensorTypeEnum, _


@dataclass
class SensorSpec:
    """Описание сенсора устройства UMNI."""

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


# Коды detailStatus, означающие что устройство на связи.
CONNECTED_DETAIL_STATUSES = {14, 15, 16, 17}
# Промежуточные состояния (прошивка, перезагрузка, конфигурирование).
TRANSITIONAL_DETAIL_STATUSES = {10, 11, 12, 13, 22, 23, 50}
AP_DEVICE_TYPES = {"ap", "eap"}
SUPPORTED_DEVICE_TYPES = {"ap", "gateway", "switch"}
CONTROL_CAPABILITY = "control_reboot"

# Префиксы сенсоров, которые можно безопасно удалять, когда данные пропали
# (например, у AP исчез радио-диапазон или клиент перешёл на провод).
REMOVABLE_PREFIXES = (
    "radio_",
    "mesh_",
    "clients_",
    "signal_",
    "network_",
)

RADIO_BANDS = (
    ("2g", "wp2g", "2.4 GHz"),
    ("5g", "wp5g", "5 GHz"),
    ("5g2", "wp5g2", "5 GHz-2"),
    ("6g", "wp6g", "6 GHz"),
)

RADIO_ID_BANDS = {
    0: "2.4 GHz",
    1: "5 GHz",
    2: "5 GHz-2",
    3: "6 GHz",
}

WIFI_MODES = {
    0: "11a",
    1: "11b",
    2: "11g",
    3: "11na",
    4: "11ng",
    5: "11ac",
    6: "11axa",
    7: "11axg",
    8: "11beg",
    9: "11bea",
}

CLIENT_EXTERNAL_PREFIX = "client:"


# ========== Идентификация и статусы ==========

def normalize_mac(value: Any) -> str:
    """Приводит MAC к формату Omada ``AA-BB-CC-DD-EE-FF``."""
    text = str(value or "").strip().upper().replace(":", "-").replace(".", "-")
    if not text:
        return ""
    compact = text.replace("-", "")
    if re.fullmatch(r"[0-9A-F]{12}", compact):
        return "-".join(compact[i:i + 2] for i in range(0, 12, 2))
    return text


def short_mac(value: Any) -> str:
    """Последние 6 hex-символов MAC для уникального имени при скане."""
    compact = normalize_mac(value).replace("-", "")
    return compact[-6:] if compact else ""


def scan_name(name: Any, mac: Any, fallback: str = "Omada device") -> str:
    """Уникальное имя устройства для реестра UMNI (name в БД уникален)."""
    base = str(name or "").strip() or fallback
    suffix = short_mac(mac)
    return f"{base} ({suffix})" if suffix else base


def client_external_id(site_id: Any, mac: Any) -> str:
    return f"{CLIENT_EXTERNAL_PREFIX}{site_id}:{normalize_mac(mac)}"


def is_client_external_id(external_id: Any) -> bool:
    return str(external_id or "").startswith(CLIENT_EXTERNAL_PREFIX)


def client_mac_from_external_id(external_id: Any) -> str:
    text = str(external_id or "")
    return normalize_mac(text.rsplit(":", 1)[-1])


def client_site_from_external_id(external_id: Any) -> str:
    text = str(external_id or "")
    if text.startswith(CLIENT_EXTERNAL_PREFIX):
        parts = text[len(CLIENT_EXTERNAL_PREFIX):].rsplit(":", 1)
        if len(parts) == 2:
            return parts[0]
    return ""


def is_ap_type(device_type: Any) -> bool:
    return str(device_type or "").strip().lower() in AP_DEVICE_TYPES


def is_supported_type(device_type: Any) -> bool:
    value = str(device_type or "").strip().lower()
    return not value or value in SUPPORTED_DEVICE_TYPES


def is_device_online(info: Any) -> bool:
    """Устройство на связи по данным списка устройств или AP overview."""
    if not isinstance(info, dict):
        return False
    category = info.get("statusCategory")
    if isinstance(category, int) and not isinstance(category, bool):
        return category == 1
    detail = info.get("detailStatus")
    if isinstance(detail, int) and not isinstance(detail, bool):
        return detail in CONNECTED_DETAIL_STATUSES
    status = info.get("status")
    if isinstance(status, int) and not isinstance(status, bool):
        return status == 1
    return False


def is_transitional_status(info: Any) -> bool:
    """Устройство в промежуточном состоянии (прошивка/перезагрузка и т.п.)."""
    if not isinstance(info, dict):
        return False
    detail = info.get("detailStatus")
    if isinstance(detail, int) and not isinstance(detail, bool):
        return detail in TRANSITIONAL_DETAIL_STATUSES
    status = info.get("status")
    if isinstance(status, int) and not isinstance(status, bool):
        return status == 2
    return False


def parse_uptime(value: Any) -> Optional[int]:
    """Переводит uptime Omada в секунды.

    Поддерживает число секунд, ``0 days 00:44:09`` и текстовый формат
    ``1 day 2 hours 3 minutes``.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if value >= 0 else None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)

    days_match = re.search(r"(\d+)\s*day(?:\(s\)|s)?(?![a-z])", text, re.IGNORECASE)
    days = int(days_match.group(1)) if days_match else 0

    clock = re.search(r"(\d{1,3}):(\d{2}):(\d{2})", text)
    if clock:
        return days * 86400 + int(clock.group(1)) * 3600 + int(clock.group(2)) * 60 + int(clock.group(3))

    total = days * 86400
    matched = bool(days_match)
    units = (
        (r"(\d+)\s*(?:hours?|hrs?|h)\b", 3600),
        (r"(\d+)\s*(?:minutes?|mins?|m)\b", 60),
        (r"(\d+)\s*(?:seconds?|secs?|s)\b", 1),
    )
    for pattern, factor in units:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            total += int(match.group(1)) * factor
            matched = True
    return total if matched else None


# ========== Вспомогательные функции сенсоров ==========

def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> Optional[int]:
    number = _number(value)
    if number is None:
        return None
    try:
        return int(number)
    except (TypeError, ValueError, OverflowError):
        return None


def _first_not_none(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def _spec(
        capability: str,
        sensor_type: DeviceSensorTypeEnum,
        name: str,
        value: Any,
        unit: Optional[str] = None,
        icon: Optional[str] = None,
) -> SensorSpec:
    return SensorSpec(
        capability=capability,
        identifier=capability,
        sensor_type=sensor_type,
        name=name,
        value=value,
        unit=unit,
        icon=icon,
    )


# ========== Сенсоры устройств Omada ==========

def summarize_clients(clients: Any) -> Dict[str, Any]:
    """Агрегирует показатели беспроводных клиентов для сенсоров AP."""
    items = []
    for client in clients or []:
        if not isinstance(client, dict):
            continue
        if client.get("active") is False:
            continue
        items.append(client)

    levels = []
    rssi_values = []
    for client in items:
        level = _number(client.get("signalLevel"))
        if level is not None:
            levels.append(float(level))
        rssi = _number(client.get("rssi"))
        if rssi is not None and rssi != 0:
            rssi_values.append(float(rssi))

    return {
        "count": len(items),
        "signal_avg": round(sum(levels) / len(levels), 1) if levels else None,
        "rssi_avg": round(sum(rssi_values) / len(rssi_values), 1) if rssi_values else None,
        "rssi_min": min(rssi_values) if rssi_values else None,
    }


def _radio_specs(radios: Any) -> List[SensorSpec]:
    specs: List[SensorSpec] = []
    if not isinstance(radios, dict):
        return specs
    for band_key, api_key, label in RADIO_BANDS:
        data = radios.get(api_key)
        if not isinstance(data, dict) or not data:
            continue
        prefix = f"radio_{band_key}_"

        channel = data.get("actualChannel")
        if channel not in (None, ""):
            channel_text = str(channel).strip()
            match = re.match(r"^\s*(\d+)", channel_text)
            if match:
                specs.append(_spec(
                    f"{prefix}channel",
                    DeviceSensorTypeEnum.NUMBER,
                    _("Channel ({band})", band=label),
                    int(match.group(1)),
                    icon="mdi-radio-tower",
                ))
            else:
                specs.append(_spec(
                    f"{prefix}channel",
                    DeviceSensorTypeEnum.STRING,
                    _("Channel ({band})", band=label),
                    channel_text,
                    icon="mdi-radio-tower",
                ))

        bandwidth = str(data.get("bandWidth") or "").strip()
        if bandwidth:
            specs.append(_spec(
                f"{prefix}bandwidth",
                DeviceSensorTypeEnum.STRING,
                _("Bandwidth ({band})", band=label),
                bandwidth,
                icon="mdi-swap-horizontal",
            ))

        tx_power = _int(data.get("txPower"))
        if tx_power is not None:
            specs.append(_spec(
                f"{prefix}tx_power",
                DeviceSensorTypeEnum.NUMBER,
                _("TX power ({band})", band=label),
                tx_power,
                unit="dBm",
                icon="mdi-access-point",
            ))

        max_rate = _int(data.get("maxTxRate"))
        if max_rate is not None:
            specs.append(_spec(
                f"{prefix}max_tx_rate",
                DeviceSensorTypeEnum.NUMBER,
                _("Max TX rate ({band})", band=label),
                max_rate,
                unit="Mbit/s",
                icon="mdi-speedometer",
            ))

        for key, code, title, icon in (
                ("txUtil", "tx_util", _("TX utilization ({band})", band=label), "mdi-upload"),
                ("rxUtil", "rx_util", _("RX utilization ({band})", band=label), "mdi-download"),
                ("interUtil", "inter_util", _("Interference ({band})", band=label), "mdi-signal-off"),
                ("busyUtil", "busy_util", _("Busy utilization ({band})", band=label), "mdi-chart-arc"),
        ):
            if key not in data:
                continue
            util = _number(data.get(key))
            if util is None:
                continue
            specs.append(_spec(
                f"{prefix}{code}",
                DeviceSensorTypeEnum.FLOAT,
                title,
                util,
                unit="%",
                icon=icon,
            ))
    return specs


def _overview_specs(overview: Any) -> List[SensorSpec]:
    specs: List[SensorSpec] = []
    if not isinstance(overview, dict):
        return specs
    if not overview.get("wirelessLinked"):
        return specs
    uplink = overview.get("wirelessUplink")
    if not isinstance(uplink, dict):
        uplink = overview.get("wireless uplink info")
    if not isinstance(uplink, dict):
        return specs

    rssi = _int(uplink.get("rssi"))
    if rssi is not None:
        specs.append(_spec(
            "mesh_rssi",
            DeviceSensorTypeEnum.NUMBER,
            _("Uplink RSSI"),
            rssi,
            unit="dBm",
            icon="mdi-wifi-strength-3",
        ))
    snr = _int(uplink.get("snr"))
    if snr is not None:
        specs.append(_spec(
            "mesh_snr",
            DeviceSensorTypeEnum.NUMBER,
            _("Uplink SNR"),
            snr,
            unit="dB",
            icon="mdi-signal",
        ))
    uplink_name = str(uplink.get("name") or uplink.get("uplinkMac") or "").strip()
    if uplink_name:
        specs.append(_spec(
            "mesh_uplink",
            DeviceSensorTypeEnum.STRING,
            _("Uplink AP"),
            uplink_name,
            icon="mdi-access-point-network",
        ))
    return specs


def _client_stat_specs(stats: Any) -> List[SensorSpec]:
    if not isinstance(stats, dict):
        return []
    specs: List[SensorSpec] = []
    specs.append(_spec(
        "clients_count",
        DeviceSensorTypeEnum.NUMBER,
        _("Connected clients"),
        int(stats.get("count") or 0),
        icon="mdi-account-multiple",
    ))
    signal_avg = _number(stats.get("signal_avg"))
    if signal_avg is not None:
        specs.append(_spec(
            "clients_signal_avg",
            DeviceSensorTypeEnum.FLOAT,
            _("Average client signal"),
            round(float(signal_avg), 1),
            unit="%",
            icon="mdi-wifi-strength-2",
        ))
    rssi_avg = _number(stats.get("rssi_avg"))
    if rssi_avg is not None:
        specs.append(_spec(
            "clients_rssi_avg",
            DeviceSensorTypeEnum.NUMBER,
            _("Average client RSSI"),
            round(float(rssi_avg), 1),
            unit="dBm",
            icon="mdi-wifi-strength-2",
        ))
    rssi_min = _number(stats.get("rssi_min"))
    if rssi_min is not None:
        specs.append(_spec(
            "clients_rssi_min",
            DeviceSensorTypeEnum.NUMBER,
            _("Worst client RSSI"),
            round(float(rssi_min), 1),
            unit="dBm",
            icon="mdi-wifi-strength-1",
        ))
    return specs


def build_device_sensors(
        info: Any,
        meta: Optional[Dict[str, Any]] = None,
        overview: Any = None,
        radios: Any = None,
        client_stats: Any = None,
) -> List[SensorSpec]:
    """Собирает список сенсоров для устройства Omada (AP/switch/gateway)."""
    specs: List[SensorSpec] = []
    info = info if isinstance(info, dict) else {}

    cpu = _number(_first_not_none(
        overview.get("cpuUtil") if isinstance(overview, dict) else None,
        info.get("cpuUtil"),
    ))
    if cpu is not None:
        specs.append(_spec(
            "cpu_util",
            DeviceSensorTypeEnum.FLOAT,
            _("CPU utilization"),
            cpu,
            unit="%",
            icon="mdi-cpu-64-bit",
        ))

    mem = _number(_first_not_none(
        overview.get("memUtil") if isinstance(overview, dict) else None,
        overview.get("memoryUtil") if isinstance(overview, dict) else None,
        info.get("memUtil"),
    ))
    if mem is not None:
        specs.append(_spec(
            "mem_util",
            DeviceSensorTypeEnum.FLOAT,
            _("Memory utilization"),
            mem,
            unit="%",
            icon="mdi-memory",
        ))

    uptime = None
    if isinstance(overview, dict):
        uptime = _int(overview.get("uptimeLong"))
    if uptime is None:
        uptime = parse_uptime(info.get("uptime"))
    if uptime is not None:
        specs.append(_spec(
            "uptime",
            DeviceSensorTypeEnum.NUMBER,
            _("Uptime"),
            uptime,
            unit="s",
            icon="mdi-clock-outline",
        ))

    specs.extend(_overview_specs(overview))
    specs.extend(_radio_specs(radios))
    specs.extend(_client_stat_specs(client_stats))

    specs.append(SensorSpec(
        capability=CONTROL_CAPABILITY,
        identifier=CONTROL_CAPABILITY,
        sensor_type=DeviceSensorTypeEnum.SWITCH,
        name=_("Reboot"),
        value=False,
        icon="mdi-restart",
    ))
    return specs


# ========== Сенсоры клиентов Wi-Fi ==========

def build_client_sensors(info: Any, meta: Optional[Dict[str, Any]] = None) -> List[SensorSpec]:
    """Собирает сенсоры клиента сети (опционально, include_clients)."""
    specs: List[SensorSpec] = []
    info = info if isinstance(info, dict) else {}
    wireless = bool(info.get("wireless"))

    specs.append(_spec(
        "network_connection",
        DeviceSensorTypeEnum.STRING,
        _("Connection"),
        _("Wireless") if wireless else _("Wired"),
        icon="mdi-wifi" if wireless else "mdi-ethernet",
    ))

    ip = str(info.get("ip") or "").strip()
    if ip:
        specs.append(_spec(
            "network_ip",
            DeviceSensorTypeEnum.STRING,
            _("IP address"),
            ip,
            icon="mdi-ip-network",
        ))

    uptime = _int(info.get("uptime"))
    if uptime is not None:
        specs.append(_spec(
            "network_uptime",
            DeviceSensorTypeEnum.NUMBER,
            _("Uptime"),
            uptime,
            unit="s",
            icon="mdi-clock-outline",
        ))

    if wireless:
        signal_level = _number(info.get("signalLevel"))
        if signal_level is not None:
            specs.append(_spec(
                "signal_level",
                DeviceSensorTypeEnum.NUMBER,
                _("Signal level"),
                int(signal_level),
                unit="%",
                icon="mdi-wifi-strength-3",
            ))

        rssi = _int(info.get("rssi"))
        if rssi is not None and rssi != 0:
            specs.append(_spec(
                "signal_rssi",
                DeviceSensorTypeEnum.NUMBER,
                _("RSSI"),
                rssi,
                unit="dBm",
                icon="mdi-signal",
            ))

        snr = _int(info.get("snr"))
        if snr is not None and snr != 0:
            specs.append(_spec(
                "signal_snr",
                DeviceSensorTypeEnum.NUMBER,
                _("SNR"),
                snr,
                unit="dB",
                icon="mdi-signal-variant",
            ))

        ssid = str(info.get("ssid") or "").strip()
        if ssid:
            specs.append(_spec(
                "network_ssid",
                DeviceSensorTypeEnum.STRING,
                _("SSID"),
                ssid,
                icon="mdi-wifi-cog",
            ))

        ap_name = str(info.get("apName") or info.get("apMac") or "").strip()
        if ap_name:
            specs.append(_spec(
                "network_ap",
                DeviceSensorTypeEnum.STRING,
                _("Access point"),
                ap_name,
                icon="mdi-access-point",
            ))

        band = RADIO_ID_BANDS.get(_int(info.get("radioId")))
        if band:
            specs.append(_spec(
                "network_band",
                DeviceSensorTypeEnum.STRING,
                _("Band"),
                band,
                icon="mdi-wifi",
            ))

        channel = _int(info.get("channel"))
        if channel is not None:
            specs.append(_spec(
                "network_channel",
                DeviceSensorTypeEnum.NUMBER,
                _("Channel"),
                channel,
                icon="mdi-radio-tower",
            ))

        wifi_mode = WIFI_MODES.get(_int(info.get("wifiMode")))
        if wifi_mode:
            specs.append(_spec(
                "network_wifi_mode",
                DeviceSensorTypeEnum.STRING,
                _("Wi-Fi mode"),
                wifi_mode,
                icon="mdi-wifi-settings",
            ))

        rx_rate = _number(info.get("rxRate"))
        if rx_rate is not None:
            specs.append(_spec(
                "network_rx_rate",
                DeviceSensorTypeEnum.FLOAT,
                _("RX rate"),
                round(float(rx_rate) / 1000.0, 2),
                unit="Mbit/s",
                icon="mdi-upload",
            ))

        tx_rate = _number(info.get("txRate"))
        if tx_rate is not None:
            specs.append(_spec(
                "network_tx_rate",
                DeviceSensorTypeEnum.FLOAT,
                _("TX rate"),
                round(float(tx_rate) / 1000.0, 2),
                unit="Mbit/s",
                icon="mdi-download",
            ))
    else:
        connected_to = str(
            info.get("switchName") or info.get("gatewayName") or ""
        ).strip()
        if connected_to:
            specs.append(_spec(
                "network_device",
                DeviceSensorTypeEnum.STRING,
                _("Connected device"),
                connected_to,
                icon="mdi-lan",
            ))

        port = _int(info.get("port"))
        if port is not None and port > 0:
            specs.append(_spec(
                "network_port",
                DeviceSensorTypeEnum.NUMBER,
                _("Port"),
                port,
                icon="mdi-ethernet-port",
            ))

        vlan = _int(info.get("vid"))
        if vlan is not None and vlan > 0:
            specs.append(_spec(
                "network_vlan",
                DeviceSensorTypeEnum.NUMBER,
                _("VLAN"),
                vlan,
                icon="mdi-tag",
            ))

    return specs
