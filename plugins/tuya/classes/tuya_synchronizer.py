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
"""Синхронизация сенсоров Tuya с системой через SDK."""

from typing import Any, Dict, List, Optional, Set

from umni_plugin_sdk import (
    DeviceDTO,
    DeviceSensorTypeEnum,
    Logger,
    SensorDTO,
)

from .tuya_cloud_client import TuyaCloudClient
from .tuya_values import decode_value
from ..models.tuya_mappings import (
    DENY_DP_CODES,
    DENY_DP_PREFIXES,
    map_sensor_type,
)

HIDDEN_DP_CODES = {
    "battery_state",
}


class TuyaSynchronizer:
    """Синхронизация сенсоров устройства с backend через SDK."""

    def __init__(self, cloud: TuyaCloudClient, device: DeviceDTO, client):
        self.cloud = cloud
        self.device = device
        self.client = client

    def sync_sensors(self) -> List[SensorDTO]:
        specs, writable_codes = self.cloud.get_specs(self.device.external_id)
        if not specs:
            return []
        synced: List[SensorDTO] = []
        for spec in specs:
            sensor = self._update_or_create_sensor(spec, writable_codes)
            if sensor is not None:
                synced.append(sensor)
        return synced

    def sync_values(self, status: Dict[str, Any]) -> None:
        for sensor in self.device.sensors or []:
            code = sensor.capability
            if code in status:
                value = decode_value(sensor, status[code])
                self.client.update_sensor_value(sensor.id, value)

    def _update_or_create_sensor(
            self,
            spec: Dict[str, Any],
            writable_codes: Set[str],
    ) -> Optional[SensorDTO]:
        code = spec.get("code")
        if not code:
            return None
        if code in DENY_DP_CODES or code.startswith(DENY_DP_PREFIXES):
            return None

        writable = code in writable_codes
        sensor_type = map_sensor_type(spec.get("type", ""), code, writable)
        name = spec.get("name") or code
        active = code not in HIDDEN_DP_CODES

        values = spec.get("values")
        if spec.get("type") == "Enum" and isinstance(values, str):
            parsed = DeviceSensorTypeEnum.parse_enum_values(values)
            if parsed:
                values = parsed

        options = {
            "code": code,
            "writable": writable,
            "dp_type": spec.get("type"),
            "values": values,
            "range": spec.get("range"),
            "unit": spec.get("unit"),
            "dpid": spec.get("dp_id"),
        }
        role = DeviceSensorTypeEnum.derive_role(sensor_type, options)
        try:
            created = self.client.upsert_sensor(
                self.device.id,
                {
                    "type": sensor_type.value,
                    "capability": code,
                    "identifier": code,
                    "name": name,
                    "visible_name": name,
                    "unit": spec.get("unit"),
                    "icon": sensor_type.icon,
                    "options": options,
                    "role": role,
                    "active": active,
                },
            )
            return SensorDTO.model_validate(created) if created else None
        except Exception as e:
            Logger.err(f"Failed to sync sensor {code}: {e}")
            return None
