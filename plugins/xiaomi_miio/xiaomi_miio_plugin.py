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
"""Плагин Xiaomi MiIO для UMNI Ecosystem.

Локальное сканирование и управление пылесосами mijia.vacuum.v1/v2 через
python-miio (MIoT/UDP 54321). Токены хранятся только в device.meta
в шифрованном виде.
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
from .classes import xiaomi_discovery
from .classes.xiaomi_mapper import SensorSpec, build_sensors
from .classes.xiaomi_vacuum import (
    DEFAULT_MODEL,
    MIIO_EXCEPTIONS,
    G1FanSpeed,
    describe_info,
    make_vacuum,
    normalize_token,
    validate_and_fetch,
)

_MISSING = object()


class XiaomiMiioPluginConfig(BasePluginConfig):
    poll_interval: int = Field(
        30,
        ge=5,
        le=3600,
        title=_("Poll interval (seconds)"),
        description=_("How often to read the device status"),
    )
    request_timeout: float = Field(
        3.0,
        ge=0.5,
        le=30.0,
        title=_("Request timeout (seconds)"),
        description=_("Timeout for a single local device request"),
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
            "Comma-separated CIDR (e.g. 192.168.89.0/24). Empty — local /24 subnet"
        ),
    )
    scan_workers: int = Field(
        64,
        ge=1,
        le=256,
        title=_("Scan workers"),
        description=_("Number of parallel UDP probes during network scan"),
    )
    scan_timeout: float = Field(
        1.0,
        ge=0.2,
        le=10.0,
        title=_("Scan timeout (seconds)"),
        description=_("UDP probe timeout for a single address during scan"),
    )
    scan_max_hosts: int = Field(
        2048,
        ge=1,
        le=65536,
        title=_("Max hosts per scan"),
        description=_("Protection against scanning too large subnets at once"),
    )


class XiaomiMiioPlugin(BasePlugin):
    """Локальная интеграция Xiaomi MiIO-пылесосов."""

    config_class = XiaomiMiioPluginConfig
    plugin_name = "xiaomi_miio"

    def __init__(self, config=None, client=None):
        super().__init__(config=config, client=client)
        self._stop_event = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()
        self._failures: Dict[str, int] = {}
        self._last_values: Dict[Tuple[int, str, str], Any] = {}
        self._ifaces_saved: Dict[int, Tuple[Any, ...]] = {}
        self._next_rediscovery: Dict[str, float] = {}
        self._pending_tokens: Dict[str, str] = {}
        self._token_warned: set = set()

    # ========== Жизненный цикл ==========

    def execute(self, data: Dict[str, Any] = None) -> Any:
        self._stop_event.clear()
        if not self._poll_thread or not self._poll_thread.is_alive():
            self._poll_thread = threading.Thread(
                target=self._poll_worker,
                daemon=True,
                name=f"XiaomiMiioPoll-{self.name}",
            )
            self._poll_thread.start()
        return {"status": "running"}

    def on_stop(self):
        self._stop_event.set()
        if self._poll_thread and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=5)
        super().on_stop()
        Logger.debug(
            _("Xiaomi MiIO plugin {name} stopped", name=self.name),
            LoggerType.PLUGINS,
        )

    def on_config_update(self, new_config: Dict[str, Any]):
        super().on_config_update(new_config)
        with self._lock:
            self._ifaces_saved.clear()

    # ========== Сканирование и привязка токена ==========

    def scan_devices(self) -> List[DeviceScanDTO]:
        discovered = xiaomi_discovery.discover_devices(
            scan_subnets=self.config.scan_subnets,
            scan_timeout=float(self.config.scan_timeout),
            scan_workers=int(self.config.scan_workers),
            max_hosts=int(self.config.scan_max_hosts),
        )

        used_names = set()
        results: List[DeviceScanDTO] = []
        for item in discovered:
            token = normalize_token(item.token)
            existing = self.client.get_device_by_external_id(item.device_id)
            has_bound_token = bool(existing and (existing.meta or {}).get("token"))
            if token and not has_bound_token:
                with self._lock:
                    self._pending_tokens[item.device_id] = token
            auth_ok = token is not None or has_bound_token

            base_name = item.model or _("Xiaomi {device_id}", device_id=item.device_id)
            name = base_name
            if name in used_names:
                name = f"{base_name} ({item.device_id})"
            used_names.add(name)

            extra: Dict[str, Any] = {
                "ip": item.ip,
                "device_id": item.device_id,
                "auth_required": not auth_ok,
            }
            if item.model:
                extra["model"] = item.model
            results.append(DeviceScanDTO(
                external_id=item.device_id,
                name=name,
                type="xiaomi_miio",
                ip=item.ip,
                title=item.model,
                auth_state="ok" if auth_ok else "required",
                extra=extra,
            ))
        return results

    def bind_token(self, external_id: str, token: str) -> bool:
        """Проверить токен устройства и сохранить его в meta зашифрованным."""
        normalized = normalize_token(token)
        if not normalized:
            raise ValueError(_("Invalid token format"))

        device = self.client.get_device_by_external_id(external_id)
        if device is None:
            raise ValueError(_("Device is not registered"))

        meta = dict(device.meta or {})
        ip = meta.get("ip")
        if not ip:
            found = self._rediscover(external_id, force=True)
            if found and found.ip:
                ip = found.ip
                meta = dict(device.meta or {})
                meta["ip"] = ip
                _merge_scan_extra(meta, found.extra or {})
            else:
                raise ValueError(_("Device IP address is unknown"))

        try:
            _vacuum, info, status = validate_and_fetch(
                ip,
                normalized,
                float(self.config.request_timeout),
            )
        except Exception as e:
            Logger.debug(
                _(
                    "Xiaomi token validation failed (dev={external_id}): {error}",
                    external_id=external_id,
                    error=type(e).__name__,
                ),
                LoggerType.PLUGINS,
            )
            raise ValueError(_("Device did not accept the token")) from e

        encrypted = self.client.encrypt(normalized)
        if not encrypted:
            raise ValueError(_("Failed to store the token"))

        meta["token"] = encrypted
        meta["ip"] = ip
        meta["device_id"] = external_id
        meta["auth_required"] = False
        meta.update(describe_info(info))
        try:
            self.client.update_device_meta(device.id, meta)
            device.meta = meta
        except Exception as e:
            raise ValueError(_("Failed to store the token")) from e

        with self._lock:
            self._pending_tokens.pop(external_id, None)
            self._token_warned.discard(external_id)

        self._mark_online(device)
        self._save_network_interface(device, meta)
        self._sync_sensors(device, status)
        return True

    # ========== Управление ==========

    def set_sensor_value(self, sensor: SensorDTO, value: Any) -> bool:
        if not sensor or not sensor.device or not sensor.device.external_id:
            return False

        external_id = sensor.device.external_id
        device = self.client.get_device_by_external_id(external_id) or sensor.device
        token, meta = self._device_token(device)
        ip = meta.get("ip")
        if not token or not ip:
            return False

        capability = (sensor.capability or "").strip()
        try:
            vacuum = make_vacuum(ip, token, float(self.config.request_timeout))
            if capability == "cleaning":
                flag = _to_bool(value)
                if flag is None:
                    raise ValueError(_("Invalid switch value"))
                if flag:
                    vacuum.start()
                else:
                    vacuum.stop()
            elif capability == "go_home":
                if _to_bool(value):
                    vacuum.home()
                return True
            elif capability == "fan_speed":
                level = _clamp_int(value, 0, 3)
                vacuum.set_fan_speed(G1FanSpeed(level))
            elif capability == "water_level":
                level = _clamp_int(value, 1, 3)
                vacuum.set_property("water_level", level)
            else:
                return False

            status = vacuum.status()
        except Exception as e:
            Logger.debug(
                _(
                    "Xiaomi command failed (dev={external_id}, cap={capability}): {error}",
                    external_id=external_id,
                    capability=capability,
                    error=type(e).__name__,
                ),
                LoggerType.PLUGINS,
            )
            return False

        self._mark_online(device)
        self._sync_sensors(device, status)
        return True

    def locate(self, external_id: str) -> bool:
        device = self.client.get_device_by_external_id(external_id)
        if device is None:
            return False

        token, meta = self._device_token(device)
        ip = meta.get("ip")
        if token and ip:
            try:
                vacuum = make_vacuum(ip, token, float(self.config.request_timeout))
                status = vacuum.status()
                self._mark_online(device)
                self._sync_sensors(device, status)
                return True
            except Exception:
                pass

        found = self._rediscover(external_id, force=True)
        if not found:
            return False
        self._apply_scan_result(device, found)
        token, meta = self._device_token(device)
        ip = meta.get("ip")
        if not token or not ip:
            return True
        try:
            vacuum = make_vacuum(ip, token, float(self.config.request_timeout))
            status = vacuum.status()
            self._mark_online(device)
            self._sync_sensors(device, status)
            return True
        except Exception:
            return False

    def cleanup_sensors(self) -> Dict[str, Any]:
        removed = 0
        for device in self.client.get_plugin_devices() or []:
            if not device.external_id:
                continue
            token, meta = self._device_token(device)
            ip = meta.get("ip")
            if not token or not ip:
                continue
            try:
                status = make_vacuum(ip, token, float(self.config.request_timeout)).status()
            except Exception:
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
                        "Xiaomi cleanup_sensors failed (dev={external_id}): {error}",
                        external_id=device.external_id,
                        error=type(e).__name__,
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
                    _("Xiaomi poll error: {error}", error=e),
                    LoggerType.PLUGINS,
                )
            self._stop_event.wait(max(1, int(self.config.poll_interval)))
        Logger.debug(_("Xiaomi poll worker stopped"), LoggerType.PLUGINS)

    def _poll_devices(self):
        for device in self.client.get_plugin_devices() or []:
            if self._stop_event.is_set():
                return
            try:
                self._poll_device(device)
            except Exception as e:
                Logger.err(
                    _(
                        "Xiaomi poll device error (dev={external_id}): {error}",
                        external_id=device.external_id,
                        error=e,
                    ),
                    LoggerType.PLUGINS,
                )

    def _poll_device(self, device: DeviceDTO):
        external_id = device.external_id
        if not external_id:
            return

        token, meta = self._device_token(device)
        if not token:
            self._warn_token_missing(external_id)
            self._note_failure(device)
            return

        ip = meta.get("ip")
        if not ip:
            found = self._rediscover(external_id)
            if found:
                self._apply_scan_result(device, found)
                token, meta = self._device_token(device)
                ip = meta.get("ip")
        if not ip:
            self._note_failure(device)
            return

        try:
            vacuum = make_vacuum(ip, token, float(self.config.request_timeout))
            status = vacuum.status()
        except Exception as e:
            Logger.debug(
                _(
                    "Xiaomi status failed (dev={external_id}): {error}",
                    external_id=external_id,
                    error=type(e).__name__,
                ),
                LoggerType.PLUGINS,
            )
            self._note_failure(device)
            return

        self._mark_online(device)
        self._maybe_update_info(device, vacuum)
        self._sync_sensors(device, status)

    # ========== Синхронизация ==========

    def _sync_sensors(self, device: DeviceDTO, status: Any) -> None:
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
                            "Xiaomi upsert_sensor failed (dev={external_id}, "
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
                        "Xiaomi update_sensor_value failed (dev={external_id}, "
                        "cap={capability}): {error}",
                        external_id=device.external_id,
                        capability=spec.capability,
                        error=e,
                    ),
                    LoggerType.PLUGINS,
                )

    def _maybe_update_info(self, device: DeviceDTO, vacuum: Any) -> None:
        meta = dict(device.meta or {})
        if meta.get("mac") and meta.get("model"):
            return
        try:
            info = vacuum.info()
        except Exception:
            return
        described = describe_info(info)
        if not described:
            return
        changed = False
        for key, value in described.items():
            if value not in (None, "") and meta.get(key) != value:
                meta[key] = value
                changed = True
        if not changed:
            return
        try:
            self.client.update_device_meta(device.id, meta)
            device.meta = meta
            self._save_network_interface(device, meta)
        except Exception as e:
            Logger.debug(
                _(
                    "Xiaomi meta update failed (dev={external_id}): {error}",
                    external_id=device.external_id,
                    error=type(e).__name__,
                ),
                LoggerType.PLUGINS,
            )

    def _save_network_interface(self, device: DeviceDTO, meta: Dict[str, Any]) -> None:
        mac = meta.get("mac")
        ip = meta.get("ip")
        if not mac or not ip:
            return
        iface = (mac, ip)
        if self._ifaces_saved.get(device.id) == iface:
            return
        try:
            self.client.save_network_interface(
                device_id=device.id,
                name="wifi",
                mac=mac,
                ip=ip,
                mask="",
                gw="",
            )
            self._ifaces_saved[device.id] = iface
        except Exception as e:
            Logger.debug(
                _(
                    "Xiaomi network interface save failed (dev={external_id}): {error}",
                    external_id=device.external_id,
                    error=type(e).__name__,
                ),
                LoggerType.PLUGINS,
            )

    # ========== Токены и поиск ==========

    def _device_token(self, device: DeviceDTO) -> Tuple[Optional[str], Dict[str, Any]]:
        external_id = device.external_id or ""
        meta = dict(device.meta or {})
        encrypted = meta.get("token")
        if encrypted:
            try:
                token = normalize_token(self.client.decrypt(encrypted))
            except Exception:
                token = None
            if token:
                return token, meta

        with self._lock:
            pending = self._pending_tokens.pop(external_id, None)
        if pending:
            token = normalize_token(pending)
            if token:
                try:
                    encrypted = self.client.encrypt(token)
                    if encrypted:
                        meta["token"] = encrypted
                        meta["auth_required"] = False
                        self.client.update_device_meta(device.id, meta)
                        device.meta = meta
                        return token, meta
                except Exception as e:
                    Logger.debug(
                        _(
                            "Xiaomi pending token save failed (dev={external_id}): {error}",
                            external_id=external_id,
                            error=type(e).__name__,
                        ),
                        LoggerType.PLUGINS,
                    )
        return None, meta

    def _warn_token_missing(self, external_id: str) -> None:
        with self._lock:
            if external_id in self._token_warned:
                return
            self._token_warned.add(external_id)
        Logger.warn(
            _("Xiaomi device {external_id}: token is not bound", external_id=external_id),
            LoggerType.PLUGINS,
        )

    def _rediscover(
            self,
            external_id: str,
            force: bool = False,
    ) -> Optional[DeviceScanDTO]:
        now = time.monotonic()
        with self._lock:
            next_at = self._next_rediscovery.get(external_id, 0.0)
            if not force and now < next_at:
                return None
            self._next_rediscovery[external_id] = now + 300.0

        try:
            results = self.scan_devices()
        except Exception as e:
            Logger.warn(
                _(
                    "Xiaomi rediscovery failed (dev={external_id}): {error}",
                    external_id=external_id,
                    error=e,
                ),
                LoggerType.PLUGINS,
            )
            return None
        for item in results:
            if str(item.external_id) == str(external_id):
                return item
        return None

    def _apply_scan_result(self, device: DeviceDTO, dto: DeviceScanDTO) -> None:
        meta = dict(device.meta or {})
        changed = False
        if dto.ip and meta.get("ip") != dto.ip:
            meta["ip"] = dto.ip
            changed = True
        for key, value in (dto.extra or {}).items():
            if key in ("token", "auth_required"):
                continue
            if value not in (None, "") and meta.get(key) != value:
                meta[key] = value
                changed = True
        if changed:
            try:
                self.client.update_device_meta(device.id, meta)
                device.meta = meta
            except Exception as e:
                Logger.debug(
                    _(
                        "Xiaomi meta update failed (dev={external_id}): {error}",
                        external_id=device.external_id,
                        error=type(e).__name__,
                    ),
                    LoggerType.PLUGINS,
                )

    # ========== Онлайн/офлайн ==========

    def _mark_online(self, device: DeviceDTO) -> None:
        external_id = device.external_id
        self._failures.pop(external_id, None)
        if device.online is not True:
            try:
                self.client.set_online(external_id)
            except Exception as e:
                Logger.debug(
                    _(
                        "Xiaomi set_online failed (dev={external_id}): {error}",
                        external_id=external_id,
                        error=type(e).__name__,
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
                    "Xiaomi poll failed (dev={external_id}, attempts={attempts})",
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
                        "Xiaomi set_offline failed (dev={external_id}): {error}",
                        external_id=external_id,
                        error=type(e).__name__,
                    ),
                    LoggerType.PLUGINS,
                )
        Logger.debug(
            _(
                "Xiaomi offline (dev={external_id}, attempts={attempts})",
                external_id=external_id,
                attempts=attempts,
            ),
            LoggerType.PLUGINS,
        )

    # ========== Вспомогательное ==========

    @staticmethod
    def _sensor_signature(sensor: SensorDTO) -> tuple:
        sensor_type = sensor.type
        return (
            sensor_type.value if isinstance(sensor_type, DeviceSensorTypeEnum) else sensor_type,
            sensor.name,
            sensor.unit,
            sensor.role,
            sensor.icon,
            sensor.options or {},
            bool(sensor.active),
        )


def _merge_scan_extra(meta: Dict[str, Any], extra: Dict[str, Any]) -> None:
    for key, value in extra.items():
        if key in ("token", "auth_required"):
            continue
        if value not in (None, ""):
            meta[key] = value


def _to_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "on", "yes"):
            return True
        if text in ("0", "false", "off", "no"):
            return False
    return None


def _clamp_int(value: Any, minimum: int, maximum: int) -> int:
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError) as e:
        raise ValueError(_("Invalid number")) from e
    return max(minimum, min(maximum, number))
