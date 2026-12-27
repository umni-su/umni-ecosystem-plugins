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
"""HTTP-клиент Omada Open API (Organization Level).

Поддерживает два режима авторизации:
- Client Credentials (Omada Controller 6.3.0+): обмен client_id/client_secret
  на access token (действует 2 часа), заголовок ``Authorization: AccessToken=...``;
- API Key (Omada Controller 6.4.0+): статический ключ ``AK-...``,
  заголовок ``Authorization: Bearer AK-...``.

Клиент потокобезопасен: токен и троттлинг защищены блокировками, поэтому
команды locate/reboot могут вызываться из RPC-потока параллельно с опросом.
"""

import ipaddress
import json
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Optional, Tuple

from umni_plugin_sdk import _

# Коды ошибок Omada Open API
AUTH_EXPIRED_CODES = {-44112, -44113, -44114}
INVALID_AUTH_CODES = {-44106, -44116, -44211, -44212}
PERMISSION_CODES = {-1005, -1007}
RATE_LIMIT_CODES = {-7132}

API_KEY_MODE = "api_key"
CLIENT_CREDENTIALS_MODE = "client_credentials"
AUTH_MODES = (CLIENT_CREDENTIALS_MODE, API_KEY_MODE)

# Минимальный интервал между запросами. Лимит Omada — 10 запросов/сек на
# организацию, поэтому держим запас и не превышаем ~8 запросов/сек.
DEFAULT_MIN_INTERVAL = 0.12
MAX_PAGES = 200


class OmadaError(RuntimeError):
    """Базовая ошибка клиента Omada."""

    def __init__(
            self,
            message: str,
            code: Optional[int] = None,
            status: Optional[int] = None,
            server_message: str = "",
    ):
        super().__init__(message)
        self.code = code
        self.status = status
        self.server_message = server_message


class OmadaConfigError(OmadaError):
    """Ошибка конфигурации подключения к Omada."""


class OmadaConnectionError(OmadaError):
    """Сетевая ошибка или ошибка TLS при обращении к контроллеру."""


class OmadaAuthError(OmadaError):
    """Ошибка авторизации/токена."""


class OmadaRateLimitError(OmadaError):
    """Превышен лимит запросов (-7132 / HTTP 429)."""


class OmadaApiError(OmadaError):
    """Контроллер вернул ненулевой errorCode."""


def normalize_base_url(base_url: Optional[str]) -> str:
    """Убирает пробелы и завершающий слеш из базового URL."""
    value = str(base_url or "").strip()
    while value.endswith("/"):
        value = value[:-1]
    return value


def _is_local_base_url(base_url: str) -> bool:
    """Локальный ли контроллер (для него отключаем системный прокси)."""
    try:
        host = (urllib.parse.urlsplit(base_url).hostname or "").strip().lower()
    except ValueError:
        return False
    if not host:
        return False
    if host in ("localhost",) or host.endswith(".local"):
        return True
    try:
        address = ipaddress.ip_address(host)
        return bool(address.is_private or address.is_loopback or address.is_link_local)
    except ValueError:
        return False


def build_ssl_context(verify_tls: bool) -> ssl.SSLContext:
    context = ssl.create_default_context()
    if not verify_tls:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def describe_omada_error(error: Exception) -> str:
    """Понятное пользователю сообщение об ошибке Omada (локализуемое)."""
    if isinstance(error, OmadaConfigError):
        return str(error)
    if isinstance(error, OmadaConnectionError):
        return str(error)
    code = getattr(error, "code", None)
    if code in (-44106, -44116):
        return _("Invalid Omada Client ID or Client Secret")
    if code in (-44112, -44113):
        return _("Omada access token is invalid or expired")
    if code in (-44114, -44211, -44212):
        return _("Omada API key is invalid or expired")
    if code in PERMISSION_CODES:
        return _("The Omada Credential has insufficient permissions")
    if code in RATE_LIMIT_CODES:
        return _("Omada rate limit exceeded, try again later")
    if isinstance(error, OmadaApiError) and code is not None:
        return _(
            "Omada API error {code}: {detail}",
            code=code,
            detail=error.server_message or str(error),
        )
    return str(error)


class OmadaClient:
    """Клиент Open API контроллера Omada (Organization Level)."""

    def __init__(
            self,
            base_url: str,
            omadac_id: str,
            auth_mode: str = CLIENT_CREDENTIALS_MODE,
            client_id: Optional[str] = None,
            client_secret: Optional[str] = None,
            api_key: Optional[str] = None,
            verify_tls: bool = False,
            timeout: float = 10.0,
            min_interval: float = DEFAULT_MIN_INTERVAL,
            max_retries: int = 3,
            backoff_base: float = 1.0,
            opener: Any = None,
            sleep: Callable[[float], None] = time.sleep,
            monotonic: Callable[[], float] = time.monotonic,
    ):
        self.base_url = normalize_base_url(base_url)
        if not self.base_url:
            raise OmadaConfigError(_("Omada controller URL is not configured"))
        if not self.base_url.lower().startswith(("http://", "https://")):
            raise OmadaConfigError(
                _("Omada controller URL must start with http:// or https://")
            )

        self.omadac_id = str(omadac_id or "").strip()
        if not self.omadac_id:
            raise OmadaConfigError(_("Omada ID is not configured"))

        mode = str(auth_mode or CLIENT_CREDENTIALS_MODE).strip().lower()
        if mode not in AUTH_MODES:
            mode = CLIENT_CREDENTIALS_MODE
        self.auth_mode = mode

        self.client_id = str(client_id or "").strip()
        self.client_secret = str(client_secret or "").strip()
        self.api_key = str(api_key or "").strip()

        if self.auth_mode == API_KEY_MODE:
            if not self.api_key:
                raise OmadaConfigError(_("API Key is not configured"))
        else:
            if not self.client_id or not self.client_secret:
                raise OmadaConfigError(
                    _("Client ID and Client Secret are not configured")
                )

        self.verify_tls = bool(verify_tls)
        self.timeout = float(timeout or 10.0)
        self._min_interval = max(0.0, float(min_interval or 0.0))
        self._max_retries = max(0, int(max_retries))
        self._backoff_base = max(0.0, float(backoff_base))
        self._sleep = sleep
        self._monotonic = monotonic

        self._opener = opener or self._build_opener()
        self._throttle_lock = threading.Lock()
        self._last_request_at = 0.0

        self._token_lock = threading.RLock()
        self._token: Optional[str] = None
        self._token_expires_at = 0.0

    # ----- Настройка HTTP -----

    def _build_opener(self):
        context = build_ssl_context(self.verify_tls)
        https_handler = urllib.request.HTTPSHandler(context=context)
        if _is_local_base_url(self.base_url):
            # Локальный контроллер обычно живёт в LAN: системный прокси только мешает.
            return urllib.request.build_opener(
                urllib.request.ProxyHandler({}), https_handler
            )
        return urllib.request.build_opener(https_handler)

    # ----- Авторизация -----

    def _invalidate_token(self):
        with self._token_lock:
            self._token = None
            self._token_expires_at = 0.0

    def _fetch_token_locked(self):
        body = {
            "omadacId": self.omadac_id,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }
        result = self._request(
            "POST",
            "/openapi/authorize/token",
            params={"grant_type": "client_credentials"},
            json_body=body,
            auth=False,
        )
        if not isinstance(result, dict):
            raise OmadaAuthError(_("Omada did not return an access token"))
        token = str(result.get("accessToken") or "").strip()
        if not token:
            raise OmadaAuthError(_("Omada did not return an access token"))
        try:
            expires_in = float(result.get("expiresIn") or 0)
        except (TypeError, ValueError):
            expires_in = 0.0
        lifetime = max(60.0, expires_in - 300.0) if expires_in > 0 else 3600.0
        self._token = token
        self._token_expires_at = self._monotonic() + lifetime

    def _auth_header(self) -> str:
        if self.auth_mode == API_KEY_MODE:
            return f"Bearer {self.api_key}"
        with self._token_lock:
            expired = (
                    not self._token
                    or (self._token_expires_at and self._monotonic() >= self._token_expires_at)
            )
            if expired:
                self._token = None
                self._fetch_token_locked()
            return f"AccessToken={self._token}"

    # ----- HTTP -----

    def _build_url(self, path: str, params: Optional[Dict[str, Any]] = None) -> str:
        url = f"{self.base_url}{path}"
        if params:
            query = urllib.parse.urlencode(
                {k: v for k, v in params.items() if v is not None}
            )
            if query:
                url = f"{url}?{query}"
        return url

    def _throttle(self):
        if self._min_interval <= 0:
            return
        with self._throttle_lock:
            now = self._monotonic()
            wait = self._min_interval - (now - self._last_request_at)
            if wait > 0:
                self._sleep(wait)
            self._last_request_at = self._monotonic()

    def _send(self, request: urllib.request.Request) -> Tuple[int, bytes]:
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                status = int(getattr(response, "status", None) or response.getcode() or 200)
                return status, response.read()
        except urllib.error.HTTPError as error:
            try:
                raw = error.read()
            except Exception:
                raw = b""
            return int(error.code or 0), raw
        except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError) as error:
            reason = getattr(error, "reason", error)
            raise OmadaConnectionError(
                _("Cannot connect to Omada controller: {error}", error=reason)
            ) from error

    @staticmethod
    def _parse_body(raw: bytes) -> Any:
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {"errorCode": -1, "msg": raw[:300].decode("utf-8", errors="replace")}

    def _request(
            self,
            method: str,
            path: str,
            params: Optional[Dict[str, Any]] = None,
            json_body: Any = None,
            auth: bool = True,
    ) -> Any:
        url = self._build_url(path, params)
        attempt = 0
        auth_retried = False

        while True:
            attempt += 1
            headers = {"Accept": "application/json"}
            data = None
            if json_body is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(json_body).encode("utf-8")
            if auth:
                headers["Authorization"] = self._auth_header()

            request = urllib.request.Request(
                url, data=data, headers=headers, method=method.upper()
            )
            self._throttle()
            status, raw = self._send(request)
            payload = self._parse_body(raw)
            error_code = None
            msg = ""
            if isinstance(payload, dict):
                raw_code = payload.get("errorCode")
                if isinstance(raw_code, int) or (
                        isinstance(raw_code, str) and raw_code.lstrip("-").isdigit()
                ):
                    error_code = int(raw_code)
                msg = str(payload.get("msg") or "")

            # Истёкший/невалидный access token — переавторизуемся один раз.
            token_problem = (
                    status == 401
                    or error_code in AUTH_EXPIRED_CODES
                    or error_code in (-44113,)
            )
            if token_problem and auth and not auth_retried and self.auth_mode == CLIENT_CREDENTIALS_MODE:
                auth_retried = True
                self._invalidate_token()
                continue

            if error_code in INVALID_AUTH_CODES or (
                    status == 401 and auth
            ):
                raise OmadaAuthError(
                    _("Omada authorization failed: {detail}", detail=msg or f"HTTP {status}"),
                    code=error_code,
                    status=status,
                    server_message=msg,
                )

            if (status == 429 or error_code in RATE_LIMIT_CODES) and attempt <= self._max_retries:
                delay = min(self._backoff_base * (2 ** (attempt - 1)), 8.0)
                self._sleep(delay)
                continue

            if error_code in RATE_LIMIT_CODES:
                raise OmadaRateLimitError(
                    _("Omada rate limit exceeded, try again later"),
                    code=error_code,
                    status=status,
                    server_message=msg,
                )

            if error_code in PERMISSION_CODES:
                raise OmadaApiError(
                    _("The Omada Credential has insufficient permissions"),
                    code=error_code,
                    status=status,
                    server_message=msg,
                )

            if status >= 400 or (error_code not in (0, None)):
                if error_code is None:
                    message = _(
                        "Omada API error {code}: {detail}",
                        code=status,
                        detail=msg or f"HTTP {status}",
                    )
                else:
                    message = _(
                        "Omada API error {code}: {detail}",
                        code=error_code,
                        detail=msg or f"HTTP {status}",
                    )
                raise OmadaApiError(
                    message,
                    code=error_code if error_code is not None else status,
                    status=status,
                    server_message=msg,
                )

            if isinstance(payload, dict):
                return payload.get("result")
            return payload

    # ----- Пагинация -----

    def _get_paged(
            self,
            path: str,
            page_size: int = 1000,
            extra_params: Optional[Dict[str, Any]] = None,
    ):
        items = []
        page = 1
        while page <= MAX_PAGES:
            params: Dict[str, Any] = {"page": page, "pageSize": page_size}
            if extra_params:
                params.update(extra_params)
            result = self._request("GET", path, params=params)
            if not isinstance(result, dict):
                break
            batch = result.get("data")
            if not isinstance(batch, list):
                batch = []
            items.extend(batch)
            try:
                total = int(result.get("totalRows") or 0)
            except (TypeError, ValueError):
                total = 0
            if not batch or total <= 0 or len(items) >= total:
                break
            page += 1
        return items

    # ----- Пути API -----

    def _org_path(self, suffix: str = "") -> str:
        omadac_id = urllib.parse.quote(self.omadac_id, safe="")
        return f"/openapi/v1/{omadac_id}{suffix}"

    def _site_path(self, site_id: str, suffix: str = "") -> str:
        site = urllib.parse.quote(str(site_id), safe="")
        return self._org_path(f"/sites/{site}{suffix}")

    # ----- Методы API -----

    def get_sites(self):
        """Список сайтов организации."""
        return self._get_paged(self._org_path("/sites"), page_size=200)

    def get_devices(self, site_id: str):
        """Список принятых устройств сайта."""
        return self._get_paged(self._site_path(site_id, "/devices"), page_size=1000)

    def get_clients(self, site_id: str):
        """Список активных клиентов сайта."""
        return self._get_paged(self._site_path(site_id, "/clients"), page_size=1000)

    def get_ap_info(self, site_id: str, ap_mac: str):
        """Обзорная информация по точке доступа."""
        mac = urllib.parse.quote(str(ap_mac), safe="")
        return self._request(
            "GET", self._site_path(site_id, f"/aps/{mac}")
        )

    def get_ap_radios(self, site_id: str, ap_mac: str):
        """Детальная информация по радио-диапазонам точки доступа."""
        mac = urllib.parse.quote(str(ap_mac), safe="")
        return self._request(
            "GET", self._site_path(site_id, f"/aps/{mac}/radios")
        )

    def locate_device(self, site_id: str, device_mac: str, enable: bool = True):
        """Включить/выключить световой поиск устройства."""
        mac = urllib.parse.quote(str(device_mac), safe="")
        return self._request(
            "POST",
            self._site_path(site_id, f"/devices/{mac}/locate"),
            json_body={"locateEnable": bool(enable), "portList": []},
        )

    def reboot_device(self, site_id: str, device_mac: str):
        """Перезагрузить устройство."""
        mac = urllib.parse.quote(str(device_mac), safe="")
        return self._request(
            "POST",
            self._site_path(site_id, f"/devices/{mac}/reboot"),
            json_body={},
        )
