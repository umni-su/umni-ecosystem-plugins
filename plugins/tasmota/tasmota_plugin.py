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
"""Плагин Tasmota для UMNI Ecosystem.

Интеграция идёт через штатный HTTP JSON API Tasmota (/cm?cmnd=...),
без MQTT и без сторонних библиотек.
"""

import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from pydantic import Field

from umni_plugin_sdk import (
    BasePlugin,
    BasePluginConfig,
    DeviceDTO,
    DeviceScanDTO,
    DeviceSensorTypeEnum,
    Logger,
    LoggerType,
    SensorDTO,
    _,
)
from .classes import tasmota_discovery
from .classes.tasmota_client import TasmotaClient, TasmotaError
from .classes.tasmota_mapper import (
    SensorSpec,
    build_sensors,
    encode_command,
    extract_identity,
    looks_like_tasmota,
    normalize_display_value,
    normalize_mac,
)

_MISSING = object()


class TasmotaPluginConfig(BasePluginConfig):
    poll_interval: int = Field(
        30,
        ge=5,
        le=3600,
        title=_("Poll interval (seconds)"),
        description=_("How often to read Status 0 from registered devices"),
    )
    request_timeout: float = Field(
        3.0,
        ge=0.5,
        le=30.0,
        title=_("HTTP timeout (seconds)"),
        description=_("Timeout for a request to a single Tasmota device"),
    )
    offline_after: int = Field(
        3,
        ge=1,
        le=20,
        title=_("Failures before offline"),
        description=_("Consecutive failed polls before marking the device offline"),
    )
    scan_subnets: str = Field(
        "",
        title=_("Scan subnets"),
        description=_(
            "Comma-separated CIDR (e.g. 192.168.1.0/24). Empty — local /24 subnet"
        ),
    )
    scan_ports: str = Field(
        "80",
        title=_("Scan ports"),
        description=_("Comma-separated HTTP ports; default 80"),
    )
    scan_workers: int = Field(
        64,
        ge=1,
        le=256,
        title=_("Scan workers"),
        description=_("Number of parallel HTTP probes during network scan"),
    )
    scan_timeout: float = Field(
        1.0,
        ge=0.2,
        le=10.0,
        title=_("Scan timeout (seconds)"),
        description=_("HTTP probe timeout for a single address during scan"),
    )
    scan_max_hosts: int = Field(
        2048,
        ge=1,
        le=65536,
        title=_("Max hosts per scan"),
        description=_("Protection against scanning too large subnets at once"),
    )
    web_username: str = Field(
        "admin",
        title=_("Web username"),
        description=_("Tasmota web interface username (default admin)"),
    )
    web_password: Optional[str] = Field(
        None,
        title=_("Web password"),
        description=_("Tasmota WebPassword; leave empty if no password is set"),
        json_schema_extra={
            "sensitive": True,
            "sensitive_type": "token",
        },
    )


class TasmotaPlugin(BasePlugin):
    """Плагин Tasmota: скан, опрос сенсоров и управление по HTTP."""

    config_class = TasmotaPluginConfig
    plugin_name = "tasmota"

    def __init__(self, config=None, client=None):
        super().__init__(config=config, client=client)
        self._stop_event = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()
        self._failures: Dict[str, int] = {}
        self._last_values: Dict[Tuple[int, str, str], Any] = {}
        self._ifaces_saved: Dict[int, Tuple[Any, ...]] = {}
        self._next_rediscovery: Dict[str, float] = {}

    # ========== Жизненный цикл ==========

    def execute(self, data: Dict[str, Any] = None) -> Any:
        """Запускает фоновый поток опроса зарегистрированных устройств."""
        self._stop_event.clear()
        if not self._poll_thread or not self._poll_thread.is_alive():
            self._poll_thread = threading.Thread(
                target=self._poll_worker,
                daemon=True,
                name=f"TasmotaPoll-{self.name}",
            )
            self._poll_thread.start()
        return {"status": "running"}

    def on_stop(self):
        self._stop_event.set()
        if self._poll_thread and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=5)
        super().on_stop()
        Logger.debug(
            _("Tasmota plugin {name} stopped", name=self.name),
            LoggerType.PLUGINS,
        )

    def on_config_update(self, new_config: Dict[str, Any]):
        super().on_config_update(new_config)
        with self._lock:
            self._ifaces_saved.clear()

    # ========== Сканирование ==========

    def scan_devices(self) -> List[DeviceScanDTO]:
        """Сканирование сети HTTP-запросами Status 0."""
        return tasmota_discovery.scan_devices(
            scan_subnets=self.config.scan_subnets,
            scan_ports=self.config.scan_ports,
            username=self._username(),
            password=self._password(),
            timeout=float(self.config.scan_timeout),
            workers=int(self.config.scan_workers),
            max_hosts=int(self.config.scan_max_hosts),
        )

    # ========== Управление ==========

    def set_sensor_value(self, sensor: SensorDTO, value: Any) -> bool:
        """Отправить команду на устройство Tasmota."""
        if not sensor or not sensor.device or not sensor.device.external_id:
            return False

        external_id = sensor.device.external_id
        device = self.client.get_device_by_external_id(external_id) or sensor.device
        meta = dict(device.meta or {})
        ip = meta.get("ip") or meta.get("local_ip")
        port = int(meta.get("port") or 80)
        if not ip:
            Logger.debug(
                _(
                    "Tasmota set_sensor_value skipped (dev={external_id}): no ip",
                    external_id=external_id,
                ),
                LoggerType.PLUGINS,
            )
            return False

        sensor_type = self._sensor_type(sensor.type)
        try:
            command = encode_command(
                sensor.capability,
                sensor_type,
                value,
                sensor.options,
            )
        except (TypeError, ValueError) as e:
            Logger.debug(
                _(
                    "Tasmota command encode failed (dev={external_id}, "
                    "cap={capability}): {error}",
                    external_id=external_id,
                    capability=sensor.capability,
                    error=e,
                ),
                LoggerType.PLUGINS,
            )
            return False

        try:
            response = self._client(ip, port).command(command)
        except TasmotaError as e:
            Logger.debug(
                _(
                    "Tasmota command failed (dev={external_id}, ip={ip}, "
                    "cmd={command!r}): {error}",
                    external_id=external_id,
                    ip=ip,
                    command=command,
                    error=e,
                ),
                LoggerType.PLUGINS,
            )
            return False

        warning = response.get("WARNING") or response.get("Warning")
        if warning:
            Logger.warn(
                _(
                    "Tasmota command warning (dev={external_id}, "
                    "cmd={command!r}): {warning}",
                    external_id=external_id,
                    command=command,
                    warning=warning,
                ),
                LoggerType.PLUGINS,
            )
            return False

        # После команды обновляем состояние из устройства, чтобы сразу увидеть
        # связанные изменения (например, POWER/Dimmer/Color).
        synced = False
        try:
            status = self._client(ip, port).status()
            if self._status_belongs_to(status, external_id):
                self._sync_device(device, status, ip, port)
                self._mark_online(device)
                synced = True
        except TasmotaError as e:
            Logger.debug(
                _(
                    "Tasmota post-command status failed (dev={external_id}): {error}",
                    external_id=external_id,
                    error=e,
                ),
                LoggerType.PLUGINS,
            )

        if not synced and sensor.id is not None:
            try:
                self.client.update_sensor_value(
                    sensor.id,
                    normalize_display_value(sensor_type, value),
                )
            except Exception as e:
                Logger.debug(
                    _(
                        "Tasmota optimistic value update failed "
                        "(dev={external_id}): {error}",
                        external_id=external_id,
                        error=e,
                    ),
                    LoggerType.PLUGINS,
                )

        return True

    def locate(self, external_id: str) -> bool:
        """Найти устройство по MAC в подсети и обновить IP/meta."""
        device = self.client.get_device_by_external_id(external_id)
        if device is None:
            return False

        meta = dict(device.meta or {})
        ip = meta.get("ip") or meta.get("local_ip")
        port = int(meta.get("port") or 80)

        if ip:
            status = self._safe_status(ip, port)
            if status and self._status_belongs_to(status, external_id):
                self._sync_device(device, status, ip, port)
                self._mark_online(device)
                return True

        found = self._rediscover(external_id, force=True)
        if not found:
            return False
        ip, port = found
        status = self._safe_status(ip, port)
        if not status or not self._status_belongs_to(status, external_id):
            return False
        self._mark_online(device)
        self._sync_device(device, status, ip, port)
        return True

    def cleanup_sensors(self) -> Dict[str, Any]:
        """Удалить сенсоры, которых больше нет в текущем Status 0."""
        removed = 0
        devices = self.client.get_plugin_devices() or []
        for device in devices:
            if not device.external_id:
                continue
            meta = dict(device.meta or {})
            ip = meta.get("ip") or meta.get("local_ip")
            port = int(meta.get("port") or 80)
            if not ip:
                continue
            status = self._safe_status(ip, port)
            if not status or not self._status_belongs_to(status, device.external_id):
                continue

            live = {spec.capability for spec in build_sensors(status)}
            stale = sorted({
                sensor.capability
                for sensor in (device.sensors or [])
                if sensor.capability and sensor.capability not in live
            })
            if not stale:
                continue
            try:
                count = self.client.remove_sensors(device.id, capabilities=stale)
                removed += int(count or 0)
            except Exception as e:
                Logger.debug(
                    _(
                        "Tasmota cleanup_sensors failed (dev={external_id}): {error}",
                        external_id=device.external_id,
                        error=e,
                    ),
                    LoggerType.PLUGINS,
                )
                continue
            with self._lock:
                for key in list(self._last_values.keys()):
                    if key[0] == device.id and key[1] in stale:
                        self._last_values.pop(key, None)
        return {"removed": removed}

    # ========== Фоновый опрос ==========

    def _poll_worker(self):
        while not self._stop_event.is_set():
            try:
                self._poll_devices()
            except Exception as e:
                Logger.err(
                    _("Tasmota poll error: {error}", error=e),
                    LoggerType.PLUGINS,
                )
            self._stop_event.wait(max(1, int(self.config.poll_interval)))
        Logger.debug(
            _("Tasmota poll worker stopped"),
            LoggerType.PLUGINS,
        )

    def _poll_devices(self):
        devices = self.client.get_plugin_devices() or []
        for device in devices:
            if self._stop_event.is_set():
                return
            try:
                self._poll_device(device)
            except Exception as e:
                Logger.err(
                    _(
                        "Tasmota poll device error (dev={external_id}): {error}",
                        external_id=device.external_id,
                        error=e,
                    ),
                    LoggerType.PLUGINS,
                )

    def _poll_device(self, device: DeviceDTO):
        external_id = device.external_id
        if not external_id:
            return

        meta = dict(device.meta or {})
        ip = meta.get("ip") or meta.get("local_ip")
        port = int(meta.get("port") or 80)
        status = self._safe_status(ip, port) if ip else None
        if status is not None and not self._status_belongs_to(status, external_id):
            status = None

        if status is None:
            failures = self._failures.get(external_id, 0) + 1
            if not ip or failures >= int(self.config.offline_after):
                found = self._rediscover(external_id)
                if found:
                    ip, port = found
                    status = self._safe_status(ip, port)
                    if status is not None and not self._status_belongs_to(status, external_id):
                        status = None

        if status is None:
            self._note_failure(device)
            return

        self._mark_online(device)
        self._sync_device(device, status, ip, port)

    def _sync_device(
            self,
            device: DeviceDTO,
            status: Dict[str, Any],
            ip: str,
            port: int,
    ) -> None:
        identity = extract_identity(status)
        self._update_meta(device, identity, ip, port)
        self._sync_sensors(device, status)

    def _update_meta(
            self,
            device: DeviceDTO,
            identity: Dict[str, Any],
            ip: str,
            port: int,
    ) -> None:
        meta = dict(device.meta or {})
        changed = False
        for key in (
                "mac",
                "hostname",
                "version",
                "hardware",
                "module",
                "friendly_name",
                "gateway",
                "subnet",
                "dns",
        ):
            value = identity.get(key)
            if value not in (None, "") and meta.get(key) != value:
                meta[key] = value
                changed = True
        if ip and meta.get("ip") != ip:
            meta["ip"] = ip
            changed = True
        if int(meta.get("port") or 0) != int(port):
            meta["port"] = int(port)
            changed = True

        if changed:
            try:
                self.client.update_device_meta(device.id, meta)
                device.meta = meta
            except Exception as e:
                Logger.debug(
                    _(
                        "Tasmota meta update failed (dev={external_id}): {error}",
                        external_id=device.external_id,
                        error=e,
                    ),
                    LoggerType.PLUGINS,
                )

        iface = (
            identity.get("mac") or device.external_id,
            ip,
            identity.get("subnet") or "",
            identity.get("gateway") or "",
            identity.get("hostname") or "",
        )
        if self._ifaces_saved.get(device.id) != iface:
            try:
                self.client.save_network_interface(
                    device_id=device.id,
                    name="wifi",
                    mac=iface[0],
                    ip=ip,
                    mask=iface[2],
                    gw=iface[3],
                )
                self._ifaces_saved[device.id] = iface
            except Exception as e:
                Logger.debug(
                    _(
                        "Tasmota network interface save failed "
                        "(dev={external_id}): {error}",
                        external_id=device.external_id,
                        error=e,
                    ),
                    LoggerType.PLUGINS,
                )

    def _sync_sensors(self, device: DeviceDTO, status: Dict[str, Any]) -> None:
        specs = build_sensors(status)
        existing = {
            (sensor.capability, sensor.identifier): sensor
            for sensor in (device.sensors or [])
            if sensor.capability
        }

        for spec in specs:
            key = (spec.capability, spec.identifier)
            old = existing.get(key)
            old_signature = self._sensor_signature(old) if old else None
            new_signature = spec.schema_signature()
            force_update = old is None or old_signature != new_signature
            sensor_id = old.id if old else None

            if force_update:
                try:
                    created = self.client.upsert_sensor(
                        device.id,
                        spec.to_upsert_payload(),
                    )
                except Exception as e:
                    Logger.debug(
                        _(
                            "Tasmota upsert_sensor failed (dev={external_id}, "
                            "cap={capability}): {error}",
                            external_id=device.external_id,
                            capability=spec.capability,
                            error=e,
                        ),
                        LoggerType.PLUGINS,
                    )
                    continue
                if not created:
                    continue
                sensor_id = created.get("id")
            if sensor_id is None:
                continue

            value_key = (device.id, spec.capability, spec.identifier)
            with self._lock:
                last_value = self._last_values.get(value_key, _MISSING)
            if not force_update and last_value is not _MISSING and last_value == spec.value:
                continue
            try:
                self.client.update_sensor_value(sensor_id, spec.value)
                with self._lock:
                    self._last_values[value_key] = spec.value
            except Exception as e:
                Logger.debug(
                    _(
                        "Tasmota update_sensor_value failed "
                        "(dev={external_id}, cap={capability}): {error}",
                        external_id=device.external_id,
                        capability=spec.capability,
                        error=e,
                    ),
                    LoggerType.PLUGINS,
                )

    # ========== Вспомогательное ==========

    def _username(self) -> str:
        return (self.config.web_username or "admin").strip() or "admin"

    def _password(self) -> Optional[str]:
        password = self.config.web_password
        return password or None

    def _client(self, ip: str, port: int) -> TasmotaClient:
        return TasmotaClient(
            host=ip,
            port=port,
            username=self._username(),
            password=self._password(),
            timeout=float(self.config.request_timeout),
        )

    def _safe_status(self, ip: str, port: int) -> Optional[Dict[str, Any]]:
        try:
            status = self._client(ip, port).status()
        except TasmotaError as e:
            Logger.debug(
                _(
                    "Tasmota status failed (ip={ip}:{port}): {error}",
                    ip=ip,
                    port=port,
                    error=e,
                ),
                LoggerType.PLUGINS,
            )
            return None
        return status if looks_like_tasmota(status) else None

    @staticmethod
    def _status_belongs_to(status: Optional[Dict[str, Any]], external_id: str) -> bool:
        if not status:
            return False
        mac = normalize_mac(extract_identity(status).get("mac"))
        return not mac or mac == normalize_mac(external_id)

    def _rediscover(
            self,
            external_id: str,
            force: bool = False,
    ) -> Optional[Tuple[str, int]]:
        external_mac = normalize_mac(external_id)
        now = time.monotonic()
        with self._lock:
            next_at = self._next_rediscovery.get(external_mac, 0.0)
            if not force and now < next_at:
                return None
            self._next_rediscovery[external_mac] = now + 300.0

        try:
            results = self.scan_devices()
        except Exception as e:
            Logger.warn(
                _(
                    "Tasmota rediscovery failed (dev={external_id}): {error}",
                    external_id=external_id,
                    error=e,
                ),
                LoggerType.PLUGINS,
            )
            return None
        for item in results:
            if normalize_mac(item.external_id) == external_mac:
                return item.ip, int(item.port or 80)
        return None

    def _mark_online(self, device: DeviceDTO) -> None:
        external_id = device.external_id
        self._failures.pop(external_id, None)
        if device.online is not True:
            try:
                self.client.set_online(external_id)
            except Exception as e:
                Logger.debug(
                    _(
                        "Tasmota set_online failed (dev={external_id}): {error}",
                        external_id=external_id,
                        error=e,
                    ),
                    LoggerType.PLUGINS,
                )

    def _note_failure(self, device: DeviceDTO) -> None:
        external_id = device.external_id
        attempts = self._failures.get(external_id, 0) + 1
        self._failures[external_id] = attempts
        if attempts < max(1, int(self.config.offline_after)):
            Logger.debug(
                _(
                    "Tasmota poll failed (dev={external_id}, attempts={attempts})",
                    external_id=external_id,
                    attempts=attempts,
                ),
                LoggerType.PLUGINS,
            )
            return
        if device.online is not False:
            try:
                self.client.set_offline(external_id)
            except Exception as e:
                Logger.debug(
                    _(
                        "Tasmota set_offline failed (dev={external_id}): {error}",
                        external_id=external_id,
                        error=e,
                    ),
                    LoggerType.PLUGINS,
                )
        Logger.debug(
            _(
                "Tasmota offline (dev={external_id}, attempts={attempts})",
                external_id=external_id,
                attempts=attempts,
            ),
            LoggerType.PLUGINS,
        )

    @staticmethod
    def _sensor_type(value: Any) -> Optional[DeviceSensorTypeEnum]:
        if isinstance(value, DeviceSensorTypeEnum):
            return value
        if value is None:
            return None
        try:
            return DeviceSensorTypeEnum(value)
        except ValueError:
            return None

    @classmethod
    def _sensor_signature(cls, sensor: SensorDTO) -> Tuple[Any, ...]:
        return (
            sensor.type.value if isinstance(sensor.type, DeviceSensorTypeEnum) else sensor.type,
            sensor.name,
            sensor.unit,
            sensor.role,
            sensor.icon,
            sensor.options or {},
            bool(sensor.active),
        )
