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
"""Юнит-тесты OmadaPlugin с поддельными SDK- и Omada-клиентами."""

import sys
import unittest
from pathlib import Path

PLUGINS_DIR = Path(__file__).resolve().parents[2]
if str(PLUGINS_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGINS_DIR))

from umni_plugin_sdk import DeviceDTO, DeviceSensorTypeEnum, SensorDTO  # noqa: E402

from omada.classes.omada_client import OmadaApiError  # noqa: E402
from omada.classes.omada_mapper import CONTROL_CAPABILITY  # noqa: E402
from omada.omada_plugin import OmadaPlugin  # noqa: E402


class FakePluginClient:
    """Минимальная эмуляция PluginClient/бэкенда UMNI."""

    def __init__(self):
        self.devices = {}
        self._next_id = 1
        self._next_sensor_id = 100
        self.calls = {
            "online": [],
            "offline": [],
            "meta": [],
            "interfaces": [],
            "removed": [],
            "sensor_updates": [],
        }

    def add_device(self, external_id, meta=None, online=None, sensors=None):
        device = DeviceDTO(
            id=self._next_id,
            name=external_id,
            external_id=external_id,
            online=online,
            meta=meta or {},
            sensors=sensors or [],
        )
        self.devices[device.id] = device
        self._next_id += 1
        return device

    def _copy(self, device):
        return DeviceDTO.model_validate(device.model_dump())

    def get_plugin_devices(self):
        return [self._copy(d) for d in self.devices.values()]

    def get_device_by_external_id(self, external_id):
        for device in self.devices.values():
            if device.external_id == external_id:
                return self._copy(device)
        return None

    def update_device_meta(self, device_id, meta):
        self.devices[device_id].meta = meta
        self.calls["meta"].append((device_id, dict(meta)))

    def save_network_interface(self, device_id, name="wifi", mac=None, ip=None, mask="", gw=""):
        self.calls["interfaces"].append((device_id, name, mac, ip))

    def set_online(self, external_id):
        for device in self.devices.values():
            if device.external_id == external_id:
                device.online = True
        self.calls["online"].append(external_id)
        return True

    def set_offline(self, external_id):
        for device in self.devices.values():
            if device.external_id == external_id:
                device.online = False
        self.calls["offline"].append(external_id)
        return True

    def _find_sensor(self, sensor_id):
        for device in self.devices.values():
            for sensor in device.sensors:
                if sensor.id == sensor_id:
                    return sensor
        return None

    def upsert_sensor(self, device_id, sensor):
        device = self.devices[device_id]
        capability = sensor.get("capability")
        identifier = sensor.get("identifier")
        for existing in device.sensors:
            if existing.capability == capability and existing.identifier == identifier:
                for key, value in sensor.items():
                    if key in ("name", "visible_name", "unit", "icon", "options", "role", "active"):
                        setattr(existing, key, value)
                return {"id": existing.id}
        created = SensorDTO(
            id=self._next_sensor_id,
            device_id=device_id,
            type=DeviceSensorTypeEnum(sensor["type"]),
            capability=capability,
            identifier=identifier,
            name=sensor.get("name"),
            visible_name=sensor.get("visible_name"),
            unit=sensor.get("unit"),
            icon=sensor.get("icon"),
            options=sensor.get("options"),
            role=sensor.get("role"),
            active=sensor.get("active", True),
            value=None,
        )
        self._next_sensor_id += 1
        device.sensors.append(created)
        return {"id": created.id}

    def update_sensor_value(self, sensor_id, value):
        sensor = self._find_sensor(sensor_id)
        if sensor is not None:
            sensor.value = value
        self.calls["sensor_updates"].append((sensor_id, value))
        return value

    def remove_sensors(self, device_id, capabilities=None, prefixes=None):
        capabilities = set(capabilities or [])
        device = self.devices[device_id]
        before = len(device.sensors)
        device.sensors = [s for s in device.sensors if s.capability not in capabilities]
        removed = before - len(device.sensors)
        if removed:
            self.calls["removed"].append((device_id, sorted(capabilities)))
        return removed

    def sensor(self, device_id, capability):
        for sensor in self.devices[device_id].sensors:
            if sensor.capability == capability:
                return sensor
        return None


class FakeOmada:
    def __init__(self):
        self.sites = []
        self.devices = {}
        self.clients = {}
        self.ap_info = {}
        self.ap_radios = {}
        self.errors = {}
        self.calls = {"locate": [], "reboot": []}

    def _error(self, key):
        error = self.errors.get(key)
        if error is not None:
            raise error

    def get_sites(self):
        self._error("sites")
        return list(self.sites)

    def get_devices(self, site_id):
        self._error(f"devices:{site_id}")
        return list(self.devices.get(site_id, []))

    def get_clients(self, site_id):
        self._error(f"clients:{site_id}")
        return list(self.clients.get(site_id, []))

    def get_ap_info(self, site_id, ap_mac):
        error = self.errors.get(f"ap_info:{site_id}:{ap_mac}")
        if error is not None:
            raise error
        return self.ap_info.get((site_id, ap_mac), {})

    def get_ap_radios(self, site_id, ap_mac):
        error = self.errors.get(f"ap_radios:{site_id}:{ap_mac}")
        if error is not None:
            raise error
        return self.ap_radios.get((site_id, ap_mac), {})

    def locate_device(self, site_id, device_mac, enable=True):
        self._error("locate")
        self.calls["locate"].append((site_id, device_mac, enable))

    def reboot_device(self, site_id, device_mac):
        self._error("reboot")
        self.calls["reboot"].append((site_id, device_mac))


def make_plugin(fake_client=None, fake_omada=None, **config_overrides):
    config = {
        "base_url": "https://192.168.88.14:8043",
        "omadac_id": "omadac-1",
        "auth_mode": "api_key",
        "api_key": "AK-test",
        "poll_interval": 60,
        "detail_poll_interval": 0,
        "include_clients": False,
        "missing_after": 2,
        "locate_seconds": 30,
    }
    config.update(config_overrides)
    plugin = OmadaPlugin(config=config, client=fake_client or FakePluginClient())
    omada = fake_omada or FakeOmada()
    plugin._get_client = lambda: omada
    return plugin, omada, fake_client or plugin.client


class OmadaScanTest(unittest.TestCase):
    def test_scan_devices_and_clients(self):
        fake = FakePluginClient()
        omada = FakeOmada()
        omada.sites = [
            {"siteId": "s1", "name": "Home"},
            {"siteId": "s2", "name": "Office"},
        ]
        omada.devices = {
            "s1": [
                {
                    "mac": "aa:bb:cc:dd:ee:ff",
                    "name": "Living room AP",
                    "type": "ap",
                    "modelName": "EAP670",
                    "ip": "192.168.1.50",
                },
                {"mac": "11-22-33-44-55-66", "name": "Core switch", "type": "switch"},
                {"mac": "AA-BB-CC-DD-EE-00", "name": "OLT", "type": "olt"},
                {"mac": "", "name": "bad"},
            ],
            "s2": [
                {"mac": "AA-BB-CC-DD-EE-FF", "name": "Duplicate MAC", "type": "ap"},
            ],
        }
        omada.clients = {
            "s1": [
                {
                    "mac": "22-22-33-44-55-66",
                    "name": "Phone",
                    "wireless": True,
                    "active": True,
                    "ip": "192.168.1.100",
                    "apMac": "AA-BB-CC-DD-EE-FF",
                },
                {"mac": "33-33-44-55-66-77", "name": "Sleeping", "active": False},
            ],
        }
        plugin, _, _ = make_plugin(fake, omada, include_clients=True)

        result = plugin.scan_devices()
        by_id = {item.external_id: item for item in result}
        self.assertEqual(
            set(by_id),
            {
                "AA-BB-CC-DD-EE-FF",
                "11-22-33-44-55-66",
                "client:s1:22-22-33-44-55-66",
            },
        )
        ap = by_id["AA-BB-CC-DD-EE-FF"]
        self.assertEqual(ap.name, "Living room AP (DDEEFF)")
        self.assertEqual(ap.ip, "192.168.1.50")
        self.assertTrue(ap.extra["is_ap"])
        self.assertEqual(ap.extra["site_id"], "s1")
        self.assertEqual(ap.extra["model"], "EAP670")

        client = by_id["client:s1:22-22-33-44-55-66"]
        self.assertEqual(client.name, "Phone (445566)")
        self.assertEqual(client.extra["kind"], "client")
        self.assertEqual(client.type, "client")

    def test_scan_site_filter(self):
        fake = FakePluginClient()
        omada = FakeOmada()
        omada.sites = [
            {"siteId": "s1", "name": "Home"},
            {"siteId": "s2", "name": "Office"},
        ]
        omada.devices = {
            "s1": [{"mac": "AA-BB-CC-DD-EE-01", "name": "Home AP", "type": "ap"}],
            "s2": [{"mac": "AA-BB-CC-DD-EE-02", "name": "Office AP", "type": "ap"}],
        }
        plugin, _, _ = make_plugin(fake, omada, sites="office")
        result = plugin.scan_devices()
        self.assertEqual([item.external_id for item in result], ["AA-BB-CC-DD-EE-02"])

    def test_scan_error_is_raised_as_runtime_error(self):
        fake = FakePluginClient()
        omada = FakeOmada()
        omada.errors["sites"] = OmadaApiError("bad creds", code=-44106)
        plugin, _, _ = make_plugin(fake, omada)
        with self.assertRaises(RuntimeError) as ctx:
            plugin.scan_devices()
        self.assertEqual(str(ctx.exception), "Invalid Omada Client ID or Client Secret")

    def test_scan_bad_config_raises_runtime_error(self):
        fake = FakePluginClient()
        plugin = OmadaPlugin(
            config={
                "base_url": "",
                "omadac_id": "",
                "auth_mode": "api_key",
                "api_key": "",
            },
            client=fake,
        )
        with self.assertRaises(RuntimeError) as ctx:
            plugin.scan_devices()
        self.assertIn("Omada controller URL", str(ctx.exception))


class OmadaPollTest(unittest.TestCase):
    def test_poll_creates_sensors_meta_and_online(self):
        fake = FakePluginClient()
        omada = FakeOmada()
        fake.add_device(
            "AA-BB-CC-DD-EE-FF",
            meta={"site_id": "s1", "mac": "AA-BB-CC-DD-EE-FF", "omada_type": "ap", "is_ap": True},
            online=None,
        )
        omada.devices["s1"] = [{
            "mac": "AA-BB-CC-DD-EE-FF",
            "name": "Office AP",
            "type": "ap",
            "status": 1,
            "detailStatus": 14,
            "cpuUtil": 12,
            "memUtil": 40,
            "uptime": "0 days 00:44:09",
            "ip": "192.168.1.50",
            "modelName": "EAP670",
            "firmwareVersion": "1.2.3",
        }]
        plugin, _, _ = make_plugin(fake, omada)

        plugin._poll_once()

        self.assertEqual(fake.calls["online"], ["AA-BB-CC-DD-EE-FF"])
        self.assertNotIn("AA-BB-CC-DD-EE-FF", fake.calls["offline"])
        self.assertEqual(fake.devices[1].meta["model"], "EAP670")
        self.assertEqual(fake.devices[1].meta["firmware"], "1.2.3")
        self.assertEqual(fake.devices[1].meta["ip"], "192.168.1.50")
        self.assertEqual(fake.calls["interfaces"][-1][1:4], ("lan", "AA-BB-CC-DD-EE-FF", "192.168.1.50"))

        self.assertEqual(fake.sensor(1, "cpu_util").value, 12)
        self.assertEqual(fake.sensor(1, "mem_util").value, 40)
        self.assertEqual(fake.sensor(1, "uptime").value, 2649)
        reboot = fake.sensor(1, CONTROL_CAPABILITY)
        self.assertEqual(reboot.type, DeviceSensorTypeEnum.SWITCH)
        self.assertFalse(reboot.value)

        updates_after_first = len(fake.calls["sensor_updates"])
        plugin._poll_once()
        self.assertEqual(len(fake.calls["sensor_updates"]), updates_after_first)

        omada.devices["s1"][0]["cpuUtil"] = 15
        plugin._poll_once()
        self.assertEqual(fake.sensor(1, "cpu_util").value, 15)
        self.assertEqual(len(fake.calls["sensor_updates"]), updates_after_first + 1)

    def test_poll_ap_details_and_cleanup(self):
        fake = FakePluginClient()
        omada = FakeOmada()
        fake.add_device(
            "AA-BB-CC-DD-EE-FF",
            meta={"site_id": "s1", "mac": "AA-BB-CC-DD-EE-FF", "omada_type": "ap", "is_ap": True},
            online=None,
        )
        omada.devices["s1"] = [{
            "mac": "AA-BB-CC-DD-EE-FF",
            "type": "ap",
            "status": 1,
            "detailStatus": 14,
            "cpuUtil": 3,
            "memUtil": 30,
            "uptime": "0 days 00:44:09",
        }]
        omada.ap_info[("s1", "AA-BB-CC-DD-EE-FF")] = {
            "cpuUtil": 7,
            "memUtil": 44,
            "uptimeLong": 1234,
            "wirelessLinked": True,
            "wirelessUplink": {"name": "Root AP", "rssi": -55, "snr": 31},
        }
        omada.ap_radios[("s1", "AA-BB-CC-DD-EE-FF")] = {
            "wp5g": {
                "actualChannel": "36",
                "txPower": 20,
                "txUtil": 10,
                "rxUtil": 5,
                "interUtil": 2,
                "busyUtil": 7,
            },
        }
        now = [1000.0]
        plugin, _, _ = make_plugin(
            fake, omada, detail_poll_interval=300, poll_interval=60,
        )
        plugin._monotonic = lambda: now[0]

        plugin._poll_once()
        self.assertEqual(fake.sensor(1, "cpu_util").value, 7)
        self.assertEqual(fake.sensor(1, "mem_util").value, 44)
        self.assertEqual(fake.sensor(1, "uptime").value, 1234)
        self.assertEqual(fake.sensor(1, "mesh_rssi").value, -55)
        self.assertEqual(fake.sensor(1, "mesh_snr").value, 31)
        self.assertEqual(fake.sensor(1, "mesh_uplink").value, "Root AP")
        self.assertEqual(fake.sensor(1, "radio_5g_channel").value, 36)
        self.assertEqual(fake.sensor(1, "radio_5g_tx_power").value, 20)
        self.assertEqual(fake.sensor(1, "radio_5g_tx_util").value, 10)
        self.assertEqual(fake.sensor(1, "radio_5g_busy_util").value, 7)
        self.assertIsNone(fake.sensor(1, "radio_2g_channel"))

        # В пределах интервала детальные данные не перезапрашиваются.
        now[0] = 1100.0
        plugin._poll_once()
        self.assertEqual(fake.sensor(1, "radio_5g_channel").value, 36)

        # Наступил новый цикл детального опроса: AP стал проводным, радио 5G пропало.
        now[0] = 1400.0
        omada.ap_info[("s1", "AA-BB-CC-DD-EE-FF")] = {
            "cpuUtil": 8,
            "memUtil": 45,
            "uptimeLong": 1400,
            "wirelessLinked": False,
        }
        omada.ap_radios[("s1", "AA-BB-CC-DD-EE-FF")] = {}
        plugin._poll_once()
        self.assertEqual(fake.sensor(1, "cpu_util").value, 8)
        self.assertIsNone(fake.sensor(1, "mesh_rssi"))
        self.assertIsNone(fake.sensor(1, "radio_5g_channel"))
        removed_caps = {cap for _, caps in fake.calls["removed"] for cap in caps}
        self.assertIn("mesh_rssi", removed_caps)
        self.assertIn("radio_5g_channel", removed_caps)
        self.assertIn("radio_5g_busy_util", removed_caps)
        self.assertIsNotNone(fake.sensor(1, CONTROL_CAPABILITY))

    def test_poll_offline_and_missing_after(self):
        fake = FakePluginClient()
        omada = FakeOmada()
        fake.add_device(
            "AA-BB-CC-DD-EE-FF",
            meta={"site_id": "s1", "mac": "AA-BB-CC-DD-EE-FF", "omada_type": "ap", "is_ap": True},
            online=True,
        )
        omada.devices["s1"] = [{
            "mac": "AA-BB-CC-DD-EE-FF",
            "type": "ap",
            "status": 1,
            "detailStatus": 14,
        }]
        plugin, _, _ = make_plugin(fake, omada, missing_after=2)

        omada.devices["s1"][0]["status"] = 0
        omada.devices["s1"][0]["detailStatus"] = 0
        plugin._poll_once()
        self.assertEqual(fake.calls["offline"], ["AA-BB-CC-DD-EE-FF"])
        self.assertFalse(fake.devices[1].online)

        # Устройство пропало из списка: offline только после missing_after пропусков.
        fake.devices[1].online = True
        omada.devices["s1"] = []
        plugin._poll_once()
        self.assertTrue(fake.devices[1].online)
        plugin._poll_once()
        self.assertFalse(fake.devices[1].online)
        self.assertEqual(len(fake.calls["offline"]), 2)

    def test_poll_transitional_status_keeps_online(self):
        fake = FakePluginClient()
        omada = FakeOmada()
        fake.add_device(
            "AA-BB-CC-DD-EE-FF",
            meta={"site_id": "s1", "omada_type": "ap", "is_ap": True},
            online=True,
        )
        omada.devices["s1"] = [{
            "mac": "AA-BB-CC-DD-EE-FF",
            "type": "ap",
            "status": 0,
            "detailStatus": 13,
        }]
        plugin, _, _ = make_plugin(fake, omada)
        plugin._poll_once()
        self.assertEqual(fake.calls["offline"], [])
        self.assertTrue(fake.devices[1].online)

    def test_poll_api_error_does_not_change_status(self):
        fake = FakePluginClient()
        omada = FakeOmada()
        fake.add_device(
            "AA-BB-CC-DD-EE-FF",
            meta={"site_id": "s1", "omada_type": "ap", "is_ap": True},
            online=True,
        )
        omada.errors["devices:s1"] = OmadaApiError("boom", code=-7132)
        plugin, _, _ = make_plugin(fake, omada)
        plugin._poll_once()
        self.assertEqual(fake.calls["online"], [])
        self.assertEqual(fake.calls["offline"], [])
        self.assertTrue(fake.devices[1].online)

    def test_poll_clients_and_ap_aggregates(self):
        fake = FakePluginClient()
        omada = FakeOmada()
        fake.add_device(
            "AA-BB-CC-DD-EE-FF",
            meta={"site_id": "s1", "mac": "AA-BB-CC-DD-EE-FF", "omada_type": "ap", "is_ap": True},
            online=True,
        )
        fake.add_device(
            "client:s1:11-22-33-44-55-66",
            meta={"site_id": "s1", "kind": "client", "mac": "11-22-33-44-55-66"},
            online=None,
        )
        omada.devices["s1"] = [{
            "mac": "AA-BB-CC-DD-EE-FF",
            "type": "ap",
            "status": 1,
            "detailStatus": 14,
        }]
        omada.clients["s1"] = [{
            "mac": "11-22-33-44-55-66",
            "name": "Phone",
            "wireless": True,
            "active": True,
            "signalLevel": 80,
            "rssi": -60,
            "snr": 30,
            "ssid": "Home",
            "apName": "Office AP",
            "apMac": "AA-BB-CC-DD-EE-FF",
            "radioId": 1,
            "channel": 36,
            "wifiMode": 5,
            "rxRate": 866000,
            "txRate": 433500,
            "ip": "192.168.1.100",
            "uptime": 300,
        }]
        plugin, _, _ = make_plugin(fake, omada, include_clients=True, missing_after=2)

        plugin._poll_once()
        ap_id = 1
        client_id = 2
        self.assertEqual(fake.sensor(ap_id, "clients_count").value, 1)
        self.assertEqual(fake.sensor(ap_id, "clients_signal_avg").value, 80.0)
        self.assertEqual(fake.sensor(ap_id, "clients_rssi_avg").value, -60.0)
        self.assertEqual(fake.sensor(ap_id, "clients_rssi_min").value, -60.0)

        self.assertEqual(fake.sensor(client_id, "signal_level").value, 80)
        self.assertEqual(fake.sensor(client_id, "signal_rssi").value, -60)
        self.assertEqual(fake.sensor(client_id, "signal_snr").value, 30)
        self.assertEqual(fake.sensor(client_id, "network_ssid").value, "Home")
        self.assertEqual(fake.sensor(client_id, "network_ap").value, "Office AP")
        self.assertEqual(fake.sensor(client_id, "network_band").value, "5 GHz")
        self.assertEqual(fake.sensor(client_id, "network_channel").value, 36)
        self.assertAlmostEqual(fake.sensor(client_id, "network_rx_rate").value, 866.0)
        self.assertIn("client:s1:11-22-33-44-55-66", fake.calls["online"])

        # Клиент пропал из списка: offline после missing_after, AP-агрегат стал 0.
        omada.clients["s1"] = []
        plugin._poll_once()
        self.assertTrue(fake.devices[client_id].online)
        plugin._poll_once()
        self.assertFalse(fake.devices[client_id].online)
        self.assertEqual(fake.sensor(ap_id, "clients_count").value, 0)
        self.assertIsNone(fake.sensor(ap_id, "clients_signal_avg"))

    def test_poll_clients_permission_error_keeps_client_status(self):
        fake = FakePluginClient()
        omada = FakeOmada()
        fake.add_device(
            "client:s1:11-22-33-44-55-66",
            meta={"site_id": "s1", "kind": "client", "mac": "11-22-33-44-55-66"},
            online=True,
        )
        omada.devices["s1"] = []
        omada.errors["clients:s1"] = OmadaApiError("no access", code=-1007)
        plugin, _, _ = make_plugin(fake, omada, include_clients=True)
        plugin._poll_once()
        self.assertEqual(fake.calls["offline"], [])
        self.assertTrue(fake.devices[1].online)


class OmadaCommandsTest(unittest.TestCase):
    def _device(self, fake, **meta):
        base = {"site_id": "s1", "mac": "AA-BB-CC-DD-EE-FF"}
        base.update(meta)
        return fake.add_device("AA-BB-CC-DD-EE-FF", meta=base, online=True)

    def test_locate_toggle_and_auto_stop(self):
        fake = FakePluginClient()
        omada = FakeOmada()
        self._device(fake)
        plugin, _, _ = make_plugin(fake, omada, locate_seconds=30)

        self.assertTrue(plugin.locate("AA-BB-CC-DD-EE-FF"))
        self.assertEqual(omada.calls["locate"], [("s1", "AA-BB-CC-DD-EE-FF", True)])
        self.assertTrue(plugin.locate("AA-BB-CC-DD-EE-FF"))
        self.assertEqual(omada.calls["locate"][-1], ("s1", "AA-BB-CC-DD-EE-FF", False))

        self.assertTrue(plugin.locate("AA-BB-CC-DD-EE-FF"))
        self.assertTrue(plugin._locate_on["AA-BB-CC-DD-EE-FF"])
        plugin._auto_stop_locate("AA-BB-CC-DD-EE-FF")
        self.assertEqual(omada.calls["locate"][-1], ("s1", "AA-BB-CC-DD-EE-FF", False))
        self.assertNotIn("AA-BB-CC-DD-EE-FF", plugin._locate_on)
        plugin._cancel_all_locate_timers()

    def test_locate_errors_and_client(self):
        fake = FakePluginClient()
        omada = FakeOmada()
        self._device(fake)
        fake.add_device(
            "client:s1:11-22-33-44-55-66",
            meta={"site_id": "s1", "kind": "client", "mac": "11-22-33-44-55-66"},
        )
        plugin, _, _ = make_plugin(fake, omada)
        self.assertFalse(plugin.locate("client:s1:11-22-33-44-55-66"))
        self.assertFalse(plugin.locate("unknown"))
        omada.errors["locate"] = OmadaApiError("offline", code=-39005)
        self.assertFalse(plugin.locate("AA-BB-CC-DD-EE-FF"))
        plugin._cancel_all_locate_timers()

    def test_reboot_sensor_command_and_grace(self):
        fake = FakePluginClient()
        omada = FakeOmada()
        self._device(fake, omada_type="ap", is_ap=True)
        omada.devices["s1"] = [{
            "mac": "AA-BB-CC-DD-EE-FF",
            "type": "ap",
            "status": 1,
            "detailStatus": 14,
        }]
        now = [1000.0]
        plugin, _, _ = make_plugin(fake, omada, poll_interval=60)
        plugin._monotonic = lambda: now[0]
        plugin._poll_once()
        reboot_sensor = fake.sensor(1, CONTROL_CAPABILITY)
        self.assertIsNotNone(reboot_sensor)

        reboot_sensor.device = fake.get_device_by_external_id("AA-BB-CC-DD-EE-FF")
        self.assertTrue(plugin.set_sensor_value(reboot_sensor, True))
        self.assertEqual(omada.calls["reboot"], [("s1", "AA-BB-CC-DD-EE-FF")])
        self.assertFalse(reboot_sensor.value)
        self.assertEqual(fake.sensor(1, CONTROL_CAPABILITY).value, False)
        self.assertIn("AA-BB-CC-DD-EE-FF", plugin._busy_until)

        # Пока идёт grace-период, отключение при перезагрузке не переводит в offline.
        omada.devices["s1"][0]["status"] = 0
        omada.devices["s1"][0]["detailStatus"] = 13
        plugin._poll_once()
        self.assertEqual(fake.calls["offline"], [])
        self.assertTrue(fake.devices[1].online)

        # После истечения grace disconnected переводит устройство в offline.
        now[0] = plugin._busy_until["AA-BB-CC-DD-EE-FF"] + 1
        omada.devices["s1"][0]["detailStatus"] = 0
        plugin._poll_once()
        self.assertEqual(fake.calls["offline"], ["AA-BB-CC-DD-EE-FF"])

    def test_reboot_failure_resets_sensor(self):
        fake = FakePluginClient()
        omada = FakeOmada()
        self._device(fake)
        plugin, _, _ = make_plugin(fake, omada)
        sensor = SensorDTO(
            id=501,
            device_id=1,
            type=DeviceSensorTypeEnum.SWITCH,
            capability=CONTROL_CAPABILITY,
            identifier=CONTROL_CAPABILITY,
            value=True,
            device=fake.get_device_by_external_id("AA-BB-CC-DD-EE-FF"),
        )
        fake.devices[1].sensors.append(sensor)
        omada.errors["reboot"] = OmadaApiError("not connected", code=-39007)
        self.assertFalse(plugin.set_sensor_value(sensor, True))
        self.assertFalse(fake._find_sensor(501).value)
        self.assertNotIn("AA-BB-CC-DD-EE-FF", plugin._busy_until)

    def test_reboot_ignores_readonly_and_clients(self):
        fake = FakePluginClient()
        omada = FakeOmada()
        self._device(fake)
        fake.add_device(
            "client:s1:11-22-33-44-55-66",
            meta={"site_id": "s1", "kind": "client", "mac": "11-22-33-44-55-66"},
        )
        plugin, _, _ = make_plugin(fake, omada)
        readonly = SensorDTO(
            id=1, device_id=1, capability="cpu_util", identifier="cpu_util", value=3,
            device=fake.get_device_by_external_id("AA-BB-CC-DD-EE-FF"),
        )
        self.assertFalse(plugin.set_sensor_value(readonly, 10))
        client_reboot = SensorDTO(
            id=2, device_id=2, capability=CONTROL_CAPABILITY, identifier=CONTROL_CAPABILITY,
            value=True,
            device=fake.get_device_by_external_id("client:s1:11-22-33-44-55-66"),
        )
        self.assertFalse(plugin.set_sensor_value(client_reboot, True))
        self.assertEqual(omada.calls["reboot"], [])

    def test_reboot_false_just_resets_sensor(self):
        fake = FakePluginClient()
        omada = FakeOmada()
        self._device(fake)
        plugin, _, _ = make_plugin(fake, omada)
        sensor = SensorDTO(
            id=501, device_id=1, type=DeviceSensorTypeEnum.SWITCH,
            capability=CONTROL_CAPABILITY, identifier=CONTROL_CAPABILITY, value=True,
            device=fake.get_device_by_external_id("AA-BB-CC-DD-EE-FF"),
        )
        fake.devices[1].sensors.append(sensor)
        self.assertTrue(plugin.set_sensor_value(sensor, False))
        self.assertFalse(fake._find_sensor(501).value)
        self.assertEqual(omada.calls["reboot"], [])


if __name__ == "__main__":
    unittest.main()
