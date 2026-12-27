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
"""Юнит-тесты маппера Omada -> сенсоры UMNI."""

import sys
import unittest
from pathlib import Path

PLUGINS_DIR = Path(__file__).resolve().parents[2]
if str(PLUGINS_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGINS_DIR))

from umni_plugin_sdk import DeviceSensorTypeEnum  # noqa: E402

from omada.classes.omada_mapper import (  # noqa: E402
    CONTROL_CAPABILITY,
    build_client_sensors,
    build_device_sensors,
    client_external_id,
    client_mac_from_external_id,
    client_site_from_external_id,
    is_ap_type,
    is_client_external_id,
    is_device_online,
    is_supported_type,
    is_transitional_status,
    normalize_mac,
    parse_uptime,
    scan_name,
    short_mac,
    summarize_clients,
)


def by_capability(specs):
    return {spec.capability: spec for spec in specs}


class MapperHelpersTest(unittest.TestCase):
    def test_normalize_mac_and_names(self):
        self.assertEqual(normalize_mac("aabbccddeeff"), "AA-BB-CC-DD-EE-FF")
        self.assertEqual(normalize_mac("aa:bb:cc:dd:ee:ff"), "AA-BB-CC-DD-EE-FF")
        self.assertEqual(normalize_mac(""), "")
        self.assertEqual(short_mac("AA:BB:CC:DD:EE:FF"), "DDEEFF")
        self.assertEqual(scan_name("Office AP", "AA-BB-CC-DD-EE-FF"), "Office AP (DDEEFF)")
        self.assertEqual(scan_name("", "AA-BB-CC-DD-EE-FF", "Omada device"), "Omada device (DDEEFF)")
        self.assertEqual(scan_name("", "", "fallback"), "fallback")

    def test_client_external_id_helpers(self):
        ext = client_external_id("site-1", "aa:bb:cc:dd:ee:ff")
        self.assertEqual(ext, "client:site-1:AA-BB-CC-DD-EE-FF")
        self.assertTrue(is_client_external_id(ext))
        self.assertFalse(is_client_external_id("AA-BB-CC-DD-EE-FF"))
        self.assertEqual(client_mac_from_external_id(ext), "AA-BB-CC-DD-EE-FF")
        self.assertEqual(client_site_from_external_id(ext), "site-1")

    def test_parse_uptime(self):
        self.assertEqual(parse_uptime(120), 120)
        self.assertEqual(parse_uptime("120"), 120)
        self.assertEqual(parse_uptime("0 days 00:44:09"), 2649)
        self.assertEqual(parse_uptime("1 day 02:00:00"), 93600)
        self.assertEqual(parse_uptime("1 day 2 hours 3 minutes"), 86400 + 2 * 3600 + 3 * 60)
        self.assertEqual(parse_uptime("4day(s) 9h 52m 53s"), 4 * 86400 + 9 * 3600 + 52 * 60 + 53)

    def test_parse_uptime_invalid(self):
        self.assertIsNone(parse_uptime(None))
        self.assertIsNone(parse_uptime(True))
        self.assertIsNone(parse_uptime("n/a"))

    def test_online_and_transitional_status(self):
        self.assertTrue(is_device_online({"status": 1}))
        self.assertTrue(is_device_online({"detailStatus": 14}))
        self.assertTrue(is_device_online({"detailStatus": 15}))
        self.assertTrue(is_device_online({"statusCategory": 1, "status": 0}))
        self.assertFalse(is_device_online({"status": 0}))
        self.assertFalse(is_device_online({"detailStatus": 0, "status": 1}))
        self.assertFalse(is_device_online({"statusCategory": 0, "status": 1}))
        self.assertFalse(is_device_online(None))
        self.assertTrue(is_transitional_status({"detailStatus": 13}))
        self.assertTrue(is_transitional_status({"status": 2}))
        self.assertFalse(is_transitional_status({"detailStatus": 0}))

    def test_type_helpers(self):
        self.assertTrue(is_ap_type("AP"))
        self.assertTrue(is_ap_type("eap"))
        self.assertFalse(is_ap_type("switch"))
        self.assertTrue(is_supported_type("ap"))
        self.assertTrue(is_supported_type(""))
        self.assertFalse(is_supported_type("olt"))


class DeviceSensorsTest(unittest.TestCase):
    def test_build_device_sensors_overview_and_radios(self):
        info = {
            "mac": "AA-BB-CC-DD-EE-FF",
            "name": "Office AP",
            "type": "ap",
            "status": 1,
            "detailStatus": 14,
            "cpuUtil": 3,
            "memUtil": 30,
            "uptime": "0 days 00:44:09",
            "ip": "192.168.1.50",
            "modelName": "EAP670",
            "firmwareVersion": "1.2.3",
        }
        overview = {
            "cpuUtil": 7,
            "memUtil": 44,
            "uptimeLong": 1234,
            "wirelessLinked": True,
            "wirelessUplink": {"name": "Root AP", "rssi": -55, "snr": 31},
        }
        radios = {
            "wp2g": {
                "actualChannel": "11  / 2462MHz",
                "bandWidth": "20MHz",
                "txPower": 20,
                "maxTxRate": 574,
                "txUtil": 11,
                "rxUtil": 7,
                "interUtil": 2,
                "busyUtil": 18,
            },
            "wp5g": {
                "actualChannel": "36/5180MHz",
                "txPower": 23,
                "txUtil": 0,
                "rxUtil": 0,
                "interUtil": 0,
            },
        }
        stats = {
            "count": 2,
            "signal_avg": 77.5,
            "rssi_avg": -62.5,
            "rssi_min": -70.0,
        }
        specs = by_capability(build_device_sensors(info, {}, overview, radios, stats))

        self.assertEqual(specs["cpu_util"].value, 7)
        self.assertEqual(specs["cpu_util"].unit, "%")
        self.assertEqual(specs["mem_util"].value, 44)
        self.assertEqual(specs["uptime"].value, 1234)
        self.assertEqual(specs["mesh_rssi"].value, -55)
        self.assertEqual(specs["mesh_rssi"].unit, "dBm")
        self.assertEqual(specs["mesh_snr"].value, 31)
        self.assertEqual(specs["mesh_uplink"].value, "Root AP")
        self.assertEqual(specs["mesh_uplink"].sensor_type, DeviceSensorTypeEnum.STRING)

        self.assertEqual(specs["radio_2g_channel"].value, 11)
        self.assertEqual(specs["radio_2g_channel"].sensor_type, DeviceSensorTypeEnum.NUMBER)
        self.assertEqual(specs["radio_2g_bandwidth"].value, "20MHz")
        self.assertEqual(specs["radio_2g_tx_power"].value, 20)
        self.assertEqual(specs["radio_2g_max_tx_rate"].unit, "Mbit/s")
        self.assertEqual(specs["radio_2g_tx_util"].value, 11)
        self.assertEqual(specs["radio_2g_busy_util"].value, 18)
        self.assertEqual(specs["radio_5g_channel"].value, 36)
        self.assertEqual(specs["radio_5g_channel"].sensor_type, DeviceSensorTypeEnum.NUMBER)
        self.assertNotIn("radio_5g_busy_util", specs)
        self.assertNotIn("radio_6g_channel", specs)

        self.assertEqual(specs["clients_count"].value, 2)
        self.assertEqual(specs["clients_signal_avg"].value, 77.5)
        self.assertEqual(specs["clients_rssi_avg"].value, -62.5)
        self.assertEqual(specs["clients_rssi_min"].value, -70.0)

        reboot = specs[CONTROL_CAPABILITY]
        self.assertEqual(reboot.sensor_type, DeviceSensorTypeEnum.SWITCH)
        self.assertEqual(reboot.name, "Reboot")
        self.assertFalse(reboot.value)

    def test_build_device_sensors_legacy_overview_keys(self):
        info = {"cpuUtil": 1, "memUtil": 2, "uptime": "bad"}
        overview = {
            "memoryUtil": 25,
            "wirelessLinked": True,
            "wireless uplink info": {"name": "Root", "rssi": -60, "snr": 20},
        }
        specs = by_capability(build_device_sensors(info, {}, overview, None, None))
        self.assertEqual(specs["mem_util"].value, 25)
        self.assertEqual(specs["mesh_rssi"].value, -60)
        self.assertEqual(specs["mesh_uplink"].value, "Root")
        self.assertNotIn("uptime", specs)
        self.assertEqual(specs["cpu_util"].value, 1)

    def test_wired_overview_has_no_mesh_sensors(self):
        overview = {"wirelessLinked": False, "cpuUtil": 2}
        specs = by_capability(build_device_sensors({"cpuUtil": 2}, {}, overview, {}, None))
        self.assertNotIn("mesh_rssi", specs)
        self.assertIn(CONTROL_CAPABILITY, specs)

    def test_summarize_clients(self):
        stats = summarize_clients([
            {"wireless": True, "active": True, "signalLevel": 80, "rssi": -60},
            {"wireless": True, "active": True, "signalLevel": 70, "rssi": -70},
            {"wireless": True, "active": False, "signalLevel": 10, "rssi": -90},
            "bad",
        ])
        self.assertEqual(stats["count"], 2)
        self.assertEqual(stats["signal_avg"], 75.0)
        self.assertEqual(stats["rssi_avg"], -65.0)
        self.assertEqual(stats["rssi_min"], -70.0)

        empty = summarize_clients([{"wireless": True, "active": True, "rssi": 0}])
        self.assertEqual(empty["count"], 1)
        self.assertIsNone(empty["signal_avg"])
        self.assertIsNone(empty["rssi_avg"])
        self.assertIsNone(empty["rssi_min"])


class ClientSensorsTest(unittest.TestCase):
    def test_wireless_client_sensors(self):
        info = {
            "mac": "11-22-33-44-55-66",
            "name": "Phone",
            "wireless": True,
            "active": True,
            "signalLevel": 82,
            "rssi": -58,
            "snr": 35,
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
        }
        specs = by_capability(build_client_sensors(info))
        self.assertEqual(specs["signal_level"].value, 82)
        self.assertEqual(specs["signal_level"].unit, "%")
        self.assertEqual(specs["signal_rssi"].value, -58)
        self.assertEqual(specs["signal_snr"].value, 35)
        self.assertEqual(specs["network_ssid"].value, "Home")
        self.assertEqual(specs["network_ap"].value, "Office AP")
        self.assertEqual(specs["network_band"].value, "5 GHz")
        self.assertEqual(specs["network_channel"].value, 36)
        self.assertEqual(specs["network_wifi_mode"].value, "11ac")
        self.assertAlmostEqual(specs["network_rx_rate"].value, 866.0)
        self.assertEqual(specs["network_rx_rate"].unit, "Mbit/s")
        self.assertAlmostEqual(specs["network_tx_rate"].value, 433.5)
        self.assertEqual(specs["network_connection"].value, "Wireless")
        self.assertEqual(specs["network_ip"].value, "192.168.1.100")
        self.assertEqual(specs["network_uptime"].value, 300)
        self.assertNotIn("network_device", specs)

    def test_wired_client_sensors(self):
        info = {
            "mac": "11-22-33-44-55-66",
            "wireless": False,
            "active": True,
            "ip": "192.168.1.101",
            "switchName": "Core Switch",
            "port": 7,
            "vid": 20,
            "rssi": 0,
        }
        specs = by_capability(build_client_sensors(info))
        self.assertEqual(specs["network_connection"].value, "Wired")
        self.assertEqual(specs["network_device"].value, "Core Switch")
        self.assertEqual(specs["network_port"].value, 7)
        self.assertEqual(specs["network_vlan"].value, 20)
        self.assertNotIn("signal_level", specs)
        self.assertNotIn("signal_rssi", specs)


if __name__ == "__main__":
    unittest.main()
