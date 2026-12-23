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
"""HTTP-клиент Tasmota: /cm?cmnd=... без MQTT и сторонних зависимостей."""

import base64
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional

from umni_plugin_sdk import _


class TasmotaError(RuntimeError):
    """Ошибка обмена с Tasmota."""


class TasmotaAuthError(TasmotaError):
    """Tasmota отклонила авторизацию."""


class TasmotaConnectionError(TasmotaError):
    """Tasmota недоступна по сети."""


class TasmotaClient:
    """Минимальный клиент HTTP JSON API Tasmota."""

    def __init__(
            self,
            host: str,
            port: int = 80,
            username: str = "admin",
            password: Optional[str] = None,
            timeout: float = 3.0,
    ):
        self.host = str(host).strip()
        self.port = int(port or 80)
        self.username = username or "admin"
        self.password = password or None
        self.timeout = float(timeout or 3.0)
        # Прокси из окружения/реестра не должен перехватывать локальные запросы к Tasmota.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def status(self) -> Dict[str, Any]:
        """Полный статус устройства (Status 0)."""
        return self.command("Status 0")

    def command(self, cmnd: str) -> Dict[str, Any]:
        """Выполнить команду Tasmota и вернуть JSON-ответ."""
        payload = self._request(cmnd, use_query_auth=False)
        return payload

    def _request(self, cmnd: str, use_query_auth: bool) -> Dict[str, Any]:
        try:
            return self._do_request(cmnd, use_query_auth=use_query_auth)
        except TasmotaAuthError:
            # Некоторые сборки Tasmota не принимают Basic Auth, но понимают
            # legacy-параметры user/password из документации HTTP API.
            if not use_query_auth and self.password:
                return self._do_request(cmnd, use_query_auth=True)
            raise

    def _do_request(self, cmnd: str, use_query_auth: bool) -> Dict[str, Any]:
        params: Dict[str, Any] = {"cmnd": cmnd}
        if use_query_auth and self.password:
            params["user"] = self.username
            params["password"] = self.password

        url = f"http://{self.host}:{self.port}/cm?{urllib.parse.urlencode(params)}"
        headers = {
            "Accept": "application/json",
            "User-Agent": "UMNI-Tasmota/0.1",
        }
        if self.password and not use_query_auth:
            token = base64.b64encode(
                f"{self.username}:{self.password}".encode("utf-8")
            ).decode("ascii")
            headers["Authorization"] = f"Basic {token}"

        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise TasmotaAuthError(
                    _("HTTP {code}: authorization failed", code=e.code)
                ) from e
            raise TasmotaError(_("HTTP {code}", code=e.code)) from e
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
            raise TasmotaConnectionError(str(e)) from e

        return self._parse(raw)

    @staticmethod
    def _parse(raw: bytes) -> Dict[str, Any]:
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            raise TasmotaError(_("empty response"))
        try:
            data = json.loads(text)
        except ValueError:
            data = TasmotaClient._parse_json_objects(text)
        if not isinstance(data, dict):
            raise TasmotaError(_("response is not a JSON object"))
        return data

    @staticmethod
    def _parse_json_objects(text: str) -> Dict[str, Any]:
        """Склеивает несколько JSON-объектов, если Tasmota вернула лог команды."""
        decoder = json.JSONDecoder()
        result: Dict[str, Any] = {}
        index = 0
        while index < len(text):
            start = text.find("{", index)
            if start < 0:
                break
            try:
                item, end = decoder.raw_decode(text, start)
            except ValueError:
                index = start + 1
                continue
            if isinstance(item, dict):
                result.update(item)
            index = end
        if result:
            return result
        raise TasmotaError(
            _("invalid JSON response: {text!r}", text=text[:120])
        )
