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
"""Плагин интеграции Tuya.

Реализует только абстрактные методы BasePlugin:
  * scan_devices()      - регистрация через универсальный роут /plugins/{id}/scan
  * execute()           - фоновые потоки опроса зарегистрированных устройств
  * set_sensor_value()  - отправка команд на устройство (локально или через облако)
  * locate()            - поиск устройства в локальной сети и обновление ip

Устройства в локальной сети сообщают о себе UDP-броадкастами, поэтому
постоянный UDP-слушатель (TuyaUdpDiscovery) работает всегда: ловит броадкаст
(присутствие, смену ip, текущие значения датчиков), логирует его и обновляет
meta устройства. Облако используется для:
  * сканирования (список устройств);
  * провижининга (local_key/ip/версия + getdps/functions -> SensorEntity + dpid);
  * запасного опроса значений (cloud status);
  * команд, если локальная сеть недоступна.

Значения опрашиваются так:
  * сетевые устройства (розетки/лампы) - раз в poll_interval сначала по LAN
    (status()), при неудаче - запасной опрос облака (не чаще раза в
    battery_poll_interval); облако при этом даёт только значения - его ответ
    это кэш последнего состояния, а не признак жизни;
  * батарейные (датчики TH/TRV) - спят и не держат LAN-соединений, поэтому
    опрашиваются только через облако раз в battery_poll_interval;
  * при включённом instant_events монитор LAN (tinytuya.Monitor) держит
    постоянное соединение для мгновенных событий (событие/подключение = жизнь).

Online/offline НЕ выставляется облаком: его ведут локальные источники.
Сетевые: online - LAN успех / UDP-броадкаст / событие или подключение монитора,
offline - если _MAINS_OFFLINE_ATTEMPTS попыток подряд не удалось поднять
локальную связь (никаких окон). Батарейные: online по данным облака,
offline - без поступления данных более _OFFLINE_DATA_TIMEOUT (сутки), счёт
от первого касания устройства.
"""

import ipaddress
import json
import threading
import time
from datetime import datetime
from typing import Any, Dict, Iterator, List, Optional, Tuple

import tinytuya
from pydantic import Field

from umni_plugin_sdk import (
    BasePlugin,
    BasePluginConfig,
    DeviceDTO,
    DeviceScanDTO,
    Logger,
    LoggerType,
    SensorDTO,
    _,
)
from .classes.tuya_cloud_client import TuyaCloudClient
from .classes.tuya_local_device import (
    TuyaLocalDevice,
    TuyaLocalError,
)
from .classes.tuya_synchronizer import TuyaSynchronizer
from .models.tuya_mappings import (
    DENY_DP_CODES,
    DENY_DP_PREFIXES,
)
from .classes.tuya_udp_discovery import TuyaUdpDiscovery
from .classes.tuya_values import (
    colour_hsv_with_brightness,
    decode_value,
    encode_value,
    is_brightness_sensor,
    is_colour_sensor,
    is_colour_temp_sensor,
)


class TuyaCredentialsError(RuntimeError):
    """Ключи API Tuya не настроены или не расшифровываются."""


class TuyaPluginConfig(BasePluginConfig):
    region: str = Field(
        'eu'
    )
    key: str = Field(
        None,
        json_schema_extra={
            "sensitive": True,
            "sensitive_type": "token"
        }
    )
    secret: str = Field(
        None,
        json_schema_extra={
            "sensitive": True,
            "sensitive_type": "token"
        }
    )
    poll_interval: int = Field(60)
    sync_interval: int = Field(300)
    scan_timeout: int = Field(
        15,
        ge=1,
        le=30,
    )
    include_children: bool = Field(True)
    battery_poll_interval: int = Field(
        300,
        ge=60,
        le=3600
    )
    instant_events: bool = Field(True)

    def __init__(self, **data):
        super().__init__(**data)
        self.model_fields['region'].description = (
            TuyaPlugin.translate('Region')
        )

        self.model_fields['key'].description = (
            TuyaPlugin.translate('API key')
        )

        self.model_fields['secret'].description = (
            TuyaPlugin.translate('API secret')
        )

        self.model_fields['poll_interval'].description = (
            TuyaPlugin.translate('Poll interval (seconds)')
        )

        self.model_fields['sync_interval'].description = (
            TuyaPlugin.translate('Sensors sync interval (seconds)')
        )

        self.model_fields['scan_timeout'].description = (
            TuyaPlugin.translate('LAN scan timeout (seconds)')
        )

        self.model_fields['include_children'].description = (
            TuyaPlugin.translate('Include child devices in scan')
        )

        self.model_fields['battery_poll_interval'].description = (
            TuyaPlugin.translate('Battery cloud poll interval (seconds)')
        )

        self.model_fields['instant_events'].description = (
            TuyaPlugin.translate('Instant events (LAN event monitor)')
        )


class TuyaPlugin(BasePlugin):
    """Плагин интеграции устройств Tuya через облако."""

    config_class = TuyaPluginConfig
    plugin_name = "tuya"

    # Капабилити сенсоров, по которым устройство считается батарейным.
    _BATTERY_SENSOR_CAPS = {
        "battery_percentage",
        "battery_state",
        "va_battery",
    }
    # Категории Tuya, которые работают от батареек и засыпают.
    _BATTERY_CATEGORIES = {
        "wk", "wkf", "wsdcg",  # беспроводные датчики температуры/влажности
        "trv",  # термоголовка
        "pir",  # датчик движения
        "mcs",  # датчик открытия/закрытия
        "wgb",  # беспроводная кнопка
        "hps",  # датчик присутствия (батарейный вариант)
    }

    # Повторные обрывы монитора после подключения, после которых устройство
    # выгружается из монитора (с последующей длительной паузой).
    _MONITOR_MAX_FAILURES = 20
    # Длинная пауза после исчерпания попыток, сек.
    _MONITOR_BACKOFF = 300.0
    # Пауза перед переподключением после простого обрыва, сек.
    _MONITOR_RECONNECT_BACKOFF = 15.0
    # Короткая пауза перед повторной попыткой прикрепления монитора, сек.
    _MONITOR_RETRY_AFTER_CONNECT_FAIL = 30.0
    # Watchdog: если монитор не получал ни одного on_status/on_connect
    # столько секунд — соединение считается мёртвым (half-open) и дропается.
    _MONITOR_WATCHDOG_TIMEOUT = 60.0

    # Сетевые: сколько неудачных попыток подряд поднять локальную связь
    # (LAN/монитор) нужно, чтобы увести устройство в offline сразу (без окна).
    # Попытки продолжаются по кругу, счётчик сбрасывает любая активность.
    _MAINS_OFFLINE_ATTEMPTS = 3
    # Окно без поступления данных (облако), после которого батарейные и прочие
    # устройства уходят в offline, сек.
    _OFFLINE_DATA_TIMEOUT = 86400.0

    def __init__(self, config=None, client=None):
        super().__init__(config=config, client=client)
        self._cloud: Optional[TuyaCloudClient] = None
        self._stop_event = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None
        self._sync_thread: Optional[threading.Thread] = None
        self._monitor_thread: Optional[threading.Thread] = None
        # постоянный UDP-слушатель локальной сети (присутствие и смена ip)
        self._udp_discovery: Optional[TuyaUdpDiscovery] = None
        # последний успешный запасной опрос облака (для троттлинга)
        self._last_cloud_attempt: Dict[str, float] = {}
        # устройства с уже проведённым провижинингом в этом процессе
        self._provisioned_ids: set = set()
        # LAN-монитор событий (tinytuya.Monitor) и его состояние
        self._monitor = None
        self._monitor_devices: Dict[str, Tuple[tinytuya.Device, Any]] = {}
        self._monitor_failures: Dict[str, int] = {}
        self._monitor_next_attempt: Dict[str, float] = {}
        # watchdog: последнее on_status/on_connect по каждому устройству
        self._monitor_last_event: Dict[str, float] = {}
        # разовый DEBUG-дамп ключей первого UDP-пакета
        self._udp_keys_dumped = False
        # последний признак жизни устройства (LAN/UDP/монитор/данные облака),
        # по которым свипер _enforce_status_timers ведёт online/offline
        self._last_activity: Dict[str, float] = {}
        # подряд неудачные попытки поднять локальную связь с сетевым
        # устройством (LAN/монитор); N подряд -> offline (_note_mains_failure)
        self._mains_offline_failures: Dict[str, int] = {}
        # момент первого касания батарейного устройства: с него отсчитывается
        # суточное окно offline, даже если данные так ни разу и не пришли
        self._battery_since: Dict[str, float] = {}

    # ========== Регистрация устройств (универсальный роут /scan) ==========

    def scan_devices(self) -> List[DeviceScanDTO]:
        """Сканирование устройств аккаунта Tuya.

        Вызывается из POST /plugins/{id}/scan. Регистрация выбранного
        устройства выполняется штатным роутом POST /plugins/{id}/devices.

        Raises:
            TuyaCredentialsError: ключи не настроены/не расшифровываются.
            RuntimeError: ошибка авторизации или сети (причина в сообщении).
        """
        try:
            cloud = self._get_cloud()
        except TuyaCredentialsError as e:
            Logger.warn(str(e), LoggerType.PLUGINS)
            raise

        ok, message, devices = cloud.ping()
        if not ok:
            raise RuntimeError(f"Tuya connection failed: {message}")

        result = []
        for device, parent_id in self._iter_devices(devices):
            result.append(self._to_scan_model(device, parent_id))

        Logger.info(f"Tuya scanned {len(result)} devices", LoggerType.PLUGINS)
        return result

    # ========== Фоновые потоки (execute) ==========

    def execute(self, data: Dict[str, Any] = None) -> Any:
        """Запускает фоновые потоки опроса зарегистрированных устройств."""
        try:
            self._get_cloud()
        except TuyaCredentialsError as e:
            Logger.warn(str(e), LoggerType.PLUGINS)
            return {"status": "not_configured"}

        self._start_workers()
        return {"status": "running"}

    def on_stop(self):
        """Остановка потоков и освобождение ресурсов."""
        self._stop_workers()
        self._cloud = None
        super().on_stop()

    def on_config_update(self, new_config: Dict[str, Any]):
        """Перечитывает конфигурацию и пересоздаёт клиент облака."""
        super().on_config_update(new_config)
        self._cloud = None

        # Пользователь мог добавить ключи уже после запуска
        if self.is_running:
            try:
                self._get_cloud()
                self._start_workers()
            except TuyaCredentialsError:
                self._stop_workers()

    # ========== Управление устройством ==========

    def set_sensor_value(
            self,
            sensor: SensorDTO,
            value: Any
    ) -> bool:
        """Отправить команду на устройство.

        Значение конвертируется из "человеческого" вида (проценты, °C, #RRGGBB)
        в raw-формат протокола через encode_value(). Для цветовых сенсоров
        дополнительно включается режим work_mode='colour', иначе лампа не
        применит цвет.

        Для сенсора яркости на устройстве с уже заданным цветом команда
        уходит пакетом: текущий цвет пересобирается с новой яркостью (V в HSV)
        и слается как есть - иначе лампа переключится в white-режим (тёплый
        стандартный свет) и применит цвет со старой яркостью. В colour-режиме
        яркость живёт в V канала colour_data_v2 (как в SmartLife), поэтому
        bright_value_v2 не трогаем. Если лампа сейчас в white-режиме, шлём
        только яркость и не выдёргиваем её в цвет.

        Сначала пробуем локальную сеть (быстрее и без обращения к облаку),
        при неудаче - фолбэк на облако.
        """
        if not sensor or not sensor.device or not sensor.device.external_id:
            return False

        device = self.client.get_device_by_external_id(sensor.device.external_id)
        if device is None:
            return False

        try:
            encoded = encode_value(sensor, value)
        except (TypeError, ValueError) as e:
            Logger.debug(
                f"Tuya encode failed ({sensor.capability}): {e}",
                LoggerType.PLUGINS,
            )
            return False

        colour = is_colour_sensor(sensor)
        colour_temp = is_colour_temp_sensor(sensor)
        preserve = None
        cloud_commands = {}
        if colour:
            cloud_commands[sensor.capability] = encoded
            cloud_commands["work_mode"] = "colour"
        elif colour_temp:
            # CCT применяется только в white-режиме
            if self._has_work_mode(device):
                cloud_commands["work_mode"] = "white"
            cloud_commands[sensor.capability] = encoded
        elif is_brightness_sensor(sensor):
            preserve = self._colour_preservation(device)
            if preserve is not None and self._is_white_mode(device):
                preserve = None
            if preserve is not None:
                # В colour-режиме яркость живёт в V канала colour_data_v2
                # (как в SmartLife), bright_value_v2 не трогаем.
                cloud_commands[preserve[0]] = colour_hsv_with_brightness(
                    preserve[1], value)
            else:
                cloud_commands[sensor.capability] = encoded
        else:
            cloud_commands[sensor.capability] = encoded

        local = self._get_local_device(device)
        if local is not None:
            sent = False
            try:
                if colour:
                    sent = local.set_value(sensor.capability, encoded)
                    if sent:
                        sent = local.set_value("work_mode", "colour")
                elif colour_temp:
                    if self._has_work_mode(device):
                        sent = local.set_value("work_mode", "white")
                        if sent:
                            sent = local.set_value(
                                sensor.capability, encoded)
                    else:
                        sent = local.set_value(sensor.capability, encoded)
                elif preserve is not None:
                    colour_hsv = colour_hsv_with_brightness(
                        preserve[1], value)
                    sent = local.set_value(preserve[0], colour_hsv)
                else:
                    sent = local.set_value(sensor.capability, encoded)
            except TuyaLocalError as e:
                sent = False
                Logger.debug(
                    f"Tuya local set failed ({device.external_id}): {e}",
                    LoggerType.PLUGINS,
                )
            if sent:
                self._commit_value(sensor, encoded)
                return True

        try:
            ok = self._get_cloud().send_command(
                device_id=device.external_id,
                commands=cloud_commands,
            )
        except Exception as e:
            Logger.err(f"Tuya set_sensor_value error: {e}", LoggerType.PLUGINS)
            return False

        if ok:
            self._commit_value(sensor, encoded)
        return ok

    @staticmethod
    def _colour_preservation(device: DeviceDTO):
        """Текущий цвет устройства в raw-виде (HSV) для сохранения при смене яркости.

        Возвращает (capability, encoded_hsv) первого цветового сенсора с заданным
        значением либо None - тогда яркость шлём как есть.
        """
        for s in device.sensors or []:
            if not is_colour_sensor(s) or not s.value:
                continue
            try:
                return s.capability, encode_value(s, s.value)
            except (TypeError, ValueError):
                continue
        return None

    @staticmethod
    def _is_white_mode(device: DeviceDTO) -> bool:
        """Лампа сейчас в white-режиме (тёплый/холодный белый)?

        Если work_mode сенсор устройства сообщает 'white', не выдёргиваем
        лампу в цветовой режим при смене яркости. Неизвестно - False.
        """
        for s in device.sensors or []:
            code = s.capability or ""
            if code not in ("work_mode", "mode"):
                continue
            return str(s.value or "").strip().lower() == "white"
        return False

    @staticmethod
    def _has_work_mode(device: DeviceDTO) -> bool:
        """Есть ли у устройства сенсор режима работы (work_mode/mode).

        Добавлять work_mode в команду можно только если устройство его
        реально поддерживает - иначе облако отклонит всю пачку команд.
        """
        return any(
            (s.capability or "") in ("work_mode", "mode")
            for s in device.sensors or []
        )

    def _commit_value(
            self,
            sensor: SensorDTO,
            encoded: Any,
    ) -> None:
        """Оптимистично обновляет значение сенсора в БД после успешной команды."""
        try:
            self.client.update_sensor_value(
                sensor.id,
                decode_value(sensor, encoded),
            )
        except Exception as e:
            Logger.debug(
                f"Tuya value commit failed ({sensor.capability}): {e}",
                LoggerType.PLUGINS,
            )

    def locate(self, external_id: str) -> bool:
        """Найти устройство в локальной сети и обновить meta (ip, версия).

        Ждёт броадкаст устройства в кэше постоянного UDP-слушателя (до
        scan_timeout сек), обновляет meta и проверяет локальную доступность.
        """
        device = self.client.get_device_by_external_id(external_id)
        if device is None:
            return False

        listener = self._udp_discovery
        item = None
        if listener is not None and listener.is_alive():
            deadline = time.monotonic() + float(self.config.scan_timeout)
            while time.monotonic() < deadline and not self._stop_event.is_set():
                item = listener.snapshot().get(external_id)
                if item:
                    break
                self._stop_event.wait(0.5)

        if item:
            self._update_device_meta(device, None, item)

        device = self.client.get_device_by_external_id(external_id)
        local = self._get_local_device(device)
        if local is None:
            return False

        try:
            return bool(local.status())
        except TuyaLocalError as e:
            Logger.debug(f"Tuya locate failed ({external_id}): {e}", LoggerType.PLUGINS)
            return False

    # ========== Внутренние методы ==========

    def _get_cloud(self) -> TuyaCloudClient:
        """Ленивое создание клиента облака с расшифровкой ключей."""
        if self._cloud is not None:
            return self._cloud

        key = self.config.key
        secret = self.config.secret

        if not key or not secret:
            raise TuyaCredentialsError(
                "Tuya plugin: API key or secret is not configured"
            )

        self._cloud = TuyaCloudClient(
            region=self.config.region,
            key=key,
            secret=secret,
        )
        return self._cloud

    def _iter_devices(
            self,
            devices: List[Dict[str, Any]],
    ) -> Iterator[Tuple[Dict[str, Any], Optional[str]]]:
        """Итератор по устройствам (включая child) с родительским id."""
        for device in devices:
            yield device, None
            if self.config.include_children:
                for child in device.get("sub") or []:
                    yield child, device.get("id")

    def _to_scan_model(
            self,
            device: Dict[str, Any],
            parent_id: Optional[str],
    ) -> DeviceScanDTO:
        """Формирует DeviceScanModel из ответа Tuya Cloud."""
        device_id = device.get("id")
        return DeviceScanDTO(
            external_id=device_id,
            name=device.get("name") or device_id,
            type=device.get("category"),
            extra={
                "uid": device.get("uid"),
                "category": device.get("category"),
                "product_name": device.get("product_name"),
                "product_id": device.get("product_id"),
                "online": device.get("online"),
                "parent_id": parent_id,
                "public_ip": device.get("ip"),
            },
        )

    # ========== Фоновые потоки ==========

    def _start_workers(self):
        """Запускает потоки опроса и синхронизации (идемпотентно)."""
        if self._stop_event is None:
            self._stop_event = threading.Event()
        self._stop_event.clear()

        if not self._poll_thread or not self._poll_thread.is_alive():
            self._poll_thread = threading.Thread(
                target=self._poll_worker,
                daemon=True,
                name=f"TuyaPoll-{self.name}",
            )
            self._poll_thread.start()

        if not self._sync_thread or not self._sync_thread.is_alive():
            self._sync_thread = threading.Thread(
                target=self._sync_worker,
                daemon=True,
                name=f"TuyaSync-{self.name}",
            )
            self._sync_thread.start()

        if self.config.instant_events:
            if not self._monitor_thread or not self._monitor_thread.is_alive():
                self._monitor_thread = threading.Thread(
                    target=self._event_monitor_worker,
                    daemon=True,
                    name=f"TuyaMonitor-{self.name}",
                )
                self._monitor_thread.start()

        self._ensure_udp_discovery()

        Logger.debug(
            f"Tuya workers started (poll: {self.config.poll_interval}s, "
            f"sync: {self.config.sync_interval}s, "
            f"battery cloud: {self.config.battery_poll_interval}s, "
            f"event monitor: {'on' if self.config.instant_events else 'off'}, "
            f"UDP listener: on)",
            LoggerType.PLUGINS,
        )

    def _stop_workers(self):
        """Останавливает потоки опроса, синхронизации, мониторинга и UDP."""
        if self._stop_event:
            self._stop_event.set()

        for thread in (self._poll_thread, self._sync_thread,
                       self._monitor_thread):
            if thread and thread.is_alive():
                thread.join(timeout=5)

        if self._udp_discovery is not None:
            self._udp_discovery.stop()
            self._udp_discovery = None

        Logger.debug("Tuya workers stopped", LoggerType.PLUGINS)

    def _ensure_udp_discovery(self) -> None:
        """Запускает постоянный UDP-слушатель локальной сети (идемпотентно).

        Слушатель держит UDP 6666/6667/7000 всё время и ловит броадкасты
        устройств (присутствие, смена ip, значения датчиков) в реальном
        времени.
        """
        if self._udp_discovery is not None and self._udp_discovery.is_alive():
            return
        if getattr(tinytuya.AESCipher, "CRYPTOLIB_HAS_GCM", False):
            Logger.debug(
                "Tuya UDP discovery: AES-GCM активен, v3.5 discovery работает",
                LoggerType.PLUGINS,
            )
        else:
            Logger.warn(
                "Tuya UDP discovery: криптолиба без AES-GCM, v3.5-устройства "
                "не будут найдены (установите pycryptodome в окружение плагина)",
                LoggerType.PLUGINS,
            )
        self._udp_discovery = TuyaUdpDiscovery(
            on_device=self._on_udp_broadcast,
        )
        self._udp_discovery.start()
        Logger.debug("Tuya UDP discovery listener started", LoggerType.PLUGINS)

    def _poll_worker(self):
        """Поток периодического LAN-опроса сетевых устройств."""
        last_stats_at = 0.0
        while not self._stop_event.is_set():
            try:
                self._poll_devices()
            except Exception as e:
                Logger.err(f"Tuya poll error: {e}", LoggerType.PLUGINS)
            if self._udp_discovery is not None:
                now = time.monotonic()
                if now - last_stats_at >= 60.0:
                    Logger.debug(
                        f"Tuya UDP discovery stats: {self._udp_discovery.stats()}",
                        LoggerType.PLUGINS,
                    )
                    last_stats_at = now
            self._stop_event.wait(self.config.poll_interval)
        Logger.debug("Tuya poll worker stopped", LoggerType.PLUGINS)

    def _sync_worker(self):
        """Поток периодического провижининга устройств из облака."""
        while not self._stop_event.is_set():
            try:
                self._sync_devices()
            except Exception as e:
                Logger.err(f"Tuya sync error: {e}", LoggerType.PLUGINS)
            self._stop_event.wait(self.config.sync_interval)
        Logger.debug("Tuya sync worker stopped", LoggerType.PLUGINS)

    # ========== LAN-монитор событий (tinytuya.Monitor) ==========

    def _event_monitor_worker(self):
        """Поток монитора событий (tinytuya.Monitor).

        Монитор держит постоянные TCP-соединения к сетевым устройствам и
        только ловит события: on_status обновляет значения сенсоров, статусы
        online/offline НЕ трогает («есть коннект - есть событие, нет коннекта -
        ждём»). Реактор крутим сами через poll(), а не start(): add()/remove()
        в tinytuya.Monitor должны вызываться из потока, который водит селектор.

        Переподключение делаем сами: обрыв -> выгружаем устройство из монитора
        и повторяем прикрепление через короткую паузу (RECONNECT_BACKOFF);
        после исчерпания попыток - длинная пауза (BACKOFF), пока не надоест.
        """
        monitor = tinytuya.Monitor(
            on_status=self._monitor_on_status,
            on_connect=self._monitor_on_connect,
            on_disconnect=self._monitor_on_disconnect,
            heartbeat_interval=12,
        )
        self._monitor = monitor
        last_refresh = 0.0
        while not self._stop_event.is_set():
            try:
                now = time.monotonic()
                if now - last_refresh >= 30.0:
                    self._refresh_monitor()
                    last_refresh = now
                monitor.poll(timeout=1.0)
            except Exception as e:
                Logger.err(f"Tuya monitor error: {e}", LoggerType.PLUGINS)
                if "RPC connection closed" in str(e):
                    break
                self._stop_event.wait(0.5)
        monitor.stop()
        self._monitor = None
        Logger.debug("Tuya event monitor stopped", LoggerType.PLUGINS)

    def _refresh_monitor(self) -> None:
        """Прикрепляет к монитору новые устройства и выгружает лишние.

        Устройство мониторится, если у него есть полные локальные данные
        (local_key/ip/версия) и оно не батарейное. При неудачном подключении
        (например, 905/908 из-за SmartLife) устройство не трогаем 5 минут.
        Устройства с протухшим watchdog (нет on_status/on_connect дольше
        _MONITOR_WATCHDOG_TIMEOUT) считаются мёртвыми и выгружаются.
        """
        if self._monitor is None:
            return
        devices = self._get_registered_devices()
        now = time.monotonic()
        attached = dict(self._monitor_devices)

        for device in devices:
            if self._stop_event.is_set():
                return
            ext_id = device.external_id

            if self._is_battery_device(device):
                continue

            if ext_id in attached:
                current, _handle = attached[ext_id]
                target = self._own_monitor_device(device)
                if target is None or target.address != current.address:
                    # ip сменился или локальных данных больше нет - переподключаем
                    self._drop_monitor_device(current)
                else:
                    # монитор держит соединение — проверяем watchdog:
                    # если не было ни одного on_status/on_connect дольше
                    # _MONITOR_WATCHDOG_TIMEOUT — соединение мёртвое (half-open)
                    last_event = self._monitor_last_event.get(ext_id, 0.0)
                    if now - last_event > self._MONITOR_WATCHDOG_TIMEOUT:
                        self._drop_monitor_device(current)
                        self._note_mains_failure(ext_id, "monitor")
                        self._monitor_next_attempt[ext_id] = (
                                now + self._MONITOR_RECONNECT_BACKOFF)
                        Logger.debug(
                            f"Tuya monitor stale (dev={ext_id}): "
                            f"no events for {now - last_event:.0f}s",
                            LoggerType.PLUGINS,
                        )
                continue

            if now < self._monitor_next_attempt.get(ext_id, 0.0):
                continue

            if self._monitor_failures.get(ext_id, 0) >= self._MONITOR_MAX_FAILURES:
                # устройство то подключается, то рвётся - даём ему отдохнуть
                self._monitor_next_attempt[ext_id] = now + self._MONITOR_BACKOFF
                self._monitor_failures[ext_id] = 0
                Logger.debug(
                    f"Tuya monitor unloaded (dev={ext_id}): too many disconnects",
                    LoggerType.PLUGINS,
                )
                continue

            target = self._own_monitor_device(device)
            if target is None:
                continue

            handle = self._monitor.add(target)
            if isinstance(handle, str) or handle is False:
                self._monitor_next_attempt[ext_id] = (
                        now + self._MONITOR_RETRY_AFTER_CONNECT_FAIL)
                self._note_mains_failure(ext_id, "monitor")
                Logger.debug(
                    f"Tuya monitor attach failed (dev={ext_id}): {handle}",
                    LoggerType.PLUGINS,
                )
                continue

            self._monitor_devices[ext_id] = (target, handle)
            Logger.info(
                f"Tuya monitor attached (dev={ext_id}, ip={target.address}, "
                f"v={target.version})",
                LoggerType.PLUGINS,
            )

    def _own_monitor_device(self, device: DeviceDTO):
        """tinytuya.Device (persist) для монитора из meta устройства, или None."""
        meta = device.meta or {}
        local_key_enc = meta.get("local_key")
        local_ip = meta.get("local_ip")
        protocol_version = meta.get("protocol_version")
        if not local_key_enc or not local_ip or not protocol_version:
            return None

        local_key = self.client.decrypt(local_key_enc)
        if not local_key:
            return None

        return tinytuya.Device(
            dev_id=device.external_id,
            address=local_ip,
            local_key=local_key,
            version=protocol_version,
            persist=True,
        )

    def _drop_monitor_device(self, current: tinytuya.Device) -> None:
        """Выгружает устройство из монитора и закрывает его сокет."""
        if self._monitor is not None:
            self._monitor.remove(current)
        self._monitor_devices.pop(current.id, None)
        self._monitor_last_event.pop(current.id, None)
        Logger.debug(f"Tuya monitor detached (dev={current.id})", LoggerType.PLUGINS)

    def _is_monitored(self, external_id: str) -> bool:
        """Соединение устройства держит монитор (LAN-опрос ему противопоказан)."""
        return external_id in self._monitor_devices

    def _monitor_on_connect(self, device, error) -> None:
        """Монитор подключился к устройству: сбрасываем обрывы, фиксируем жизнь."""
        if error:
            Logger.debug(
                f"Tuya monitor connect failed (dev={device.id}): {error}",
                LoggerType.PLUGINS,
            )
            return
        self._monitor_failures[device.id] = 0
        self._monitor_last_event[device.id] = time.monotonic()
        self._note_activity(device.id)
        Logger.debug(f"Tuya monitor connected (dev={device.id})", LoggerType.PLUGINS)

    def _monitor_on_disconnect(self, device, error) -> None:
        """Монитор потерял устройство - выгружаем и переподключаемся сами."""
        failures = self._monitor_failures.get(device.id, 0) + 1
        self._monitor_failures[device.id] = failures
        if failures <= 3:
            Logger.debug(
                f"Tuya monitor lost (dev={device.id}): {error}",
                LoggerType.PLUGINS,
            )
        else:
            Logger.warn(
                f"Tuya monitor lost (dev={device.id}, attempts={failures}): {error}",
                LoggerType.PLUGINS,
            )

        # remove() здесь безопасен: колбэк вызывается из потока, который
        # водит селектор (наш poll()). После обрыва устройство снова
        # прикрепится через _refresh_monitor после паузы.
        self._drop_monitor_device(device)
        self._note_mains_failure(device.id, "monitor")
        backoff = (
            self._MONITOR_BACKOFF
            if failures >= self._MONITOR_MAX_FAILURES
            else self._MONITOR_RECONNECT_BACKOFF
        )
        self._monitor_next_attempt[device.id] = time.monotonic() + backoff

    def _monitor_on_status(self, device, result) -> None:
        """Событие от монитора: значения + признак жизни.

        Событие пришло по живому соединению - это локальная активность, по
        которой свипер держит устройство online. Статусы облако не трогает.
        """
        self._monitor_last_event[device.id] = time.monotonic()
        dev_model = self.client.get_device_by_external_id(device.id)
        if dev_model is None:
            return

        dps = (result or {}).get("dps")
        if not isinstance(dps, dict) or not dps:
            return

        status = self._dps_to_status(dev_model, dps)
        if not status:
            return

        self._note_activity(device.id)
        try:
            TuyaSynchronizer(self._cloud, dev_model, self.client).sync_values(status)
            Logger.debug(
                f"Tuya monitor event (dev={device.id}, codes={len(status)}): {status}",
                LoggerType.PLUGINS,
            )
        except Exception as e:
            Logger.debug(
                f"Tuya monitor event sync failed (dev={device.id}): {e}",
                LoggerType.PLUGINS,
            )

    def _poll_devices(self):
        """Обновляет значения и ведёт online/offline из локальной активности.

        Статус устройства НЕ флипается облаком: его ответы - только значения
        (кэш последнего состояния на серверах Tuya), а не признак жизни.

          * сетевые (питание от сети): online - LAN успех, UDP-броадкаст,
            событие/подключение монитора; offline - _MAINS_OFFLINE_ATTEMPTS
            неудачных попыток подряд поднять локальную связь
            (_note_mains_failure), без окон;
          * батарейные: online по данным облака, offline - после
            _OFFLINE_DATA_TIMEOUT без поступления данных (счёт от первого
            касания, _enforce_status_timers).
        """
        devices = self._get_registered_devices()

        for device in devices:
            if self._stop_event.is_set():
                return

            if self._is_battery_device(device):
                self._poll_battery_device(device)
            else:
                self._poll_mains_device(device)

        self._enforce_status_timers(devices)

    def _poll_battery_device(self, device: DeviceDTO) -> None:
        """Опрос батарейного устройства через облако (раз в battery_poll_interval).

        Значения берём из get_status (облако отдаёт кэш последнего состояния).
        Признак жизни - не факт ответа этого кэша, а облачная доступность
        устройства (is_online/getconnectstatus): мёртвый датчик облако всё
        равно числит в списках, а вот online у него False.
        """
        ext_id = device.external_id
        # первое касание = рождение батарейки: суточное окно offline пойдёт
        # отсюда, даже если данных так и не будет (см. _enforce_status_timers)
        self._battery_since.setdefault(ext_id, time.monotonic())
        if not self._cloud_status_due(ext_id):
            return
        self._last_cloud_attempt[ext_id] = time.monotonic()

        status = self._fetch_cloud_status(device)
        if status:
            self._sync_values(device, status)
            Logger.debug(
                f"Tuya battery cloud status ok (dev={ext_id}, codes={len(status)})",
                LoggerType.PLUGINS,
            )
        else:
            Logger.debug(
                f"Tuya battery cloud status failed (dev={ext_id}, "
                f"type={device.type!r}): no data",
                LoggerType.PLUGINS,
            )

        # Признак жизни батарейного - облачная доступность, а не «ответил».
        # Не продлеваем активность, если онлайн недоступен/неизвестен
        # (сутки-правило свипера удержит старый статус, а не флопнет online).
        if self._cloud_device_online(device):
            self._last_activity[ext_id] = time.monotonic()
            Logger.debug(f"Tuya battery cloud online (dev={ext_id})", LoggerType.PLUGINS)
        else:
            Logger.debug(f"Tuya battery cloud offline (dev={ext_id})", LoggerType.PLUGINS)

    def _cloud_device_online(self, device: DeviceDTO) -> bool:
        """Облачная доступность устройства (getconnectstatus), False при любом сбое."""
        try:
            return self._get_cloud().is_online(device.external_id)
        except Exception as e:
            Logger.debug(
                f"Tuya battery online check failed ({device.external_id}): {e}",
                LoggerType.PLUGINS,
            )
            return False

    def _poll_mains_device(self, device: DeviceDTO) -> None:
        """Опрос сетевого устройства: LAN - основной источник и признак жизни.

        Устройства с активным монитором (instant_events) не опрашиваются по
        LAN: их TCP-соединение держит монитор (у Tuya одно соединение на
        устройство), значения приходят событиями, а запасной опрос облака
        даёт только значения.

        Статус: online по локальной активности (LAN/UDP/монитор), offline -
        _MAINS_OFFLINE_ATTEMPTS неудачных попыток подряд (LAN/монитор).
        Облачный фолбэк статус НЕ трогает: его ответ - это кэш последнего
        состояния, а не liveness.
        """
        ext_id = device.external_id
        monitored = self._is_monitored(ext_id)

        if not monitored:
            local = self._get_local_device(device)
            if local is None:
                # нет локальных данных - устройство могло сменить ip
                self._refresh_device_lan(device)
            else:
                try:
                    status = local.status()
                except TuyaLocalError as e:
                    Logger.debug(
                        f"Tuya local status error ({ext_id}): {e} "
                        f"(type={device.type!r})",
                        LoggerType.PLUGINS,
                    )
                    # устройство могло сменить ip - перечитываем кэш слушателя
                    self._refresh_device_lan(device)
                    self._note_mains_failure(ext_id, "lan")
                    status = None

                if status:
                    self._mark_online(device, status, source="LAN")
                    Logger.debug(
                        f"Tuya LAN status ok (dev={ext_id}, codes={len(status)})",
                        LoggerType.PLUGINS,
                    )
                    return

        # LAN недоступен (или соединение держит монитор) - запасной опрос облака.
        # Ограничен battery_poll_interval, чтобы не молотить облако каждый цикл.
        if not self._cloud_status_due(ext_id):
            return
        self._last_cloud_attempt[ext_id] = time.monotonic()

        status = self._fetch_cloud_status(device)
        if status:
            # Облако здесь - только источник значений (последнее известное
            # состояние), а НЕ признак жизни: «есть в облаке» не значит «в сети».
            # Статус не трогаем ни в одну сторону.
            self._sync_values(device, status)
            Logger.debug(
                f"Tuya cloud status ok (dev={ext_id}, codes={len(status)}): values only",
                LoggerType.PLUGINS,
            )
        else:
            Logger.debug(
                f"Tuya cloud status failed (dev={ext_id}, type={device.type!r}): no data",
                LoggerType.PLUGINS,
            )

    def _cloud_status_due(self, external_id: str) -> bool:
        """Пора ли делать запасной опрос облака для устройства."""
        interval = self.config.battery_poll_interval
        last = self._last_cloud_attempt.get(external_id, 0.0)
        return time.monotonic() - last >= interval

    def _fetch_cloud_status(self, device: DeviceDTO) -> Dict[str, Any]:
        """Статус устройства из облака: {code: value} или {} при провале."""
        try:
            status = self._get_cloud().get_status(device.external_id)
        except Exception as e:
            Logger.debug(
                f"Tuya cloud status error ({device.external_id}): {e}",
                LoggerType.PLUGINS,
            )
            return {}
        return status or {}

    def _mark_online(self, device, status, source):
        """Локальный признак жизни (LAN/монитор/UDP): online + значения."""
        self._note_activity(device.external_id)
        self._sync_values(device, status)
        Logger.debug(
            f"Tuya {source} (dev={device.external_id}, codes={len(status)}): online",
            LoggerType.PLUGINS,
        )

    def _note_activity(self, external_id: str) -> None:
        """Признак жизни устройства: таймер активности + online.

        Вызывается из локальных источников (LAN, UDP-броадкаст, событие или
        подключение монитора). Заодно сбрасывает счётчик неудачных попыток
        сетевого устройства: любая активность - устройство живо.
        """
        self._mains_offline_failures.pop(external_id, None)
        self._last_activity[external_id] = time.monotonic()
        self.client.set_online(external_id)

    def _note_mains_failure(self, external_id: str, source: str) -> None:
        """Сетевое устройство не ответило на локальную попытку (lan/monitor).

        Считаем неудачные попытки поднять локальную связь подряд; после
        _MAINS_OFFLINE_ATTEMPTS подряд - offline сразу, без окна. Попытки
        продолжаются по кругу, счётчик сбросит любая активность
        (_note_activity: LAN успех, UDP-броадкаст, событие/подключение монитора).
        """
        attempts = self._mains_offline_failures.get(external_id, 0) + 1
        self._mains_offline_failures[external_id] = attempts
        if attempts < self._MAINS_OFFLINE_ATTEMPTS:
            Logger.debug(
                f"Tuya {source} fail (dev={external_id}, attempts={attempts})",
                LoggerType.PLUGINS,
            )
            return
        self._mains_offline_failures[external_id] = 0
        self.client.set_offline(external_id)
        Logger.debug(
            f"Tuya {source} offline (dev={external_id}, attempts={attempts})",
            LoggerType.PLUGINS,
        )

    def _sync_values(self, device: DeviceDTO, status: Dict[str, Any]) -> None:
        """Применяет значения сенсоров устройства (с перехватом ошибок)."""
        try:
            TuyaSynchronizer(self._get_cloud(), device, self.client).sync_values(status)
        except Exception as e:
            Logger.debug(
                f"Tuya values sync failed ({device.external_id}): {e}",
                LoggerType.PLUGINS,
            )

    def _enforce_status_timers(self, devices) -> None:
        """Батарейным: offline после _OFFLINE_DATA_TIMEOUT без поступления данных.

        Сетевым окно не нужно: их offline ведёт счётчик неудачных попыток
        поднять локальную связь (_note_mains_failure), online - любая локальная
        активность (_note_activity: LAN/UDP/монитор). Облако статусы не трогает.

        Батарейное устройство считаем живым с первого касания (_battery_since):
        именно с него отсчитывается суточное окно, даже если данные так и не
        пришли (мёртвая батарейка уходит в offline через сутки, а не висит
        вечно «не виденной»). Online при этом ставим только по свежим данным.
        """
        now = time.monotonic()
        for device in devices:
            if not self._is_battery_device(device):
                continue
            ext_id = device.external_id
            since = self._battery_since.get(ext_id)
            last = self._last_activity.get(ext_id)
            if since is None and last is None:
                continue
            active_since = since if since is not None else last
            if last is not None and now - last <= self._OFFLINE_DATA_TIMEOUT:
                self.client.set_online(ext_id)
            elif now - active_since > self._OFFLINE_DATA_TIMEOUT:
                self.client.set_offline(ext_id)
                Logger.debug(
                    f"Tuya battery offline (dev={ext_id}, no data for "
                    f"{(now - active_since) / 3600.0:.1f} h > 24 h)",
                    LoggerType.PLUGINS,
                )

    def _refresh_device_lan(self, device: DeviceDTO) -> None:
        """Обновляет meta устройства (ip/версия) из кэша UDP-слушателя.

        Вызывается при неудачном LAN-опросe: устройство могло сменить ip,
        и слушатель уже увидел его новый броадкаст. При изменении ip/версии
        обновляем meta и сетевой интерфейс.
        """
        listener = self._udp_discovery
        if listener is None or not listener.is_alive():
            return
        item = listener.snapshot().get(device.external_id)
        if item and self._udp_info_changed(device, item):
            self._update_device_meta(device, None, dict(item))

    def _sync_devices(self):
        """Провижининг устройств из облака: meta (local_key/ip/версия) + сенсоры.

        Облако здесь нужно только чтобы дать устройству локальные данные и
        создать сенсоры (виджет). Статусы online/offline НЕ трогаем - их ведёт
        свипер _enforce_status_timers по локальной активности (LAN/UDP/монитор)
        и свежести данных. При ошибке облака просто пропускаем проход, ничего
        не меняя.

        Провиженится устройство один раз за процесс: сенсоры есть и local_key в
        meta есть - облако больше не опрашиваем (см. _needs_provisioning).
        """
        devices = self._get_registered_devices()
        pending = [d for d in devices if self._needs_provisioning(d)]
        if not pending:
            return

        try:
            cloud = self._get_cloud()
        except TuyaCredentialsError as e:
            Logger.warn(str(e), LoggerType.PLUGINS)
            return

        ok, message, cloud_items = cloud.ping()
        if not ok:
            Logger.debug(f"Tuya devices refresh failed: {message}", LoggerType.PLUGINS)
            return

        info_map = {
            item.get("id"): item
            for item in (cloud_items or [])
            if item.get("id")
        }

        lan_map = {}
        if self._udp_discovery is not None and self._udp_discovery.is_alive():
            lan_map = self._udp_discovery.snapshot()

        for device in pending:
            if self._stop_event.is_set():
                return

            item = info_map.get(device.external_id)
            self._update_device_meta(
                device, item, lan_map.get(device.external_id))

            try:
                sensors = TuyaSynchronizer(cloud, device, self.client).sync_sensors()
                # widget_type = infer_widget_name(sensors) if sensors else None
                # if widget_type != device.widget_type:
                #    self.repository.update_device_widget_type(device.id, widget_type)
            except Exception as e:
                Logger.debug(
                    f"Tuya sensors sync error ({device.external_id}): {e}",
                    LoggerType.PLUGINS,
                )
                continue  # сенсоры не созданы - повторим в следующем цикле

            self._provisioned_ids.add(device.external_id)

        Logger.debug(f"Tuya provisioning done ({len(pending)} devices)", LoggerType.PLUGINS)

    def _needs_provisioning(self, device: DeviceDTO) -> bool:
        """Устройству ещё нужен облачный провижининг (meta + сенсоры).

        Не нужно, если в этом процессе уже провиженили, либо у устройства уже
        есть сенсоры и local_key в meta (например, после перезапуска).
        """
        if device.external_id in self._provisioned_ids:
            return False
        meta = device.meta or {}
        return not device.sensors or not meta.get("local_key")

    def _on_udp_broadcast(self, gw_id: str, info: Dict[str, Any]) -> None:
        """Колбэк постоянного UDP-слушателя.

        Броадкаст значит, что устройство в сети (батарейные просыпаются, у
        ламп меняется ip): фиксируем активность (_note_activity, по ней
        свипер держит устройство online) и обновляем meta при фактическом
        изменении ip/версии. Если броадкаст несёт значения датчиков (dps) -
        применяем их локально (см. _apply_udp_dps). dps может прийти строкой
        JSON - нормализуем в словарь.
        """
        if not self._udp_keys_dumped and isinstance(info, dict) and info:
            self._udp_keys_dumped = True
            Logger.debug(
                f"Tuya UDP payload keys (dev={gw_id}): {sorted(info.keys())}",
                LoggerType.PLUGINS,
            )

        dps = info.get("dps")
        if isinstance(dps, str):
            try:
                info["dps"] = json.loads(dps)
                dps = info["dps"]
            except (TypeError, ValueError) as e:
                Logger.debug(
                    f"Tuya UDP bad dps payload (dev={gw_id}): {e}",
                    LoggerType.PLUGINS,
                )
                info["dps"] = None
                dps = None

        dps_count = len(dps) if isinstance(dps, dict) else 0
        Logger.debug(
            f"Tuya UDP broadcast (dev={gw_id}, ip={info.get('ip')}, "
            f"v={info.get('version')}, dps={dps_count})",
            LoggerType.PLUGINS,
        )
        # броадкаст = устройство в сети: фиксируем активность (online проставит
        # событие, свипер и/или этот колбэк - таймер активности)
        self._note_activity(gw_id)

        device = self.client.get_device_by_external_id(gw_id)
        if device is None:
            return

        if isinstance(dps, dict) and dps:
            self._apply_udp_dps(device, dps)

        if not info.get("ip"):
            return
        if not self._udp_info_changed(device, info):
            return
        self._update_device_meta(
            device,
            None,
            {"ip": info["ip"], "version": info.get("version")},
        )
        Logger.info(
            f"Tuya UDP update {gw_id}: ip={info['ip']} v={info.get('version')}",
            LoggerType.PLUGINS,
        )

    @staticmethod
    def _udp_info_changed(
            device: DeviceDTO,
            info: Dict[str, Any],
    ) -> bool:
        """Изменились ли локальные ip/версия относительно сохранённых в meta."""
        meta = device.meta or {}
        if info.get("ip") and info["ip"] != meta.get("local_ip"):
            return True
        version = info.get("version")
        if version:
            try:
                if float(version) != float(meta.get("protocol_version") or 0):
                    return True
            except (TypeError, ValueError):
                pass
        return False

    def _apply_udp_dps(
            self,
            device: DeviceDTO,
            dps: Dict[str, Any],
    ) -> None:
        """Применяет значения датчиков из UDP-броадкаста (локально, без облака).

        Броадкаст пробудившегося батарейного устройства несёт dps в виде
        dpid -> value (как в локальном протоколе). Коды сенсоров устройства
        не совпадают с dpids, поэтому переводим через options.dpid сенсоров,
        собранные в sync_sensors. Нечисловые ключи считаем уже кодами DP.
        Значения, для которых нет сенсора, пропускаем.
        """
        status = self._dps_to_status(device, dps)
        if not status:
            return
        try:
            # sync_values работает только с сенсорами и значением, облако
            # не запрашивает - это чисто локальная операция.
            TuyaSynchronizer(self._cloud, device, self.client).sync_values(status)
            Logger.debug(
                f"Tuya UDP dps applied ({device.external_id}): {status}",
                LoggerType.PLUGINS,
            )
        except Exception as e:
            Logger.debug(
                f"Tuya UDP dps sync failed ({device.external_id}): {e}",
                LoggerType.PLUGINS,
            )

    @staticmethod
    def _dps_to_status(
            device: DeviceDTO,
            dps: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Переводит dps (dpid -> value) в {code -> value} через options.dpid.

        Ключи, не являющиеся числами, считаем уже кодами DP. Значения без
        сенсора пропускаем.
        """
        status: Dict[str, Any] = {}
        dpid_to_code: Dict[int, str] = {}
        for sensor in device.sensors or []:
            code = sensor.capability
            dpid = (sensor.options or {}).get("dpid")
            if code and dpid is not None:
                dpid_to_code[int(dpid)] = code
        for key, value in dps.items():
            if str(key).isdigit():
                code = dpid_to_code.get(int(key))
                if code is None:
                    continue
            else:
                code = key
            status[code] = value
        return status

    def _is_battery_device(self, device: DeviceDTO) -> bool:
        """Устройство питается от батареек и засыпает (не опрашиваем).

        Батарейные сенсоры шлют данные короткими UDP-броадкастами при
        пробуждении и не держат TCP-соединение постоянно, поэтому LAN-опрос
        для них бесполезен.
        """
        for sensor in device.sensors or []:
            if (sensor.capability or "") in self._BATTERY_SENSOR_CAPS:
                return True
        category = device.type or ""
        return category.lower() in self._BATTERY_CATEGORIES

    def _update_device_meta(
            self,
            device: DeviceDTO,
            cloud_item: Optional[Dict[str, Any]],
            lan_item: Optional[Dict[str, Any]],
    ) -> None:
        """Обновляет meta устройства для локального управления.

        meta = {
          "local_key": <Fernet-encrypted>,
          "local_ip": "192.168.1.50",
          "protocol_version": 3.3,
        }
        """
        meta = dict(device.meta or {})

        if cloud_item:
            local_key = cloud_item.get("local_key")
            if local_key:
                existing = meta.get("local_key")
                if not existing or self.client.decrypt(existing) != local_key:
                    meta["local_key"] = self.client.encrypt(local_key)
            cloud_ip = cloud_item.get("ip") or cloud_item.get("last_ip")
            if (
                    cloud_ip
                    and self._is_private_ip(cloud_ip)
                    and not meta.get("local_ip")
            ):
                meta["local_ip"] = cloud_ip

        if lan_item:
            if lan_item.get("ip"):
                meta["local_ip"] = lan_item.get("ip")
            version = lan_item.get("version")
            if version:
                try:
                    meta["protocol_version"] = float(version)
                except (TypeError, ValueError):
                    pass

        if meta != dict(device.meta or {}):
            self.client.update_device_meta(device.id, meta)

        if meta.get("local_ip"):
            self._save_network_interface(device, meta["local_ip"])

    def _save_network_interface(self, device: DeviceDTO, ip: str) -> None:
        """Сохраняет локальный IP устройства в таблицу device_network_interfaces.

        Для Tuya MAC-адрес не доступен, поэтому в роли уникального ключа
        используем external_id устройства. Маска/шлюз устройствам неизвестны
        (они берутся с DHCP роутера), оставляем пустыми.
        """
        try:
            self.client.save_network_interface(
                device_id=device.id,
                name="wifi",
                mac=device.external_id,
                ip=ip,
                mask="",
                gw="",
            )
        except Exception as e:
            Logger.debug(
                f"Tuya network interface save failed ({device.external_id}): {e}",
                LoggerType.PLUGINS,
            )

    @staticmethod
    def _is_private_ip(ip: str) -> bool:
        """Приватный ли адрес (RFC1918: 10/8, 172.16/12, 192.168/16)."""
        try:
            parsed = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return parsed.is_private and not parsed.is_link_local

    def _get_local_device(
            self,
            device: DeviceDTO,
    ) -> Optional[TuyaLocalDevice]:
        """Строит TuyaLocalDevice из meta устройства и опций его сенсоров.

        Возвращает None, если нет полных локальных данных (local_key + ip +
        версия протокола) или ключ не расшифровывается. Каждый вызов создаёт
        новый разовый клиент (без постоянных соединений).
        """
        meta = device.meta or {}
        local_key_enc = meta.get("local_key")
        local_ip = meta.get("local_ip")
        protocol_version = meta.get("protocol_version")
        if not local_key_enc or not local_ip or not protocol_version:
            return None

        local_key = self.client.decrypt(local_key_enc)
        if not local_key:
            return None

        dpid_map: Dict[str, int] = {}
        for sensor in device.sensors or []:
            code = sensor.capability
            dpid = (sensor.options or {}).get("dpid")
            if code and dpid is not None:
                dpid_map[code] = int(dpid)

        return TuyaLocalDevice(
            external_id=device.external_id,
            local_key=local_key,
            local_ip=local_ip,
            protocol_version=protocol_version,
            dpid_map=dpid_map,
        )

    def _get_registered_devices(self) -> List[DeviceDTO]:
        """Зарегистрированные в системе устройства этого плагина."""
        return self.client.get_plugin_devices() or []

    def cleanup_sensors(self) -> Dict[str, Any]:
        """Удаляет из БД мусорные сенсоры, созданные до введения денлиста.

        DP из DENY_DP_CODES / DENY_DP_PREFIXES больше не создаются при
        синхронизации, но старые уже лежат в базе. Разовый запуск через
        POST /plugins/{id}/sensors/cleanup.
        """
        devices = self._get_registered_devices()
        removed = 0
        for device in devices or []:
            removed += self.client.remove_sensors(
                device.id,
                capabilities=list(DENY_DP_CODES),
                prefixes=list(DENY_DP_PREFIXES),
            )
        Logger.info(f"Tuya cleanup: removed {removed} junk sensors", LoggerType.PLUGINS)
        return {"removed": removed}
