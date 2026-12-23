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
"""Поиск Xiaomi MiIO-устройств в локальной сети без токена."""

import ipaddress
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from miio.miioprotocol import MiIOProtocol
from umni_plugin_sdk import Logger, LoggerType, _

MAX_SCAN_HOSTS = 2048
_DEFAULT_MDNS_TIMEOUT = 2.0


@dataclass
class DiscoveredDevice:
    device_id: str
    ip: str
    model: Optional[str] = None
    token: Optional[str] = None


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
            sock.connect(("8.8.8.8", 80))
            address = sock.getsockname()[0]
        finally:
            sock.close()
    except OSError:
        return None
    return _usable_ipv4(address)


def local_ipv4_networks() -> List[ipaddress.IPv4Network]:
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


def _build_hosts(
        networks: List[ipaddress.IPv4Network],
        max_hosts: int = MAX_SCAN_HOSTS,
) -> List[str]:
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
    return hosts


def _decode_handshake(message: Any) -> Optional[Tuple[str, Optional[str]]]:
    if message is None:
        return None
    try:
        raw_id = bytes(message.header.value.device_id)
        device_id = str(int.from_bytes(raw_id, byteorder="big"))
    except Exception:
        return None
    token = None
    try:
        raw_token = bytes(message.checksum)
        if len(raw_token) == 16:
            candidate = raw_token.hex().lower()
            if candidate not in ("0" * 32, "f" * 32):
                token = candidate
    except Exception:
        token = None
    return device_id, token


def probe_host(ip: str, timeout: float) -> Optional[Tuple[str, Optional[str]]]:
    try:
        message = MiIOProtocol.discover(addr=ip, timeout=timeout)
    except Exception:
        return None
    return _decode_handshake(message)


def discover_mdns_models(timeout: float = _DEFAULT_MDNS_TIMEOUT) -> Dict[str, str]:
    """Вернуть {ip: model} из mDNS-анонсов _miio._udp.local."""
    try:
        from zeroconf import ServiceBrowser, Zeroconf
    except Exception:
        return {}

    records: Dict[str, str] = {}

    class Listener:
        def add_service(self, zc, type_, name):
            try:
                info = zc.get_service_info(type_, name)
                if not info or not info.addresses:
                    return
                address = info.addresses[0]
                if len(address) != 4:
                    return
                ip = ".".join(str(part) for part in address)
                model = name.split(".")[0].split("_")[0].replace("-", ".")
                if model:
                    records[ip] = model
            except Exception:
                return

        def update_service(self, zc, type_, name):
            self.add_service(zc, type_, name)

        def remove_service(self, zc, type_, name):
            return

    zc = None
    try:
        zc = Zeroconf()
        ServiceBrowser(zc, "_miio._udp.local.", Listener())
        time.sleep(max(0.1, timeout))
    except Exception:
        return {}
    finally:
        if zc is not None:
            try:
                zc.close()
            except Exception:
                pass
    return records


def discover_devices(
        scan_subnets: str,
        scan_timeout: float,
        scan_workers: int,
        max_hosts: int = MAX_SCAN_HOSTS,
) -> List[DiscoveredDevice]:
    networks = parse_networks(scan_subnets)
    hosts = _build_hosts(networks, max_hosts=max_hosts)

    mdns_models: Dict[str, str] = {}
    mdns_thread = threading.Thread(
        target=lambda: mdns_models.update(discover_mdns_models()),
        daemon=True,
        name="XiaomiMdnsDiscovery",
    )
    mdns_thread.start()

    found: List[Tuple[str, str, Optional[str]]] = []
    worker_count = max(1, min(int(scan_workers or 1), max(1, len(hosts))))
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = {
            pool.submit(probe_host, ip, scan_timeout): ip
            for ip in hosts
        }
        for future in as_completed(futures):
            ip = futures[future]
            try:
                result = future.result()
            except Exception:
                continue
            if not result:
                continue
            device_id, token = result
            found.append((ip, device_id, token))

    mdns_thread.join(timeout=_DEFAULT_MDNS_TIMEOUT + 0.5)

    unique: Dict[str, DiscoveredDevice] = {}
    for ip, device_id, token in sorted(found, key=lambda item: item[0]):
        if device_id in unique:
            continue
        unique[device_id] = DiscoveredDevice(
            device_id=device_id,
            ip=ip,
            model=mdns_models.get(ip),
            token=token,
        )

    Logger.info(
        _(
            "Xiaomi scanned {hosts} hosts, found {found} devices",
            hosts=len(hosts),
            found=len(unique),
        ),
        LoggerType.PLUGINS,
    )
    return list(unique.values())
