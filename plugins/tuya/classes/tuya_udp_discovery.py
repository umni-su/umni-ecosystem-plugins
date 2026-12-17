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
"""Постоянный UDP-слушатель локальной сети Tuya.

Локальный протокол Tuya: устройства в сети сами периодически отправляют
UDP-броадкасты на порты 6666 (v3.1), 6667 (v3.3) и 7000 (app/v3.5). Слушатель
держится постоянно (в отличие от короткого скана), поэтому ловит и редкие
броадкасты спящих батарейных устройств (датчики TH/TRV шлют их при каждом
пробуждении), и повторные броадкасты устройств со сменившимся IP.

Устройства v3.5 отвечают на broadcast-запрос discovery только если его
запросить (порт 7000, HMAC-подпись udpkey), поэтому слушатель периодически
шлёт такой запрос, как это делает tinytuya.scanner.

Найденные устройства хранятся в кэше (gwId -> {ip, version}) и сообщаются
через колбэк on_device(gwId, info), что позволяет владельцу обновлять meta
и переподключаться в реальном времени.
"""

import json
import select
import socket
import threading
import time
from typing import Any, Callable, Dict, List

import tinytuya
import tinytuya.scanner


class TuyaUdpDiscovery(threading.Thread):
    """Фоновый поток прослушивания UDP-броадкастов Tuya.

    Args:
        on_device: колбэк on_device(gwId, info) для каждого броадкаста.
        request_v35: периодически отправлять discovery-запрос для v3.5.
    """

    # Порты UDP, на которых устройства шлют броадкасты.
    LISTEN_PORTS = (6666, 6667, 7000)
    # Порт, на который надо слать discovery-запрос для устройств v3.5.
    DISCOVERY_PORT = 7000
    # Интервал повторной отправки discovery-запроса, сек.
    DISCOVERY_INTERVAL = 10.0

    def __init__(
            self,
            on_device: Callable[[str, Dict[str, Any]], None],
            request_v35: bool = True,
    ):
        super().__init__(daemon=True, name="TuyaUdpDiscovery")
        self._on_device = on_device
        self._request_v35 = request_v35
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._devices: Dict[str, Dict[str, Any]] = {}
        self._sockets: List[socket.socket] = []
        self._packets_received = 0
        self._decode_failures = 0
        self._last_contact_ip: str | None = None

    # ========== Управление ==========

    def stop(self) -> None:
        """Останавливает поток и закрывает слушающие сокеты."""
        self._stop_event.set()
        for sock in self._sockets:
            try:
                sock.close()
            except OSError:
                pass

    # ========== Данные ==========

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        """Кэш найденных устройств: gwId -> {"ip", "version"}."""
        with self._lock:
            return dict(self._devices)

    def stats(self) -> Dict[str, Any]:
        """Счётчики для диагностики: сколько пакетов принято и расшифровано."""
        with self._lock:
            return {
                "packets_received": self._packets_received,
                "decode_failures": self._decode_failures,
                "last_contact_ip": self._last_contact_ip,
            }

    # ========== Поток ==========

    def run(self) -> None:
        self._bind_sockets()
        next_request = 0.0
        while not self._stop_event.is_set():
            now = time.monotonic()
            if (
                    self._request_v35
                    and self._sockets
                    and now >= next_request
            ):
                try:
                    tinytuya.scanner.send_discovery_request()
                except Exception:
                    pass
                next_request = now + self.DISCOVERY_INTERVAL

            try:
                ready, _, _ = select.select(self._sockets, [], [], 1.0)
            except OSError:
                # сокеты закрыты (stop) или порты отозваны
                break

            for sock in ready:
                try:
                    data, addr = sock.recvfrom(4048)
                except OSError:
                    continue
                with self._lock:
                    self._packets_received += 1
                self._handle_packet(data, addr[0])

        for sock in self._sockets:
            try:
                sock.close()
            except OSError:
                pass

    # ========== Внутренние методы ==========

    def _bind_sockets(self) -> None:
        """Привязывает слушающие UDP-сокеты на все доступные порты.

        Если порт занят другим процессом - пропускаем его и продолжаем с
        остальными, чтобы частично работать и при стороннем слушателе.
        """
        for port in self.LISTEN_PORTS:
            sock = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("", port))
            except OSError:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                continue
            self._sockets.append(sock)

    def _handle_packet(self, data: bytes, ip: str) -> None:
        """Разбирает один UDP-броадкаст и сообщает о найденном устройстве."""
        try:
            text = tinytuya.decrypt_udp(data)
            result = json.loads(text)
        except Exception:
            with self._lock:
                self._decode_failures += 1
                self._last_contact_ip = ip
            return
        if not isinstance(result, dict):
            return

        with self._lock:
            self._last_contact_ip = ip

        gw_id = result.get("gwId") or result.get("id")
        if not gw_id or not isinstance(gw_id, str):
            return

        entry: Dict[str, Any] = {"ip": ip}
        version = result.get("version")
        if version:
            try:
                entry["version"] = float(version)
            except (TypeError, ValueError):
                pass

        info = dict(entry)
        dps = result.get("dps")
        if isinstance(dps, dict) and dps:
            # Пробуждающиеся батарейные устройства кладут в броадкаст значения
            # датчиков (dpid -> value). Отдаём их колбэку, чтобы владелец мог
            # применить их к сенсорам; в кэш (для LAN-скана) не кладём.
            info["dps"] = dict(dps)

        with self._lock:
            self._devices[gw_id] = entry
        try:
            self._on_device(gw_id, info)
        except Exception:
            pass
