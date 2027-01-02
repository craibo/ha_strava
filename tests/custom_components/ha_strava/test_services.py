"""Test that the ha_strava actions exist whatever state the config entry is in."""

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.ha_strava import async_setup
from custom_components.ha_strava.const import (
    DOMAIN,
    SERVICE_GET_ACTIVITY_ROUTE,
    SERVICE_UPDATE_ACTIVITY,
)


@pytest.mark.parametrize(
    "service", [SERVICE_UPDATE_ACTIVITY, SERVICE_GET_ACTIVITY_ROUTE]
)
async def test_actions_registered_before_any_entry_loads(hass, service):
    """The actions exist as soon as the component is set up."""
    assert await async_setup(hass, {}) is True
    assert hass.services.has_service(DOMAIN, service)


@pytest.mark.parametrize(
    ("service", "returns"),
    [(SERVICE_UPDATE_ACTIVITY, False), (SERVICE_GET_ACTIVITY_ROUTE, True)],
)
@pytest.mark.parametrize("data", [None, {}])
async def test_actions_explain_when_no_entry_is_loaded(hass, service, returns, data):
    """Calling an action while Strava starts or reloads gives a clear error."""
    await async_setup(hass, {})
    if data is not None:
        hass.data[DOMAIN] = data
    with pytest.raises(ServiceValidationError, match="not loaded"):
        await hass.services.async_call(
            DOMAIN,
            service,
            {"activity_id": "1"},
            blocking=True,
            return_response=returns,
        )
