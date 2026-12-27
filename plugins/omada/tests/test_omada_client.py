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
"""Юнит-тесты OmadaClient (без реальной сети)."""

import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path

PLUGINS_DIR = Path(__file__).resolve().parents[2]
if str(PLUGINS_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGINS_DIR))

from omada.classes.omada_client import (  # noqa: E402
    OmadaApiError,
    OmadaAuthError,
    OmadaClient,
    OmadaConfigError,
    OmadaConnectionError,
    OmadaRateLimitError,
    _is_local_base_url,
    describe_omada_error,
)


class FakeResponse:
    def __init__(self, status: int, payload):
        self.status = status
        if isinstance(payload, bytes):
            self._body = payload
        else:
            self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeOpener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        item = self.responses.pop(0)
        if callable(item):
            item = item(request)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, tuple):
            status, payload = item
        else:
            status, payload = 200, item
        if status >= 400:
            body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
            raise urllib.error.HTTPError(
                request.full_url, status, "error", {}, io.BytesIO(body)
            )
        return FakeResponse(status, payload)


def make_client(responses, **kwargs):
    opener = FakeOpener(responses)
    options = dict(
        base_url="https://192.168.1.10:8043",
        omadac_id="omadac-1",
        auth_mode="api_key",
        api_key="AK-test",
        opener=opener,
        min_interval=0,
        backoff_base=0.01,
        sleep=kwargs.pop("sleep", lambda _: None),
        monotonic=kwargs.pop("monotonic", lambda: 1000.0),
    )
    options.update(kwargs)
    client = OmadaClient(**options)
    return client, opener


class OmadaClientConfigTest(unittest.TestCase):
    def test_config_validation(self):
        with self.assertRaises(OmadaConfigError):
            OmadaClient("", "id", auth_mode="api_key", api_key="AK")
        with self.assertRaises(OmadaConfigError):
            OmadaClient("ftp://host", "id", auth_mode="api_key", api_key="AK")
        with self.assertRaises(OmadaConfigError):
            OmadaClient("https://host", "", auth_mode="api_key", api_key="AK")
        with self.assertRaises(OmadaConfigError):
            OmadaClient("https://host", "id", auth_mode="api_key", api_key="")
        with self.assertRaises(OmadaConfigError):
            OmadaClient("https://host", "id", auth_mode="client_credentials", client_id="x")
        with self.assertRaises(OmadaConfigError):
            OmadaClient("https://host", "id", auth_mode="client_credentials", client_secret="y")

    def test_local_url_detection(self):
        self.assertTrue(_is_local_base_url("https://192.168.88.14:8043"))
        self.assertTrue(_is_local_base_url("https://127.0.0.1:8043"))
        self.assertTrue(_is_local_base_url("https://localhost:8043"))
        self.assertFalse(_is_local_base_url("https://euw1-omada-northbound.tplinkcloud.com"))


class OmadaClientApiKeyTest(unittest.TestCase):
    def test_api_key_header_and_pagination(self):
        client, opener = make_client([
            {"errorCode": 0, "result": {"totalRows": 2, "data": [{"siteId": "s1"}]}},
            {"errorCode": 0, "result": {"totalRows": 2, "data": [{"siteId": "s2"}]}},
        ])
        sites = client.get_sites()
        self.assertEqual([s["siteId"] for s in sites], ["s1", "s2"])
        self.assertEqual(len(opener.requests), 2)
        first = opener.requests[0]
        self.assertIn("/openapi/v1/omadac-1/sites?", first.full_url)
        self.assertIn("page=1", first.full_url)
        self.assertIn("pageSize=200", first.full_url)
        self.assertEqual(first.get_header("Authorization"), "Bearer AK-test")
        self.assertIn("page=2", opener.requests[1].full_url)

    def test_get_devices_and_clients_site_paths(self):
        client, opener = make_client([
            {"errorCode": 0, "result": {"totalRows": 1, "data": [{"mac": "AA-BB-CC-DD-EE-FF"}]}},
            {"errorCode": 0, "result": {"totalRows": 1, "data": [{"mac": "11-22-33-44-55-66"}]}},
        ])
        devices = client.get_devices("site-1")
        clients = client.get_clients("site-1")
        self.assertEqual(devices[0]["mac"], "AA-BB-CC-DD-EE-FF")
        self.assertEqual(clients[0]["mac"], "11-22-33-44-55-66")
        self.assertIn("/sites/site-1/devices?", opener.requests[0].full_url)
        self.assertIn("/sites/site-1/clients?", opener.requests[1].full_url)


class OmadaClientCredentialsTest(unittest.TestCase):
    def test_token_cached_and_used_with_access_token_prefix(self):
        client, opener = make_client(
            [
                {"errorCode": 0, "result": {"accessToken": "AT-1", "expiresIn": 7200}},
                {"errorCode": 0, "result": {"totalRows": 0, "data": [{"siteId": "s1"}]}},
                {"errorCode": 0, "result": {"totalRows": 0, "data": []}},
            ],
            auth_mode="client_credentials",
            client_id="cid",
            client_secret="csecret",
            api_key=None,
        )
        client.get_sites()
        client.get_devices("s1")
        self.assertEqual(len(opener.requests), 3)
        token_request = opener.requests[0]
        self.assertIn("/openapi/authorize/token?", token_request.full_url)
        self.assertIn("grant_type=client_credentials", token_request.full_url)
        body = json.loads(token_request.data.decode("utf-8"))
        self.assertEqual(body, {
            "omadacId": "omadac-1",
            "client_id": "cid",
            "client_secret": "csecret",
        })
        self.assertEqual(opener.requests[1].get_header("Authorization"), "AccessToken=AT-1")
        self.assertEqual(opener.requests[2].get_header("Authorization"), "AccessToken=AT-1")

    def test_reauth_on_expired_token_error_code(self):
        client, opener = make_client(
            [
                {"errorCode": 0, "result": {"accessToken": "AT-1", "expiresIn": 7200}},
                {"errorCode": -44112, "msg": "The access token has expired"},
                {"errorCode": 0, "result": {"accessToken": "AT-2", "expiresIn": 7200}},
                {"errorCode": 0, "result": {"totalRows": 0, "data": [{"siteId": "s1"}]}},
            ],
            auth_mode="client_credentials",
            client_id="cid",
            client_secret="csecret",
            api_key=None,
        )
        sites = client.get_sites()
        self.assertEqual(sites, [{"siteId": "s1"}])
        self.assertEqual(len(opener.requests), 4)
        self.assertEqual(opener.requests[3].get_header("Authorization"), "AccessToken=AT-2")

    def test_invalid_credentials_error(self):
        client, _ = make_client(
            [{"errorCode": -44106, "msg": "The client id or client secret is invalid"}],
            auth_mode="client_credentials",
            client_id="bad",
            client_secret="bad",
            api_key=None,
        )
        with self.assertRaises(OmadaAuthError) as ctx:
            client.get_sites()
        self.assertEqual(ctx.exception.code, -44106)
        self.assertEqual(describe_omada_error(ctx.exception), "Invalid Omada Client ID or Client Secret")


class OmadaClientErrorsTest(unittest.TestCase):
    def test_rate_limit_retry_and_backoff(self):
        sleeps = []
        client, opener = make_client(
            [
                {"errorCode": -7132, "msg": "Too many requests"},
                {"errorCode": 0, "result": {"totalRows": 0, "data": []}},
            ],
            sleep=sleeps.append,
            backoff_base=0.25,
        )
        self.assertEqual(client.get_sites(), [])
        self.assertEqual(len(opener.requests), 2)
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 0.25)

    def test_rate_limit_exhausted(self):
        client, opener = make_client(
            [
                {"errorCode": -7132, "msg": "Too many requests"},
                {"errorCode": -7132, "msg": "Too many requests"},
                {"errorCode": -7132, "msg": "Too many requests"},
                {"errorCode": -7132, "msg": "Too many requests"},
            ],
            max_retries=2,
        )
        with self.assertRaises(OmadaRateLimitError):
            client.get_sites()
        self.assertEqual(len(opener.requests), 3)

    def test_http_error_body_parsing(self):
        client, _ = make_client([
            (401, {"errorCode": -44113, "msg": "Invalid access token"}),
            {"errorCode": 0, "result": {"totalRows": 0, "data": []}},
        ])
        # В режиме API Key переавторизации нет — сразу OmadaAuthError.
        with self.assertRaises(OmadaAuthError):
            client.get_sites()

    def test_api_error_and_describe(self):
        client, _ = make_client([
            {"errorCode": -1007, "msg": "No permission"},
            {"errorCode": -39007, "msg": "Device is not connected"},
        ])
        with self.assertRaises(OmadaApiError) as ctx:
            client.get_sites()
        self.assertEqual(ctx.exception.code, -1007)
        self.assertEqual(
            describe_omada_error(ctx.exception),
            "The Omada Credential has insufficient permissions",
        )
        with self.assertRaises(OmadaApiError) as ctx2:
            client.reboot_device("s1", "AA-BB-CC-DD-EE-FF")
        self.assertEqual(ctx2.exception.code, -39007)
        self.assertIn("-39007", describe_omada_error(ctx2.exception))
        self.assertIn("Device is not connected", describe_omada_error(ctx2.exception))

    def test_connection_error(self):
        client, _ = make_client([urllib.error.URLError("timed out")])
        with self.assertRaises(OmadaConnectionError) as ctx:
            client.get_sites()
        self.assertIn("Cannot connect to Omada controller", str(ctx.exception))

    def test_locate_and_reboot_requests(self):
        client, opener = make_client([
            {"errorCode": 0, "result": None},
            {"errorCode": 0, "result": None},
            {"errorCode": 0, "result": None},
        ])
        client.locate_device("site-1", "AA-BB-CC-DD-EE-FF", True)
        client.locate_device("site-1", "AA-BB-CC-DD-EE-FF", False)
        client.reboot_device("site-1", "AA-BB-CC-DD-EE-FF")

        first = opener.requests[0]
        self.assertEqual(first.get_method(), "POST")
        self.assertIn("/sites/site-1/devices/AA-BB-CC-DD-EE-FF/locate", first.full_url)
        self.assertEqual(
            json.loads(first.data.decode("utf-8")),
            {"locateEnable": True, "portList": []},
        )
        second = json.loads(opener.requests[1].data.decode("utf-8"))
        self.assertEqual(second["locateEnable"], False)
        third = opener.requests[2]
        self.assertEqual(third.get_method(), "POST")
        self.assertIn("/sites/site-1/devices/AA-BB-CC-DD-EE-FF/reboot", third.full_url)
        self.assertEqual(json.loads(third.data.decode("utf-8")), {})

    def test_ap_info_and_radios_paths(self):
        client, opener = make_client([
            {"errorCode": 0, "result": {"mac": "AA-BB-CC-DD-EE-FF"}},
            {"errorCode": 0, "result": {"wp5g": {}}},
        ])
        self.assertEqual(client.get_ap_info("s1", "AA-BB-CC-DD-EE-FF")["mac"], "AA-BB-CC-DD-EE-FF")
        self.assertIn("wp5g", client.get_ap_radios("s1", "AA-BB-CC-DD-EE-FF"))
        self.assertIn("/sites/s1/aps/AA-BB-CC-DD-EE-FF", opener.requests[0].full_url)
        self.assertIn("/sites/s1/aps/AA-BB-CC-DD-EE-FF/radios", opener.requests[1].full_url)


if __name__ == "__main__":
    unittest.main()
