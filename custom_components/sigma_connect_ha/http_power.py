"""Read power via the existing web protocol, independently of native TCP."""
import math
import re

from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

from .sigma_client import SigmaClient

POWER_INTERVAL = 60


def read_http_power(base_url, username, password, pin):
    client = HttpPowerClient(base_url, username, password, pin, None, send_analytics=False)
    return client.read_power()


def parse_power(text):
    battery = re.search(r"Μπαταρία:\s*([0-9]+(?:[.,][0-9]+)?)\s*Volt", text, re.I)
    ac = re.search(r"Παροχή\s*230V:\s*(ΝΑΙ|NAI|ΟΧΙ|OXI|Yes|No)\b", text, re.I)
    voltage = float(battery.group(1).replace(",", ".")) if battery else None
    return {
        "battery_volt": voltage if voltage is not None and math.isfinite(voltage) else None,
        "ac_power": ac.group(1).upper() in ("ΝΑΙ", "NAI", "YES") if ac else None,
    }


class HttpPowerClient(SigmaClient):
    """Use short-lived sessions, with no automatic authentication retries."""

    def _create_session(self):
        session = super()._create_session()
        session.mount("http://", HTTPAdapter(max_retries=0))
        session.mount("https://", HTTPAdapter(max_retries=0))
        return session

    def _get_soup(self, path):
        response = self.session.get(f"{self.base_url}/{path.lstrip('/')}", timeout=5)
        response.raise_for_status()
        return BeautifulSoup(response.text, "html.parser")

    def read_power(self):
        # Bypass the legacy retry decorators for credential submissions.
        # Each cycle makes at most one login and one keypad PIN submission.
        try:
            SigmaClient._submit_login.__wrapped__(self)
            SigmaClient._submit_pin.__wrapped__(self)
            self._session_authenticated = True
            soup = SigmaClient.select_partition.__wrapped__(self, "1")
            url = self._extract_zones_url(soup)
            response = self.session.get(
                f"{self.base_url}/{url}",
                headers={"Referer": f"{self.base_url}/part.cgi"},
                timeout=5,
            )
            response.raise_for_status()
            result = parse_power(BeautifulSoup(response.text, "html.parser").get_text("\n", strip=True))
            if all(value is None for value in result.values()):
                raise ValueError("Power readings missing from web response")
            if self.panel_info:
                result["panel_info"] = dict(self.panel_info)
            return result
        finally:
            if self._session_authenticated:
                self.logout()
            self.session.close()
