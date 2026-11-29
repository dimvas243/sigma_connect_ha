"""Power scraper regression tests (requests and beautifulsoup4 required)."""
import sys
import types
from pathlib import Path
import unittest
from unittest.mock import patch, Mock

package = types.ModuleType("sigma_power_test_package")
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components/sigma_connect_ha")]
sys.modules[package.__name__] = package

from sigma_power_test_package.http_power import parse_power, HttpPowerClient
from sigma_power_test_package.sigma_client import SigmaClient


class PowerTests(unittest.TestCase):
    def test_power_on(self):
        self.assertEqual(parse_power("Μπαταρία: 13.8 Volt\nΠαροχή 230V: ΝΑΙ"),
                         {"battery_volt": 13.8, "ac_power": True})

    def test_power_off_and_decimal_comma(self):
        self.assertEqual(parse_power("Μπαταρία: 12,4 Volt\nΠαροχή 230V: ΟΧΙ"),
                         {"battery_volt": 12.4, "ac_power": False})

    def test_missing_fields(self):
        self.assertEqual(parse_power("login"), {"battery_volt": None, "ac_power": None})
        self.assertIs(parse_power("Παροχή 230V: OXI")["ac_power"], False)

    def test_session_closed_after_success(self):
        client = HttpPowerClient("http://example.invalid", "user", "pass", "1234", None, False)
        with patch.object(SigmaClient._submit_login, "__wrapped__", Mock()) as login, \
             patch.object(SigmaClient._submit_pin, "__wrapped__", Mock()) as pin, \
             patch.object(SigmaClient.select_partition, "__wrapped__", Mock()) as select, \
             patch.object(client, "_extract_zones_url", return_value="zones.html"), \
             patch.object(client.session, "get") as get, \
             patch.object(client.session, "close") as close, \
             patch.object(client, "logout"):
            get.return_value.text = "<p>Μπαταρία: 13.8 Volt</p><p>Παροχή 230V: ΝΑΙ</p>"
            self.assertEqual(client.read_power()["battery_volt"], 13.8)
            login.assert_called_once_with(client)
            pin.assert_called_once_with(client)
            select.assert_called_once_with(client, "1")
            close.assert_called_once()

    def test_login_failure_does_not_retry_or_submit_pin(self):
        client = HttpPowerClient("http://example.invalid", "user", "pass", "1234", None, False)
        with patch.object(SigmaClient._submit_login, "__wrapped__", Mock(side_effect=ValueError)) as login, \
             patch.object(SigmaClient._submit_pin, "__wrapped__", Mock()) as pin, \
             patch.object(client.session, "close") as close:
            with self.assertRaises(ValueError):
                client.read_power()
            login.assert_called_once()
            pin.assert_not_called()
            close.assert_called_once()

class AdditionalPowerTests(unittest.TestCase):
    def test_public_reader_disables_analytics(self):
        from sigma_power_test_package import http_power
        with patch.object(http_power, "HttpPowerClient") as factory:
            factory.return_value.read_power.return_value = {"battery_volt": 13.8, "ac_power": True}
            self.assertEqual(http_power.read_http_power("http://example.invalid", "user", "pass", "1234")["battery_volt"], 13.8)
            factory.assert_called_once_with("http://example.invalid", "user", "pass", "1234", None, send_analytics=False)

    def test_get_soup_and_missing_power_response(self):
        client = HttpPowerClient("http://example.invalid", "user", "pass", "1234", None, False)
        with patch.object(client.session, "get") as get:
            get.return_value.text = "<p>login</p>"
            self.assertEqual(client._get_soup("/login.html").get_text(), "login")
            get.assert_called_once_with("http://example.invalid/login.html", timeout=5)
        with patch.object(SigmaClient._submit_login, "__wrapped__", Mock()), \
             patch.object(SigmaClient._submit_pin, "__wrapped__", Mock()), \
             patch.object(SigmaClient.select_partition, "__wrapped__", Mock()), \
             patch.object(client, "_extract_zones_url", return_value="zones.html"), \
             patch.object(client.session, "get") as get, \
             patch.object(client.session, "close") as close, \
             patch.object(client, "logout") as logout, \
             patch("sigma_power_test_package.http_power.time.sleep"):
            get.return_value.text = "<p>login</p>"
            with self.assertRaisesRegex(ValueError, "Power readings missing"):
                client.read_power()
            self.assertEqual(get.call_count, 3)
            logout.assert_called_once()
            close.assert_called_once()



class PanelMetadataTests(unittest.TestCase):
    def test_login_page_metadata(self):
        from bs4 import BeautifulSoup
        client = HttpPowerClient("http://example.invalid", "user", "pass", "1234", None, False)
        try:
            client._read_panel_info(BeautifulSoup(
                "<p>AEOLUS v12.0</p><p>Ixion Ver: 1.3.9</p>", "html.parser"))
            self.assertEqual(client.panel_info, {
                "model": "AEOLUS", "sw_version": "12.0", "hw_version": "Ixion 1.3.9"})
        finally:
            client.session.close()

    def test_unknown_metadata_not_invented(self):
        from bs4 import BeautifulSoup
        client = HttpPowerClient("http://example.invalid", "user", "pass", "1234", None, False)
        try:
            client._read_panel_info(BeautifulSoup("<p>Login</p>", "html.parser"))
            self.assertEqual(client.panel_info, {})
        finally:
            client.session.close()


class PowerRetryTests(unittest.TestCase):
    def test_incomplete_page_then_success_without_reauthentication(self):
        client = HttpPowerClient("http://example.invalid", "user", "pass", "1234", None, False)
        incomplete = Mock(text="<p>Loading</p>")
        complete = Mock(text="<p>Μπαταρία: 13.8 Volt</p><p>Παροχή 230V: ΝΑΙ</p>")
        with patch.object(SigmaClient._submit_login, "__wrapped__", Mock()) as login, \
             patch.object(SigmaClient._submit_pin, "__wrapped__", Mock()) as pin, \
             patch.object(SigmaClient.select_partition, "__wrapped__", Mock()) as select, \
             patch.object(client, "_extract_zones_url", return_value="zones.html"), \
             patch.object(client.session, "get", side_effect=[incomplete, complete]), \
             patch.object(client, "logout"), \
             patch("sigma_power_test_package.http_power.time.sleep") as sleep:
            self.assertEqual(client.read_power()["battery_volt"], 13.8)
            login.assert_called_once()
            pin.assert_called_once()
            self.assertEqual(select.call_count, 2)
            sleep.assert_called_once_with(1.0)
