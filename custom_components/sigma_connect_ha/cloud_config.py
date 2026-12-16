"""Cloud config-entry validation, independent of HA's flow objects."""
import hashlib

import aiohttp

from .cloud_client import CloudClient, AuthError
from .cloud_discovery import discover_topology


def account_unique_id(email):
    # Not a credential, and does not expose the email in registry IDs.
    return "cloud:" + hashlib.sha256(email.strip().casefold().encode()).hexdigest()


async def async_discover_account(email, password):
    """Validate login and read configured topology without opening a socket."""
    client = CloudClient(email.strip(), password)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20),
                                         trust_env=False) as session:
            login = await client._request(session, "POST", "/user/login/",
                                          {"email": email.strip(), "password": password, "e": "1"})
            token = login.get("token")
            if not isinstance(token, str) or not token:
                raise AuthError("Login rejected")
            client._token = token
            client.state.replace(await client._snapshot(session))
        return discover_topology(client.state)
    finally:
        client._token = None


def panel_choices(topology, excluded=()):
    """Return registered panel options, with stable serial keys."""
    return {p.serial: f"{p.name} ({len(p.partitions)} partition(s), {p.zone_count} zones)"
            for p in topology if p.registration == "registered" and p.partitions
            and p.serial not in excluded}


def validate_selection(selected, choices):
    if (not isinstance(selected, list) or not selected
            or any(not isinstance(s, str) or s not in choices for s in selected)
            or len(selected) != len(set(selected))):
        raise ValueError("Invalid panel selection")
    return selected
