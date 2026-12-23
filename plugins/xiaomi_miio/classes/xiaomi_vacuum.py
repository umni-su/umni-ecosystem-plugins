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
"""Обёртка над python-miio для пылесосов mijia.vacuum.v1/v2."""

import re
from typing import Any, Optional, Tuple

from miio.exceptions import DeviceError, DeviceException
from miio.integrations.vacuum.mijia.g1vacuum import (
    G1FanSpeed,
    G1State,
    G1Vacuum,
)

SUPPORTED_MODELS = ("mijia.vacuum.v1", "mijia.vacuum.v2")
DEFAULT_MODEL = "mijia.vacuum.v2"
TOKEN_RE = re.compile(r"^[0-9a-fA-F]{32}$")
MIIO_EXCEPTIONS = (DeviceException, DeviceError, OSError, ValueError)


def normalize_token(token: Any) -> Optional[str]:
    text = str(token or "").strip().lower()
    return text if TOKEN_RE.fullmatch(text) else None


def make_vacuum(ip: str, token: str, timeout: float = 3.0) -> G1Vacuum:
    return G1Vacuum(
        ip=ip,
        token=token,
        timeout=timeout,
        model=DEFAULT_MODEL,
    )


def validate_and_fetch(ip: str, token: str, timeout: float = 3.0) -> Tuple[G1Vacuum, Any, Any]:
    """Проверить токен на устройстве и вернуть (device, info, status)."""
    device = make_vacuum(ip, token, timeout)
    info = device.info()
    status = device.status()
    return device, info, status


def describe_info(info: Any) -> dict:
    result = {}
    for key, attr in (
            ("model", "model"),
            ("mac", "mac_address"),
            ("firmware", "firmware_version"),
            ("hardware", "hardware_version"),
    ):
        value = getattr(info, attr, None)
        if value not in (None, ""):
            result[key] = str(value)
    return result
