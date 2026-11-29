"""Read power via the existing web protocol, independently of native TCP."""
import math
import re
import time
import logging

from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

from .sigma_client import SigmaClient

POWER_INTERVAL = 60
POWER_STALE_LIMIT = 300
HTTP_SETTLE = 1.0
POWER_READ_ATTEMPTS = 3
_LOGGER = logging.getLogger(__name__)


class PowerReadError(ValueError):
    def __init__(self, phase, cause_type):
        self.phase = phase
        self.cause_type = cause_type
        super().__init__(f"{phase}: {cause_type}")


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

    def logout(self):
        # The legacy helper silently swallows logout errors. Report only safe metadata.
        try:
            response = self.session.get(f"{self.base_url}/logout.html", timeout=5)
            response.raise_for_status()
        except Exception as exc:
            _LOGGER.warning("Sigma HTTP power logout failed: reason=%s", type(exc).__name__)
        finally:
            self._session_authenticated = False

    def read_power(self):
        # Bypass the legacy retry decorators for credential submissions.
        # Each cycle makes at most one login and one keypad PIN submission.
        phase = "login"
        try:
            SigmaClient._submit_login.__wrapped__(self)
            phase = "pin"
            SigmaClient._submit_pin.__wrapped__(self)
            self._session_authenticated = True
            result = {"battery_volt": None, "ac_power": None}
            for attempt in range(POWER_READ_ATTEMPTS):
                phase = "partition"
                soup = SigmaClient.select_partition.__wrapped__(self, "1")
                url = self._extract_zones_url(soup)
                phase = "zones"
                response = self.session.get(
                    f"{self.base_url}/{url}",
                    headers={"Referer": f"{self.base_url}/part.cgi"},
                    timeout=5,
                )
                response.raise_for_status()
                phase = "parse"
                parsed = parse_power(BeautifulSoup(response.text, "html.parser").get_text("\n", strip=True))
                result.update({key: value for key, value in parsed.items() if value is not None})
                if all(value is not None for value in result.values()):
                    break
                if attempt + 1 < POWER_READ_ATTEMPTS:
                    time.sleep(HTTP_SETTLE)
            if all(value is None for value in result.values()):
                raise PowerReadError("parse", "Power readings missing from web response")
            if self.panel_info:
                result["panel_info"] = dict(self.panel_info)
            return result
        except PowerReadError:
            raise
        except Exception as exc:
            raise PowerReadError(phase, type(exc).__name__) from None
        finally:
            try:
                if self._session_authenticated or phase != "login":
                    self.logout()
            finally:
                self.session.close()
