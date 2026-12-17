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
"""Локальное (LAN) управление устройствами Tuya.

Локальный протокол Tuya работает с числовыми dpid, а облачные коды (switch_1,
temp_current и т.д.) переводятся в dpid через карту code <-> dpid, которую
отдаёт облачный endpoint getdps(). Обёртка скрывает эти детали и превращает
ошибки сети в TuyaLocalError, чтобы вызывающий код мог решить, что делать.

Каждый вызов status()/set_value() открывает соединение на устройство и сразу
его закрывает - постоянные соединения не держим (у Tuya одно соединение на
устройство, несколько параллельных клиентов роняют друг друга ошибками 905/914).
"""

from typing import Any, Dict, Optional

import tinytuya


class TuyaLocalError(RuntimeError):
    """Ошибка локального (LAN) взаимодействия с устройством."""


class TuyaLocalDevice:
    """Обёртка над tinytuya.Device для управления устройством по локальной сети."""

    def __init__(
            self,
            external_id: str,
            local_key: str,
            local_ip: Optional[str] = None,
            protocol_version: Optional[float] = None,
            dpid_map: Optional[Dict[str, int]] = None,
            connection_timeout: float = 8,
    ):
        self.external_id = external_id
        self.local_key = local_key
        self.local_ip = local_ip
        self.protocol_version = protocol_version
        self.connection_timeout = connection_timeout
        self._code_to_dpid: Dict[str, int] = dpid_map or {}
        self._dpid_to_code: Dict[int, str] = {
            int(dpid): code for code, dpid in self._code_to_dpid.items()
        }

    def status(self) -> Dict[str, Any]:
        """Текущее состояние устройства: {code: value}.

        Returns:
            Словарь кодов DP на значения (переведённый из локального dpid).
        Raises:
            TuyaLocalError: устройство недоступно локально или ответ некорректен.
        """
        data = self._call("status")
        if not isinstance(data, dict):
            raise TuyaLocalError(
                f"{self.external_id}: invalid local status response"
            )
        if "Err" in data:
            raise TuyaLocalError(
                f"{self.external_id}: local status error: {data.get('Err')}"
            )
        return self._normalize_dps(data)

    def set_value(self, code: str, value: Any) -> bool:
        """Отправить команду на устройство локально по коду DP.

        Returns:
            True если устройство подтвердило команду.
            False если для кода нет dpid (локально отправить нельзя).
        Raises:
            TuyaLocalError: устройство не ответило по сети.
        """
        dpid = self._code_to_dpid.get(code)
        if dpid is None:
            return False

        data = self._call("set_value", int(dpid), value)
        if not isinstance(data, dict):
            raise TuyaLocalError(
                f"{self.external_id}: no response to set_value({code})"
            )
        if "Err" in data:
            raise TuyaLocalError(
                f"{self.external_id}: local set_value({code}) error: {data.get('Err')}"
            )
        return True

    # ========== Внутренние методы ==========

    def _call(self, method: str, *args: Any) -> Any:
        """Вызов метода tinytuya.Device с переводом ошибок в TuyaLocalError."""
        try:
            device = self._build_device()
            result = getattr(device, method)(*args)
            self._remember(device)
            return result
        except TuyaLocalError:
            raise
        except Exception as e:
            raise TuyaLocalError(
                f"{self.external_id}: local {method} failed: {e}"
            ) from e

    def _normalize_dps(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Переводит сырые {dpid: value} (ключи могут быть str/int) в {code: value}."""
        dps = data.get("dps") if isinstance(data, dict) else None
        if not isinstance(dps, dict):
            return {}
        result: Dict[str, Any] = {}
        for dpid, value in dps.items():
            if not str(dpid).isdigit():
                continue
            code = self._dpid_to_code.get(int(dpid))
            if code is not None:
                result[code] = value
        return result

    def _remember(self, device: tinytuya.Device) -> None:
        """Запоминает ip и версию протокола после успешного обмена.

        Когда устройство создано без address, tinytuya находит его UDP
        broadcast'ом и сам заполняет address/version - сохраняем их, чтобы
        следующий вызов шёл напрямую по известному ip (быстрее).
        """
        if getattr(device, "address", None):
            self.local_ip = device.address
        version = getattr(device, "version", None)
        if version:
            try:
                self.protocol_version = float(version)
            except (TypeError, ValueError):
                pass

    def _build_device(self) -> tinytuya.Device:
        """Создаёт tinytuya.Device.

        Если известны ip и версия протокола - используем их (быстро). Иначе
        оставляем address=None, и tinytuya найдёт устройство UDP broadcast'ом
        и определит версию сам (медленнее, но работает при смене IP).
        """
        kwargs: Dict[str, Any] = {
            "dev_id": self.external_id,
            "local_key": self.local_key,
            "connection_timeout": self.connection_timeout,
        }
        if self.local_ip and self.protocol_version:
            kwargs["address"] = self.local_ip
            kwargs["version"] = self.protocol_version
        return tinytuya.Device(**kwargs)