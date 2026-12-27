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
"""Плагин TP-Link Omada для UMNI Ecosystem.

Интеграция через Omada Open API (Organization Level): сканирование устройств
и клиентов контроллера, опрос показателей AP/радио/клиентов, команды locate
и reboot.
"""

import re
import threading
import time
from enum import Enum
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
from .classes.omada_client import (
    API_KEY_MODE,
    CLIENT_CREDENTIALS_MODE,
    OmadaClient,
    OmadaConfigError,
    OmadaError,
    describe_omada_error,
)
from .classes.omada_mapper import (
    CONTROL_CAPABILITY,
    REMOVABLE_PREFIXES,
    SensorSpec,
    build_client_sensors,
    build_device_sensors,
    client_external_id,
    client_mac_from_external_id,
    client_site_from_external_id,
    is_ap_type,
    is_client_external_id,
    is_device_online,
    is_supported_type,
    is_transitional_status,
    normalize_mac,
    scan_name,
    summarize_clients,
)

_MISSING = object()


class OmadaAuthMode(str, Enum):
    CLIENT_CREDENTIALS = CLIENT_CREDENTIALS_MODE
    API_KEY = API_KEY_MODE


class OmadaPluginConfig(BasePluginConfig):
    base_url: str = Field(
        "",
        title=_("Controller URL"),
        description=_(
            "Omada Open API address from Credential details, e.g. "
            "https://192.168.1.10:8043 or https://euw1-omada-northbound.tplinkcloud.com"
        ),
    )
    omadac_id: str = Field(
        "",
        title=_("Omada ID"),
        description=_("Omada ID shown in the Credential details"),
    )
    auth_mode: OmadaAuthMode = Field(
        OmadaAuthMode.CLIENT_CREDENTIALS,
        title=_("Authentication mode"),
        description=_(
            "Client Credentials (Controller 6.3+) or API Key (Controller 6.4+)"
        ),
    )
    client_id: str = Field(
        "",
        title=_("Client ID"),
        description=_("Client ID for Client Credentials mode"),
    )
    client_secret: Optional[str] = Field(
        None,
        title=_("Client Secret"),
        description=_("Client Secret for Client Credentials mode"),
        json_schema_extra={"sensitive": True, "sensitive_type": "token"},
    )
    api_key: Optional[str] = Field(
        None,
        title=_("API Key"),
        description=_("Static API Key (AK-...) for Controller 6.4+"),
        json_schema_extra={"sensitive": True, "sensitive_type": "token"},
    )
    verify_tls: bool = Field(
        False,
        title=_("Verify TLS certificate"),
        description=_(
            "Enable for trusted certificates; disable for local controllers "
            "with self-signed certificates"
        ),
    )
    sites: str = Field(
        "",
        title=_("Sites filter"),
        description=_(
            "Comma-separated site IDs or names to monitor; empty means all sites"
        ),
    )
    poll_interval: int = Field(
        60,
        ge=10,
        le=3600,
        title=_("Poll interval (seconds)"),
        description=_("How often to read device status and sensor values"),
    )
    detail_poll_interval: int = Field(
        300,
        ge=0,
        le=86400,
        title=_("AP details interval (seconds)"),
        description=_(
            "How often to read AP overview and radio details; 0 disables detail polling"
        ),
    )
    include_clients: bool = Field(
        False,
        title=_("Include clients"),
        description=_(
            "Scan and poll Wi-Fi clients as devices and add client signal stats to APs"
        ),
    )
    locate_seconds: int = Field(
        30,
        ge=5,
        le=600,
        title=_("Locate duration (seconds)"),
        description=_("How long to keep device locate blinking before auto-off"),
    )
    missing_after: int = Field(
        3,
        ge=1,
        le=20,
        title=_("Polls before offline"),
        description=_("Consecutive missing polls before marking a device offline"),
    )
    request_timeout: float = Field(
        10.0,
        ge=1.0,
        le=120.0,
        title=_("HTTP timeout (seconds)"),
        description=_("Timeout for a single Omada API request"),
    )


class OmadaPlugin(BasePlugin):
    """Плагин TP-Link Omada: скан, опрос сенсоров, locate и reboot."""

    config_class = OmadaPluginConfig
    plugin_name = "omada"

    def __init__(self, config=None, client=None):
        super().__init__(config=config, client=client)
        self._stop_event = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None
        self._state_lock = threading.RLock()
        self._locate_lock = threading.RLock()
        self._omada_client: Optional[OmadaClient] = None
        self._client_sig: Optional[Tuple[Any, ...]] = None

        self._last_values: Dict[Tuple[int, str, str], Any] = {}
        self._failures: Dict[str, int] = {}
        self._busy_until: Dict[str, float] = {}
        self._ifaces_saved: Dict[int, Tuple[Any, ...]] = {}

        self._sites_cache: List[Dict[str, Any]] = []
        self._sites_cache_at: float = 0.0
        self._detail_cache: Dict[str, Dict[str, Any]] = {}
        self._detail_last: Dict[str, float] = {}

        self._locate_on: Dict[str, bool] = {}
        self._locate_timers: Dict[str, threading.Timer] = {}
        self._last_poll_error: Tuple[str, str, float] = ("", "", 0.0)
        self._missing_logged: set = set()

    # ========== Жизненный цикл ==========

    def execute(self, data: Dict[str, Any] = None) -> Any:
        """Запускает фоновый поток опроса Omada."""
        self._stop_event.clear()
        if not self._poll_thread or not self._poll_thread.is_alive():
            self._poll_thread = threading.Thread(
                target=self._poll_worker,
                daemon=True,
                name=f"OmadaPoll-{self.name}",
            )
            self._poll_thread.start()
        return {"status": "running"}

    def on_stop(self):
        self._stop_event.set()
        self._cancel_all_locate_timers()
        if self._poll_thread and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=5)
        super().on_stop()
        Logger.debug(
            _("Omada plugin {name} stopped", name=self.name),
            LoggerType.PLUGINS,
        )

    def on_config_update(self, new_config: Dict[str, Any]):
        super().on_config_update(new_config)
        self._cancel_all_locate_timers()
        with self._state_lock:
            self._omada_client = None
            self._client_sig = None
            self._last_values.clear()
            self._failures.clear()
            self._busy_until.clear()
            self._ifaces_saved.clear()
            self._sites_cache = []
            self._sites_cache_at = 0.0
            self._detail_cache.clear()
            self._detail_last.clear()
            self._last_poll_error = ("", "", 0.0)
            self._missing_logged.clear()

    # ========== Конфигурация и клиент ==========

    def _auth_mode_value(self) -> str:
        mode = self.config.auth_mode
        if isinstance(mode, Enum):
            return str(mode.value)
        return str(mode or CLIENT_CREDENTIALS_MODE)

    def _client_signature(self) -> Tuple[Any, ...]:
        return (
            str(self.config.base_url or "").strip(),
            str(self.config.omadac_id or "").strip(),
            self._auth_mode_value(),
            str(self.config.client_id or "").strip(),
            str(self.config.client_secret or ""),
            str(self.config.api_key or ""),
            bool(self.config.verify_tls),
            float(self.config.request_timeout),
        )

    def _get_client(self) -> OmadaClient:
        signature = self._client_signature()
        if self._omada_client is not None and self._client_sig == signature:
            return self._omada_client
        client = OmadaClient(
            base_url=self.config.base_url,
            omadac_id=self.config.omadac_id,
            auth_mode=self._auth_mode_value(),
            client_id=self.config.client_id,
            client_secret=self.config.client_secret,
            api_key=self.config.api_key,
            verify_tls=bool(self.config.verify_tls),
            timeout=float(self.config.request_timeout),
        )
        self._omada_client = client
        self._client_sig = signature
        return client

    # ========== Сканирование ==========

    def _allowed_sites(self, sites: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        filter_text = str(self.config.sites or "").strip()
        if not filter_text:
            return sites
        tokens = {
            token.strip().lower()
            for token in re.split(r"[,;\n]+", filter_text)
            if token.strip()
        }
        filtered = []
        for site in sites:
            site_id = str(site.get("siteId") or "").strip().lower()
            name = str(site.get("name") or "").strip().lower()
            if site_id in tokens or name in tokens:
                filtered.append(site)
        if not filtered:
            Logger.warn(
                _("No Omada sites matched the configured site filter"),
                LoggerType.PLUGINS,
            )
        return filtered

    def _device_scan(self, item: Dict[str, Any], site: Dict[str, Any]) -> Optional[DeviceScanDTO]:
        mac = normalize_mac(item.get("mac"))
        if not mac:
            return None
        omada_type = str(item.get("type") or "").strip().lower()
        if not is_supported_type(omada_type):
            return None
        site_id = str(site.get("siteId") or "").strip()
        site_name = str(site.get("name") or "").strip()
        name = scan_name(
            item.get("name")
            or item.get("modelName")
            or item.get("model")
            or omada_type,
            mac,
            fallback=_("Omada device"),
        )
        extra = {
            "site_id": site_id,
            "site_name": site_name,
            "mac": mac,
            "omada_type": omada_type,
            "is_ap": is_ap_type(omada_type),
            "kind": "device",
            "model": item.get("modelName") or item.get("model") or "",
            "firmware": item.get("firmwareVersion") or "",
            "ip": item.get("ip") or "",
            "sn": item.get("sn") or "",
            "tag_name": item.get("tagName") or "",
        }
        return DeviceScanDTO(
            external_id=mac,
            name=name,
            type=omada_type or "device",
            capabilities=["locate", "reboot"],
            ip=item.get("ip") or None,
            extra=extra,
            auth_state="ok",
        )

    def _client_scan(self, item: Dict[str, Any], site: Dict[str, Any]) -> Optional[DeviceScanDTO]:
        if item.get("active") is False:
            return None
        mac = normalize_mac(item.get("mac"))
        if not mac:
            return None
        site_id = str(site.get("siteId") or "").strip()
        site_name = str(site.get("name") or "").strip()
        fallback = _("Wireless client") if item.get("wireless") else _("Wired client")
        name = scan_name(
            item.get("name")
            or item.get("hostName")
            or item.get("vendor")
            or mac,
            mac,
            fallback=fallback,
        )
        external_id = client_external_id(site_id, mac)
        extra = {
            "site_id": site_id,
            "site_name": site_name,
            "mac": mac,
            "omada_type": "client",
            "is_ap": False,
            "kind": "client",
            "wireless": bool(item.get("wireless")),
            "ip": item.get("ip") or "",
            "vendor": item.get("vendor") or "",
            "host_name": item.get("hostName") or "",
            "ssid": item.get("ssid") or "",
            "ap_mac": item.get("apMac") or "",
            "ap_name": item.get("apName") or "",
        }
        return DeviceScanDTO(
            external_id=external_id,
            name=name,
            type="client",
            capabilities=["signal"],
            ip=item.get("ip") or None,
            extra=extra,
            auth_state="ok",
        )

    def scan_devices(self) -> List[DeviceScanDTO]:
        """Сканирование устройств (и опционально клиентов) Omada."""
        try:
            omada = self._get_client()
            sites = self._allowed_sites(omada.get_sites())
            result: List[DeviceScanDTO] = []
            seen = set()
            first_error: Optional[OmadaError] = None
            include_clients = bool(self.config.include_clients)

            for site in sites:
                site_id = str(site.get("siteId") or "").strip()
                if not site_id:
                    continue
                try:
                    devices = omada.get_devices(site_id)
                except OmadaError as error:
                    first_error = first_error or error
                    Logger.warn(
                        _(
                            "Omada scan devices failed (site={site}): {error}",
                            site=site.get("name") or site_id,
                            error=describe_omada_error(error),
                        ),
                        LoggerType.PLUGINS,
                    )
                    continue

                for item in devices:
                    if not isinstance(item, dict):
                        continue
                    dto = self._device_scan(item, site)
                    if dto is None or dto.external_id in seen:
                        continue
                    seen.add(dto.external_id)
                    result.append(dto)

                if include_clients:
                    try:
                        clients = omada.get_clients(site_id)
                    except OmadaError as error:
                        first_error = first_error or error
                        Logger.warn(
                            _(
                                "Omada scan clients failed (site={site}): {error}",
                                site=site.get("name") or site_id,
                                error=describe_omada_error(error),
                            ),
                            LoggerType.PLUGINS,
                        )
                        clients = []
                    for item in clients:
                        if not isinstance(item, dict):
                            continue
                        dto = self._client_scan(item, site)
                        if dto is None or dto.external_id in seen:
                            continue
                        seen.add(dto.external_id)
                        result.append(dto)

            if not result and first_error is not None:
                raise RuntimeError(describe_omada_error(first_error))
            return result
        except OmadaError as error:
            message = describe_omada_error(error)
            Logger.warn(
                _("Omada scan failed: {error}", error=message),
                LoggerType.PLUGINS,
            )
            raise RuntimeError(message) from error

    # ========== Управление ==========

    @staticmethod
    def _is_truthy(value: Any) -> bool:
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "on", "yes")
        return bool(value)

    def _reset_sensor_value(self, sensor: SensorDTO, value: Any = False):
        if sensor is None or sensor.id is None:
            return
        try:
            self.client.update_sensor_value(sensor.id, value)
        except Exception as error:
            Logger.debug(
                _(
                    "Omada sensor reset failed (sensor={sensor_id}): {error}",
                    sensor_id=sensor.id,
                    error=error,
                ),
                LoggerType.PLUGINS,
            )

    def set_sensor_value(self, sensor: SensorDTO, value: Any) -> bool:
        """Команды устройства: writable-сенсор Reboot."""
        if not sensor or not sensor.device or not sensor.device.external_id:
            return False
        if sensor.capability != CONTROL_CAPABILITY:
            return False

        external_id = sensor.device.external_id
        want_reboot = self._is_truthy(value)
        if not want_reboot:
            self._reset_sensor_value(sensor, False)
            return True

        device = (
                self.client.get_device_by_external_id(external_id)
                or sensor.device
        )
        meta = dict(device.meta or {})
        if meta.get("kind") == "client" or is_client_external_id(external_id):
            return False
        site_id = str(meta.get("site_id") or "").strip()
        if not site_id:
            Logger.warn(
                _(
                    "Omada reboot skipped (dev={external_id}): site is unknown",
                    external_id=external_id,
                ),
                LoggerType.PLUGINS,
            )
            self._reset_sensor_value(sensor, False)
            return False

        try:
            omada = self._get_client()
            omada.reboot_device(site_id, normalize_mac(external_id))
        except OmadaError as error:
            Logger.warn(
                _(
                    "Omada reboot failed (dev={external_id}): {error}",
                    external_id=external_id,
                    error=describe_omada_error(error),
                ),
                LoggerType.PLUGINS,
            )
            self._reset_sensor_value(sensor, False)
            return False

        grace = max(120.0, float(self.config.poll_interval) * 2.0)
        with self._state_lock:
            self._busy_until[external_id] = self._monotonic() + grace
        self._reset_sensor_value(sensor, False)
        Logger.info(
            _("Omada reboot requested (dev={external_id})", external_id=external_id),
            LoggerType.PLUGINS,
        )
        return True

    def locate(self, external_id: str) -> bool:
        """Кнопка Locate: включает мигание и гасит его по таймеру/повторно."""
        external_id = str(external_id or "")
        device = self.client.get_device_by_external_id(external_id)
        if device is None:
            return False
        meta = dict(device.meta or {})
        if meta.get("kind") == "client" or is_client_external_id(external_id):
            return False
        site_id = str(meta.get("site_id") or "").strip()
        if not site_id:
            Logger.warn(
                _(
                    "Omada locate skipped (dev={external_id}): site is unknown",
                    external_id=external_id,
                ),
                LoggerType.PLUGINS,
            )
            return False

        mac = normalize_mac(external_id)
        try:
            omada = self._get_client()
        except OmadaError as error:
            Logger.warn(
                _(
                    "Omada locate failed (dev={external_id}): {error}",
                    external_id=external_id,
                    error=describe_omada_error(error),
                ),
                LoggerType.PLUGINS,
            )
            return False

        with self._locate_lock:
            is_on = bool(self._locate_on.get(external_id))

        if is_on:
            try:
                omada.locate_device(site_id, mac, False)
            except OmadaError as error:
                Logger.warn(
                    _(
                        "Omada locate stop failed (dev={external_id}): {error}",
                        external_id=external_id,
                        error=describe_omada_error(error),
                    ),
                    LoggerType.PLUGINS,
                )
                return False
            with self._locate_lock:
                self._cancel_locate_timer_locked(external_id)
                self._locate_on.pop(external_id, None)
            return True

        try:
            omada.locate_device(site_id, mac, True)
        except OmadaError as error:
            Logger.warn(
                _(
                    "Omada locate failed (dev={external_id}): {error}",
                    external_id=external_id,
                    error=describe_omada_error(error),
                ),
                LoggerType.PLUGINS,
            )
            return False

        with self._locate_lock:
            self._cancel_locate_timer_locked(external_id)
            self._locate_on[external_id] = True
            timer = threading.Timer(
                max(1, int(self.config.locate_seconds)),
                self._auto_stop_locate,
                args=(external_id,),
            )
            timer.daemon = True
            self._locate_timers[external_id] = timer
            timer.start()
        return True

    def _cancel_locate_timer_locked(self, external_id: str):
        timer = self._locate_timers.pop(external_id, None)
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def _cancel_all_locate_timers(self):
        with self._locate_lock:
            for timer in list(self._locate_timers.values()):
                try:
                    timer.cancel()
                except Exception:
                    pass
            self._locate_timers.clear()
            self._locate_on.clear()

    def _auto_stop_locate(self, external_id: str):
        with self._locate_lock:
            was_on = bool(self._locate_on.pop(external_id, False))
            self._locate_timers.pop(external_id, None)
        if not was_on:
            return
        try:
            device = self.client.get_device_by_external_id(external_id)
            if device is None:
                return
            site_id = str(dict(device.meta or {}).get("site_id") or "").strip()
            if not site_id:
                return
            self._get_client().locate_device(
                site_id, normalize_mac(external_id), False
            )
        except Exception as error:
            Logger.debug(
                _(
                    "Omada locate auto-off failed (dev={external_id}): {error}",
                    external_id=external_id,
                    error=error,
                ),
                LoggerType.PLUGINS,
            )

    # ========== Фоновый опрос ==========

    def _poll_worker(self):
        while not self._stop_event.is_set():
            try:
                self._poll_once()
            except Exception as error:
                Logger.err(
                    _("Omada poll error: {error}", error=error),
                    LoggerType.PLUGINS,
                )
            self._stop_event.wait(max(5, int(self.config.poll_interval)))
        Logger.debug(_("Omada poll worker stopped"), LoggerType.PLUGINS)

    @staticmethod
    def _monotonic() -> float:
        return time.monotonic()

    def _get_sites_cached(self, omada: OmadaClient, force: bool = False) -> List[Dict[str, Any]]:
        now = self._monotonic()
        if not force and self._sites_cache and (now - self._sites_cache_at) < 300.0:
            return self._sites_cache
        sites = omada.get_sites()
        self._sites_cache = [s for s in sites if isinstance(s, dict)]
        self._sites_cache_at = now
        return self._sites_cache

    def _log_poll_error(self, error: Exception, key: str = ""):
        message = describe_omada_error(error)
        now = self._monotonic()
        with self._state_lock:
            last_key, last_message, last_at = self._last_poll_error
        if last_key == key and last_message == message and (now - last_at) < 60.0:
            return
        with self._state_lock:
            self._last_poll_error = (key, message, now)
        Logger.warn(
            _("Omada poll failed: {error}", error=message),
            LoggerType.PLUGINS,
        )

    def _log_command_error(self, message: str):
        Logger.warn(message, LoggerType.PLUGINS)

    def _is_busy(self, external_id: str, now: float) -> bool:
        with self._state_lock:
            deadline = self._busy_until.get(external_id)
            if deadline is None:
                return False
            if now >= deadline:
                self._busy_until.pop(external_id, None)
                return False
            return True

    def _poll_once(self):
        devices = self.client.get_plugin_devices() or []
        if not devices:
            return
        try:
            omada = self._get_client()
        except OmadaConfigError as error:
            self._log_poll_error(error, key="config")
            return

        now = self._monotonic()

        allowed_site_ids: Optional[set] = None
        if str(self.config.sites or "").strip():
            try:
                sites = self._get_sites_cached(omada)
                allowed_site_ids = {
                    str(s.get("siteId") or "").strip()
                    for s in self._allowed_sites(sites)
                    if s.get("siteId")
                }
            except OmadaError as error:
                self._log_poll_error(error, key="sites")
                return

        active: List[Tuple[DeviceDTO, Dict[str, Any], bool, str]] = []
        needed_sites: set = set()
        for device in devices:
            external_id = str(device.external_id or "")
            meta = dict(device.meta or {})
            is_client = (
                    meta.get("kind") == "client"
                    or is_client_external_id(external_id)
            )
            site_id = str(meta.get("site_id") or "").strip()
            if not site_id and is_client:
                site_id = client_site_from_external_id(external_id)
            if not site_id:
                Logger.debug(
                    _(
                        "Omada device skipped (dev={external_id}): site is unknown",
                        external_id=external_id,
                    ),
                    LoggerType.PLUGINS,
                )
                continue
            if allowed_site_ids is not None and site_id not in allowed_site_ids:
                continue
            active.append((device, meta, is_client, site_id))
            needed_sites.add(site_id)

        if not active:
            return

        devices_by_site: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for site_id in needed_sites:
            try:
                items = omada.get_devices(site_id)
            except OmadaError as error:
                self._log_poll_error(error, key=f"devices:{site_id}")
                continue
            mapping: Dict[str, Dict[str, Any]] = {}
            for item in items:
                if not isinstance(item, dict):
                    continue
                mac = normalize_mac(item.get("mac"))
                if mac:
                    mapping[mac] = item
            devices_by_site[site_id] = mapping

        if not devices_by_site:
            return

        include_clients = bool(self.config.include_clients)
        client_sites: set = set()
        for device, meta, is_client, site_id in active:
            if site_id not in devices_by_site:
                continue
            if is_client:
                client_sites.add(site_id)
            elif include_clients and (
                    meta.get("is_ap") or is_ap_type(meta.get("omada_type"))
            ):
                client_sites.add(site_id)

        clients_by_site: Dict[str, Dict[str, Any]] = {}
        for site_id in client_sites:
            try:
                items = omada.get_clients(site_id)
            except OmadaError as error:
                self._log_poll_error(error, key=f"clients:{site_id}")
                continue
            users: Dict[str, Dict[str, Any]] = {}
            by_ap: Dict[str, List[Dict[str, Any]]] = {}
            for client in items:
                if not isinstance(client, dict):
                    continue
                client_mac = normalize_mac(client.get("mac"))
                if not client_mac:
                    continue
                users[client_mac] = client
                ap_mac = normalize_mac(client.get("apMac"))
                if ap_mac and client.get("wireless"):
                    by_ap.setdefault(ap_mac, []).append(client)
            clients_by_site[site_id] = {"clients": users, "by_ap": by_ap}

        for device, meta, is_client, site_id in active:
            try:
                if is_client:
                    self._poll_client_device(device, meta, site_id, clients_by_site)
                else:
                    site_devices = devices_by_site.get(site_id)
                    if site_devices is None:
                        continue
                    self._poll_omada_device(
                        device, meta, site_id, site_devices, omada,
                        clients_by_site, now,
                    )
            except Exception as error:
                Logger.err(
                    _(
                        "Omada poll device error (dev={external_id}): {error}",
                        external_id=device.external_id,
                        error=error,
                    ),
                    LoggerType.PLUGINS,
                )

    # ========== Опрос устройств и клиентов ==========

    def _poll_omada_device(
            self,
            device: DeviceDTO,
            meta: Dict[str, Any],
            site_id: str,
            site_devices: Dict[str, Dict[str, Any]],
            omada: OmadaClient,
            clients_by_site: Dict[str, Dict[str, Any]],
            now: float,
    ):
        external_id = str(device.external_id or "")
        mac = normalize_mac(external_id)
        info = site_devices.get(mac)
        if info is None:
            self._note_missing(device)
            return

        self._failures.pop(external_id, None)
        connected = is_device_online(info)
        grace = self._is_busy(external_id, now) or is_transitional_status(info)
        if connected:
            self._mark_online(device)
        elif grace:
            pass
        else:
            self._mark_offline(device)

        omada_type = str(
            info.get("type") or meta.get("omada_type") or ""
        ).strip().lower()
        is_ap = is_ap_type(omada_type) or bool(meta.get("is_ap"))
        updates = {
            "site_id": site_id,
            "mac": mac,
            "omada_type": omada_type,
            "is_ap": is_ap,
            "kind": "device",
            "model": info.get("modelName") or info.get("model") or "",
            "firmware": info.get("firmwareVersion") or "",
            "ip": info.get("ip") or "",
            "sn": info.get("sn") or "",
            "tag_name": info.get("tagName") or "",
            "uplink_device_mac": info.get("uplinkDeviceMac") or "",
            "uplink_device_name": info.get("uplinkDeviceName") or "",
            "uplink_device_port": info.get("uplinkDevicePort") or "",
        }
        meta = self._update_meta(device, updates)

        ip = str(info.get("ip") or "").strip()
        if ip:
            self._save_interface(device, "lan", mac, ip)

        overview = None
        radios = None
        if is_ap:
            cached = self._detail_cache.get(external_id) or {}
            overview = cached.get("overview")
            radios = cached.get("radios")
            detail_interval = max(0, int(self.config.detail_poll_interval or 0))
            last_detail = float(self._detail_last.get(external_id, 0.0))
            if detail_interval > 0 and (last_detail <= 0 or now - last_detail >= detail_interval):
                changed = False
                try:
                    fetched = omada.get_ap_info(site_id, mac)
                    if isinstance(fetched, dict):
                        overview = fetched
                        changed = True
                except OmadaError as error:
                    Logger.debug(
                        _(
                            "Omada AP info failed (dev={external_id}): {error}",
                            external_id=external_id,
                            error=describe_omada_error(error),
                        ),
                        LoggerType.PLUGINS,
                    )
                try:
                    fetched = omada.get_ap_radios(site_id, mac)
                    if isinstance(fetched, dict):
                        radios = fetched
                        changed = True
                except OmadaError as error:
                    Logger.debug(
                        _(
                            "Omada AP radios failed (dev={external_id}): {error}",
                            external_id=external_id,
                            error=describe_omada_error(error),
                        ),
                        LoggerType.PLUGINS,
                    )
                if changed:
                    self._detail_cache[external_id] = {
                        "overview": overview,
                        "radios": radios,
                    }
                    self._detail_last[external_id] = now

        client_stats = None
        if is_ap and bool(self.config.include_clients):
            site_clients = clients_by_site.get(site_id)
            if site_clients is not None:
                client_stats = summarize_clients(
                    site_clients.get("by_ap", {}).get(mac) or []
                )

        specs = build_device_sensors(
            info, meta, overview=overview, radios=radios, client_stats=client_stats
        )
        self._sync_sensors(device, specs)

    def _poll_client_device(
            self,
            device: DeviceDTO,
            meta: Dict[str, Any],
            site_id: str,
            clients_by_site: Dict[str, Dict[str, Any]],
    ):
        external_id = str(device.external_id or "")
        mac = normalize_mac(
            meta.get("mac") or client_mac_from_external_id(external_id)
        )
        site_clients = clients_by_site.get(site_id)
        if site_clients is None:
            # Не удалось получить список клиентов — статус не меняем.
            return
        info = site_clients.get("clients", {}).get(mac)
        if info is None or info.get("active") is False:
            self._note_missing(device)
            return

        self._failures.pop(external_id, None)
        self._mark_online(device)

        updates = {
            "kind": "client",
            "site_id": site_id,
            "mac": mac,
            "omada_type": "client",
            "is_ap": False,
            "ip": info.get("ip") or "",
            "host_name": info.get("hostName") or "",
            "vendor": info.get("vendor") or "",
            "device_type": info.get("deviceType") or "",
            "os_name": info.get("osName") or "",
            "ssid": info.get("ssid") or "",
            "ap_mac": info.get("apMac") or "",
            "ap_name": info.get("apName") or "",
            "wireless": bool(info.get("wireless")),
            "switch_name": info.get("switchName") or "",
        }
        meta = self._update_meta(device, updates)

        ip = str(info.get("ip") or "").strip()
        if ip:
            self._save_interface(
                device,
                "wifi" if info.get("wireless") else "lan",
                mac,
                ip,
            )

        specs = build_client_sensors(info, meta)
        self._sync_sensors(device, specs)

    # ========== Синхронизация сенсоров и метаданных ==========

    def _update_meta(self, device: DeviceDTO, updates: Dict[str, Any]) -> Dict[str, Any]:
        meta = dict(device.meta or {})
        changed = False
        for key, value in updates.items():
            if value is None or value == "":
                continue
            if meta.get(key) != value:
                meta[key] = value
                changed = True
        if changed:
            try:
                self.client.update_device_meta(device.id, meta)
            except Exception as error:
                Logger.debug(
                    _(
                        "Omada meta update failed (dev={external_id}): {error}",
                        external_id=device.external_id,
                        error=error,
                    ),
                    LoggerType.PLUGINS,
                )
            device.meta = meta
        return meta

    def _save_interface(self, device: DeviceDTO, name: str, mac: str, ip: str):
        marker = (name, mac, ip)
        with self._state_lock:
            if self._ifaces_saved.get(device.id) == marker:
                return
        try:
            self.client.save_network_interface(
                device_id=device.id,
                name=name,
                mac=mac,
                ip=ip,
                mask="",
                gw="",
            )
            with self._state_lock:
                self._ifaces_saved[device.id] = marker
        except Exception as error:
            Logger.debug(
                _(
                    "Omada network interface save failed (dev={external_id}): {error}",
                    external_id=device.external_id,
                    error=error,
                ),
                LoggerType.PLUGINS,
            )

    def _sync_sensors(self, device: DeviceDTO, specs: List[SensorSpec]):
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
                        device.id, spec.to_upsert_payload()
                    )
                except Exception as error:
                    Logger.debug(
                        _(
                            "Omada upsert_sensor failed (dev={external_id}, "
                            "cap={capability}): {error}",
                            external_id=device.external_id,
                            capability=spec.capability,
                            error=error,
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
            with self._state_lock:
                last_value = self._last_values.get(value_key, _MISSING)
            if not force_update and last_value is not _MISSING and last_value == spec.value:
                continue
            try:
                self.client.update_sensor_value(sensor_id, spec.value)
                with self._state_lock:
                    self._last_values[value_key] = spec.value
            except Exception as error:
                Logger.debug(
                    _(
                        "Omada update_sensor_value failed (dev={external_id}, "
                        "cap={capability}): {error}",
                        external_id=device.external_id,
                        capability=spec.capability,
                        error=error,
                    ),
                    LoggerType.PLUGINS,
                )

        new_caps = {spec.capability for spec in specs}
        stale = sorted({
            sensor.capability
            for sensor in (device.sensors or [])
            if sensor.capability
            and sensor.capability.startswith(REMOVABLE_PREFIXES)
            and sensor.capability not in new_caps
        })
        if stale:
            try:
                self.client.remove_sensors(device.id, capabilities=stale)
            except Exception as error:
                Logger.debug(
                    _(
                        "Omada remove_sensors failed (dev={external_id}): {error}",
                        external_id=device.external_id,
                        error=error,
                    ),
                    LoggerType.PLUGINS,
                )
                return
            with self._state_lock:
                for key in list(self._last_values.keys()):
                    if key[0] == device.id and key[1] in stale:
                        self._last_values.pop(key, None)

    # ========== Online/offline ==========

    def _note_missing(self, device: DeviceDTO):
        external_id = str(device.external_id or "")
        with self._state_lock:
            attempts = self._failures.get(external_id, 0) + 1
            self._failures[external_id] = attempts
            threshold = max(1, int(self.config.missing_after))
        if attempts < threshold:
            return
        if attempts == threshold:
            Logger.debug(
                _(
                    "Omada device missing (dev={external_id}, attempts={attempts})",
                    external_id=external_id,
                    attempts=attempts,
                ),
                LoggerType.PLUGINS,
            )
        self._mark_offline(device)

    def _mark_online(self, device: DeviceDTO):
        external_id = str(device.external_id or "")
        if device.online is not True:
            try:
                self.client.set_online(external_id)
            except Exception as error:
                Logger.debug(
                    _(
                        "Omada set_online failed (dev={external_id}): {error}",
                        external_id=external_id,
                        error=error,
                    ),
                    LoggerType.PLUGINS,
                )

    def _mark_offline(self, device: DeviceDTO):
        external_id = str(device.external_id or "")
        if device.online is not False:
            try:
                self.client.set_offline(external_id)
            except Exception as error:
                Logger.debug(
                    _(
                        "Omada set_offline failed (dev={external_id}): {error}",
                        external_id=external_id,
                        error=error,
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
