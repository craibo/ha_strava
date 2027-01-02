"""Tests for certificate checking on the webhook subscription calls."""

import ssl
from typing import Any
from unittest.mock import patch

import aiohttp
from homeassistant.const import CONF_CLIENT_ID, CONF_CLIENT_SECRET
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ha_strava import renew_webhook_subscription
from custom_components.ha_strava.const import (
    CONF_WEBHOOK_ID,
    DOMAIN,
    WEBHOOK_SUBSCRIPTION_URL,
)
from tests.aiohttp_mock import aiohttp_mock

HA_URL = "https://example.com"


async def test_webhook_subscription_verifies_certificates(hass: HomeAssistant) -> None:
    """Every request, including those carrying the client secret, checks the certificate."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="12345",
        data={
            CONF_CLIENT_ID: "77357",
            CONF_CLIENT_SECRET: "secret",
            CONF_WEBHOOK_ID: 999,
        },
    )
    entry.add_to_hass(hass)
    requests: list[tuple[str, ssl.VerifyMode]] = []
    query = "client_id=77357&client_secret=secret"

    with aiohttp_mock() as mock:
        mock.get(f"{HA_URL}/api/strava/webhook")
        mock.get(
            f"{WEBHOOK_SUBSCRIPTION_URL}?{query}",
            payload=[{"id": 999, "callback_url": "https://old.invalid"}],
        )
        mock.delete(f"{WEBHOOK_SUBSCRIPTION_URL}/999?{query}")
        mock.post(WEBHOOK_SUBSCRIPTION_URL, payload={"id": 456})

        async def _record(
            session: aiohttp.ClientSession, method: str, url: str, **kwargs: Any
        ) -> Any:
            requests.append(
                (method, session.connector._ssl.verify_mode)
            )  # pylint: disable=protected-access
            return await mock._handle(
                method, url, **kwargs
            )  # pylint: disable=protected-access

        with patch.object(aiohttp.ClientSession, "_request", _record), patch(
            "custom_components.ha_strava.get_url", return_value=HA_URL
        ):
            await renew_webhook_subscription(hass, entry)

    assert requests == [
        (method, ssl.CERT_REQUIRED) for method in ("GET", "GET", "DELETE", "POST")
    ]
