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
"""Поиск Tasmota-устройств в локальной сети по HTTP без mDNS и MQTT."""

import ipaddress
import re
import socket
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, Iterable, List, Optional, Tuple

from umni_plugin_sdk import DeviceScanDTO, Logger, LoggerType, NetworkDTO, _

from .tasmota_client import TasmotaClient, TasmotaError
from .tasmota_mapper import (
    build_scan_extra,
    extract_identity,
    looks_like_tasmota,
    mac_short,
    normalize_mac,
)

MAX_SCAN_HOSTS = 2048
_DEFAULT_PORTS = [80]
_LAN_PROBE_ADDRESS = ("8.8.8.8", 80)


def _split_list(value: str) -> List[str]:
    return [item for item in re.split(r"[\s,;]+", str(value or "").strip()) if item]


def _usable_ipv4(address: str) -> Optional[ipaddress.IPv4Address]:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return None
    if (
            parsed.version != 4
            or parsed.is_loopback
            or parsed.is_link_local
            or parsed.is_multicast
            or parsed.is_unspecified
    ):
        return None
    return parsed


def _primary_ipv4() -> Optional[ipaddress.IPv4Address]:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(0.2)
            sock.connect(_LAN_PROBE_ADDRESS)
            address = sock.getsockname()[0]
        finally:
            sock.close()
    except OSError:
        return None
    return _usable_ipv4(address)


def local_ipv4_networks() -> List[ipaddress.IPv4Network]:
    """Определить локальную IPv4-подсеть (предпочтительно сеть default-route).

    Виртуальные адаптеры (Hyper-V, WSL, Docker, VPN) не должны автоматически
    раздувать скан; дополнительные подсети задаются явно в scan_subnets.
    """
    primary = _primary_ipv4()
    if primary is not None:
        return [ipaddress.ip_network(f"{primary}/24", strict=False)]

    addresses = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addresses.add(info[4][0])
    except OSError:
        pass

    networks: List[ipaddress.IPv4Network] = []
    for address in sorted(addresses):
        parsed = _usable_ipv4(address)
        if parsed is None:
            continue
        network = ipaddress.ip_network(f"{parsed}/24", strict=False)
        if network not in networks:
            networks.append(network)
    return networks


def parse_networks(value: str) -> List[ipaddress.IPv4Network]:
    items = _split_list(value)
    if not items:
        networks = local_ipv4_networks()
        if not networks:
            raise ValueError(_("Could not determine local subnet; set scan_subnets"))
        return networks

    networks: List[ipaddress.IPv4Network] = []
    for item in items:
        try:
            network = ipaddress.ip_network(item, strict=False)
        except ValueError as e:
            raise ValueError(
                _("Invalid subnet {subnet}: {error}", subnet=item, error=e)
            ) from e
        if network.version != 4:
            raise ValueError(
                _("Only IPv4 is supported: {subnet}", subnet=item)
            )
        if network not in networks:
            networks.append(network)
    return networks


def parse_ports(value: str) -> List[int]:
    items = _split_list(value)
    if not items:
        return list(_DEFAULT_PORTS)
    ports: List[int] = []
    for item in items:
        try:
            port = int(item)
        except ValueError as e:
            raise ValueError(_("Invalid port {port}", port=item)) from e
        if not (1 <= port <= 65535):
            raise ValueError(_("Port out of range: {port}", port=port))
        if port not in ports:
            ports.append(port)
    return ports


def _build_targets(
        networks: Iterable[ipaddress.IPv4Network],
        ports: Iterable[int],
        max_hosts: int = MAX_SCAN_HOSTS,
) -> List[Tuple[str, int]]:
    hosts: List[str] = []
    for network in networks:
        for host in network.hosts():
            hosts.append(str(host))
            if len(hosts) > max_hosts:
                raise ValueError(_(
                    "Scan range is too large (> {max_hosts} addresses); "
                    "specify narrower scan_subnets",
                    max_hosts=max_hosts,
                ))
    targets: List[Tuple[str, int]] = []
    for host in hosts:
        for port in ports:
            targets.append((host, port))
    return targets


def probe_status(
        ip: str,
        port: int,
        username: str,
        password: Optional[str],
        timeout: float,
) -> Optional[Dict[str, Any]]:
    try:
        status = TasmotaClient(
            host=ip,
            port=port,
            username=username,
            password=password,
            timeout=timeout,
        ).status()
    except TasmotaError:
        return None
    if not looks_like_tasmota(status):
        return None
    return status


def _probe_target(
        ip: str,
        port: int,
        username: str,
        password: Optional[str],
        timeout: float,
) -> Tuple[str, int, Optional[Dict[str, Any]]]:
    return ip, port, probe_status(ip, port, username, password, timeout)


def scan_devices(
        scan_subnets: str,
        scan_ports: str,
        username: str,
        password: Optional[str],
        timeout: float,
        workers: int,
        max_hosts: int = MAX_SCAN_HOSTS,
) -> List[DeviceScanDTO]:
    """Просканировать подсети и вернуть найденные Tasmota-устройства."""
    networks = parse_networks(scan_subnets)
    ports = parse_ports(scan_ports)
    targets = _build_targets(networks, ports, max_hosts=max_hosts)
    if not targets:
        return []

    found: List[Tuple[str, int, Dict[str, Any]]] = []
    worker_count = max(1, min(int(workers or 1), len(targets)))
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = [
            pool.submit(_probe_target, ip, port, username, password, timeout)
            for ip, port in targets
        ]
        for future in as_completed(futures):
            try:
                ip, port, status = future.result()
            except Exception:
                continue
            if status:
                found.append((ip, port, status))

    # Одно устройство может ответить на нескольких IP/портах — оставляем первый.
    unique: Dict[str, Tuple[str, int, Dict[str, Any]]] = {}
    for ip, port, status in sorted(found, key=lambda item: (item[0], item[1])):
        identity = extract_identity(status)
        mac = identity.get("mac")
        if not mac or mac in unique:
            continue
        unique[mac] = (ip, port, status)

    used_names = set()
    results: List[DeviceScanDTO] = []
    for mac, (ip, port, status) in unique.items():
        identity = extract_identity(status)
        base_name = (
                identity.get("friendly_name")
                or identity.get("hostname")
                or _("Tasmota {mac}", mac=mac_short(mac))
        )
        name = base_name
        if name in used_names:
            name = f"{base_name} ({mac_short(mac)})"
            counter = 2
            while name in used_names:
                name = f"{base_name} ({mac_short(mac)}-{counter})"
                counter += 1
        used_names.add(name)

        network = NetworkDTO(
            name="wifi",
            mac=mac,
            ip=ip,
            mask=identity.get("subnet") or "",
            gw=identity.get("gateway") or "",
        )
        results.append(DeviceScanDTO(
            external_id=mac,
            name=name,
            type="tasmota",
            networks=[network],
            ip=ip,
            port=port,
            title=identity.get("friendly_name") or base_name,
            extra=build_scan_extra(status, ip=ip, port=port),
        ))

    Logger.info(
        _(
            "Tasmota scanned {targets} targets, found {found} devices",
            targets=len(targets),
            found=len(results),
        ),
        LoggerType.PLUGINS,
    )
    return results
