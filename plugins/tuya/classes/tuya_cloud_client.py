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
"""Тонкая обёртка над tinytuya.Cloud.

Скрывает детали работы с облаком Tuya, разбирает ответы API на удобные
структуры и аккуратно логирует ошибки, не роняя вызывающий код.
"""

from typing import Any, Dict, List, Optional, Set, Tuple

import tinytuya

from umni_plugin_sdk import Logger, LoggerType


class TuyaCloudClient:
    """Клиент облака Tuya на базе tinytuya.Cloud."""

    def __init__(self, region: str, key: str, secret: str):

        self._cloud = tinytuya.Cloud(
            apiRegion=region,
            apiKey=key,
            apiSecret=secret,
        )

    # ========== Публичные методы ==========

    def get_devices(self) -> List[Dict[str, Any]]:
        """Список всех устройств аккаунта (включая child, если есть).

        Returns:
            Список словарей с полями id, name, category, online, ip и др.
            Пустой список при ошибке (подробности в ping()).
        """
        ok, message, devices = self._request_devices()
        if not ok:
            Logger.debug(f"Tuya getdevices failed: {message}", LoggerType.PLUGINS)
            return []
        return devices or []

    def ping(self) -> Tuple[bool, str, Optional[List[Dict[str, Any]]]]:
        """Проверка доступа к облаку Tuya.

        В отличие от get_devices() не скрывает ошибку, а возвращает её текст.

        Returns:
            (ok, message, devices) - ok: доступен ли аккаунт, message: описание
            (ошибка или "OK"), devices: список устройств или None при ошибке.
        """
        ok, message, devices = self._request_devices()
        if not ok:
            return False, message, None
        return True, "OK", devices or []

    def _request_devices(self) -> Tuple[bool, str, Optional[List[Dict[str, Any]]]]:
        """Запрос списка устройств с разбором ошибок API.

        tinytuya 1.20 getdevices(verbose=True) возвращает полный ответ
        {success, code, msg, result}. Не-verbose путь tinytuya молча
        глотает ошибки API (например, истёкшая подписка IoT Core с кодом
        28841002) и выглядит как пустой список устройств, поэтому используем
        именно verbose и проверяем success/code/msg сами.
        """
        if not self._cloud.token:
            detail = self._cloud.error
            if isinstance(detail, dict):
                detail = detail.get("Payload") or detail.get("Error") or ""
            return False, f"Tuya auth failed (no token): {detail}".rstrip(), None

        try:
            response = self._cloud.getdevices(verbose=True)
        except Exception as e:
            return False, f"Network/API error: {e}", None

        if isinstance(response, dict):
            if not response.get("success"):
                code = response.get("code")
                message = (
                        response.get("msg") or response.get("error")
                        or response.get("Payload") or response.get("Error")
                        or "unknown error"
                )
                return False, f"Tuya API error (code={code}): {message}", None
            return True, "OK", response.get("result") or []

        # Неожиданный формат (например, список) - считаем пустым результатом
        return True, "OK", response or []

    def get_status(self, device_id: str) -> Dict[str, Any]:
        """Текущее состояние устройства: {code: value}.

        Returns:
            Словарь кодов DP на значения. Пустой при ошибке/оффлайне.
        """
        response = self._cloud.getstatus(deviceid=device_id)
        if not self._is_success(response, f"getstatus({device_id})"):
            return {}
        result = response.get("result") or {}
        if isinstance(result, list):
            # tinytuya.getstatus отдаёт result как [{code, value}, ...]
            return {
                item.get("code"): item.get("value")
                for item in result
                if isinstance(item, dict) and item.get("code")
            }
        return result if isinstance(result, dict) else {}

    def get_specs(self, device_id: str) -> Tuple[List[Dict[str, Any]], Set[str]]:
        """Спецификации DP устройства.

        Возвращает объединённый список всех DP (status + functions) и
        множество кодов writable DP. Формат элемента списка:
        {code, type, name, range, values, unit, ...}.

        Returns:
            (specs, writable_codes)
        """
        writable = self._fetch_writable_functions(device_id)
        writable_codes = {item.get("code") for item in writable if item.get("code")}

        specs: Dict[str, Dict[str, Any]] = {
            item["code"]: item for item in writable if item.get("code")
        }

        # Расширяем полными спецификациями (включая read-only DP)
        dps = self._cloud.getdps(deviceid=device_id)
        if self._is_success(dps, f"getdps({device_id})"):
            result = dps.get("result") or {}
            for group in ("status", "functions"):
                for item in result.get(group) or []:
                    if not isinstance(item, dict):
                        continue
                    code = item.get("code")
                    if not code:
                        continue
                    specs.setdefault(code, item)
                    # getdps отдаёт dp_id для каждого DP - он нужен для
                    # локального управления, но у items из functions его нет
                    if item.get("dp_id") is not None:
                        specs[code]["dp_id"] = item.get("dp_id")

        return list(specs.values()), writable_codes

    def get_dpid_map(self, device_id: str) -> Dict[str, int]:
        """Карта code -> dpid для локального (LAN) управления.

        Локальный протокол Tuya работает с числовыми dpid, а не с кодами.
        Cloud endpoint getdps() возвращает dp_id для каждого DP.

        Returns:
            {code: dpid}. Пустой словарь при ошибке.
        """
        dpid_map: Dict[str, int] = {}
        dps = self._cloud.getdps(deviceid=device_id)
        if not self._is_success(dps, f"getdps({device_id})"):
            return dpid_map

        result = dps.get("result") or {}
        for group in ("status", "functions"):
            for item in result.get(group) or []:
                if not isinstance(item, dict):
                    continue
                code = item.get("code")
                dp_id = item.get("dp_id")
                if code and dp_id is not None:
                    dpid_map.setdefault(code, int(dp_id))
        return dpid_map

    def send_command(self, device_id: str, commands: Dict[str, Any]) -> bool:
        """Отправить команды на устройство: {code: value}.

        Returns:
            True если облако приняло команду.
        """
        if not commands:
            return False

        payload = {
            "commands": [
                {"code": code, "value": value}
                for code, value in commands.items()
            ]
        }
        response = self._cloud.sendcommand(
            deviceid=device_id,
            commands=payload,
        )
        return self._is_success(response, f"sendcommand({device_id})")

    def is_online(self, device_id: str) -> bool:
        """Проверить доступность устройства в облаке (getconnectstatus).

        Возвращает True только при явном `online: True` в ответе. Ошибка
        (сеть, API, отсутствие токена) - False: для признака жизни безопаснее
        не продлить, чем продлить ложно.
        """
        try:
            online = self._cloud.getconnectstatus(deviceid=device_id)
        except Exception as e:
            Logger.debug(f"getconnectstatus({device_id}) error: {e}", LoggerType.PLUGINS)
            return False
        if isinstance(online, dict):
            # tinytuya.getconnectstatus при ошибке отдаёт error_json (dict)
            Logger.debug(
                f"getconnectstatus({device_id}) failed: {online.get('msg')}",
                LoggerType.PLUGINS,
            )
            return False
        return bool(online)

    # ========== Внутренние методы ==========

    def _fetch_writable_functions(self, device_id: str) -> List[Dict[str, Any]]:
        """Список writable DP устройства (functions endpoint).

        tinytuya.getfunctions отдаёт result как {"category": ..., "functions": [...]}
        (в старых ответах - просто список). Нормализуем к списку словарей.
        """
        response = self._cloud.getfunctions(deviceid=device_id)
        if not self._is_success(response, f"getfunctions({device_id})"):
            return []
        result = response.get("result") or []
        if isinstance(result, dict):
            result = result.get("functions") or []
        return [item for item in result if isinstance(item, dict)]

    def _is_success(self, response: Optional[Dict[str, Any]], operation: str) -> bool:
        """Разбор ответа tinytuya: dict с полем success."""
        if not isinstance(response, dict):
            Logger.debug(f"Tuya {operation}: invalid response {response!r}", LoggerType.PLUGINS)
            return False

        success = response.get("success", False)
        if not success:
            msg = (
                response.get("msg")
                or response.get("error")
                or response.get("Error")
                or "unknown error"
            )
            err = response.get("Err")
            payload = response.get("Payload")
            detail = f" [{err}] {payload}" if err else ""
            Logger.debug(f"Tuya {operation} failed: {msg}{detail}", LoggerType.PLUGINS)
            return False
        return True
