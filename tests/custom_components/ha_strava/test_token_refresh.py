"""Test that a token refresh does not reload the entry."""

import asyncio
import re
from collections.abc import AsyncGenerator
from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from aiohttp import ClientError
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    EVENT_STATE_CHANGED,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import OAuth2TokenRequestReauthError
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.ha_strava.config_flow import OAuth2FlowHandler
from custom_components.ha_strava.const import (
    CONF_ACTIVITY_TYPES_TO_TRACK,
    CONF_ATTR_SPORT_TYPE,
    CONF_GEAR_ENABLED,
    CONF_NUM_RECENT_ACTIVITIES,
    CONF_UPDATE_RETRY_BASE_SECONDS,
    CONF_UPDATE_RETRY_MAX_ATTEMPTS,
    DOMAIN,
    OAUTH2_TOKEN,
    WEBHOOK_SUBSCRIPTION_URL,
)
from tests.aiohttp_mock import aiohttp_mock

API = "https://www.strava.com/api/v3"
CALLBACK_URL = "https://ha.example.com/api/strava/webhook"
RUN = {
    "id": 1,
    "name": "Morning Run",
    "type": "Run",
    "sport_type": "Run",
    "distance": 5000,
    "moving_time": 1500,
    "elapsed_time": 1600,
    "total_elevation_gain": 20,
    "start_date": "2026-12-16T06:00:00Z",
    "start_date_local": "2026-12-16T07:00:00Z",
    "athlete": {"id": 12345},
}


@pytest.fixture(name="strava")
def strava_fixture():
    """Mock the Strava API. Tests can change its activities and athlete."""
    with (
        aiohttp_mock() as mock,
        patch("homeassistant.helpers.frame.report_usage"),
        # The camera platform needs a library that the test requirements lack
        patch("custom_components.ha_strava.PLATFORMS", ["sensor", "button"]),
    ):
        mock.activities = [RUN]
        mock.athlete = {
            "bikes": [],
            "shoes": [{"id": "g1", "name": "Old Shoes", "distance": 1000}],
        }
        mock.get(CALLBACK_URL, repeat=True)
        mock.get(
            re.compile(re.escape(WEBHOOK_SUBSCRIPTION_URL)),
            payload=[{"id": 99, "callback_url": CALLBACK_URL}],
            repeat=True,
        )
        mock.delete(re.compile(re.escape(WEBHOOK_SUBSCRIPTION_URL)), repeat=True)
        mock.get(
            re.compile(rf"{API}/athlete/activities.*page=([2-9]|\d\d)\b"),
            payload=[],
            repeat=True,
        )
        mock.get(
            re.compile(rf"{API}/athlete/activities"),
            payload=mock.activities,
            repeat=True,
        )
        # No details, so the sensors use the activity list
        mock.get(re.compile(rf"{API}/activities/"), status=404, repeat=True)
        mock.get(f"{API}/athletes/12345/stats", payload={}, repeat=True)
        mock.get(f"{API}/athlete", payload=mock.athlete, repeat=True)
        mock.get(re.compile(rf"{API}/gear/"), payload={}, repeat=True)
        mock.post(
            OAUTH2_TOKEN,
            payload={
                "access_token": "new_access_token",
                "refresh_token": "new_refresh_token",
                "expires_in": 21600,
                "token_type": "Bearer",
            },
            repeat=True,
        )
        yield mock


@pytest.fixture(name="entry")
async def entry_fixture(
    hass: HomeAssistant, enable_custom_integrations, strava, freezer
) -> AsyncGenerator[MockConfigEntry]:
    """Set up an entry whose token expires in one hour."""
    freezer.move_to("2026-12-16T12:00:00Z")
    hass.config.external_url = "https://ha.example.com"
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="12345",
        title="Strava: Test User",
        data={
            CONF_CLIENT_ID: "test_client_id",
            CONF_CLIENT_SECRET: "test_client_secret",
            "token": {
                "access_token": "old_access_token",
                "refresh_token": "old_refresh_token",
                "expires_at": 1797426000,  # 2026-12-16T13:00:00Z
                "token_type": "Bearer",
            },
        },
        options={
            CONF_ACTIVITY_TYPES_TO_TRACK: ["Run", "Ride"],
            CONF_NUM_RECENT_ACTIVITIES: 1,
            CONF_GEAR_ENABLED: True,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["token"]["access_token"] == "old_access_token"
    yield entry
    if entry.state is ConfigEntryState.LOADED:
        await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def _has_sensor(hass: HomeAssistant, state: str) -> bool:
    """Return if any sensor has the given state."""
    return any(s.state == state for s in hass.states.async_all("sensor"))


async def _refresh_with_expired_token(hass: HomeAssistant, entry, freezer) -> None:
    """Refresh the data after the token has expired."""
    freezer.tick(timedelta(hours=2))
    await hass.data[DOMAIN][entry.entry_id].async_refresh()
    await hass.async_block_till_done()
    assert entry.data["token"]["access_token"] == "new_access_token"


async def test_token_refresh_does_not_reload(
    hass: HomeAssistant, strava, entry, freezer
) -> None:
    """Storing a new token keeps the entities available and the webhook in place."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert _has_sensor(hass, "Morning Run")
    events = async_capture_events(hass, EVENT_STATE_CHANGED)

    await _refresh_with_expired_token(hass, entry, freezer)

    assert hass.data[DOMAIN][entry.entry_id] is coordinator
    assert coordinator.last_update_success
    assert not [
        event.data["entity_id"]
        for event in events
        if event.data["new_state"] is None
        or event.data["new_state"].state == STATE_UNAVAILABLE
    ]
    assert not [url for method, url in strava.requests if method == "DELETE"]


async def test_changes_by_the_user_still_reload(
    hass: HomeAssistant, entry, freezer
) -> None:
    """New options or a new title reload the entry, also after a token refresh."""
    await _refresh_with_expired_token(hass, entry, freezer)

    coordinator = hass.data[DOMAIN][entry.entry_id]
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_NUM_RECENT_ACTIVITIES: 2}
    )
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][entry.entry_id] is not coordinator

    coordinator = hass.data[DOMAIN][entry.entry_id]
    hass.config_entries.async_update_entry(entry, title="Strava: New Name")
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][entry.entry_id] is not coordinator


async def test_reauth_reloads_once(hass: HomeAssistant, entry) -> None:
    """Signing in again changes the token too, but the flow reloads the entry itself."""
    flow = OAuth2FlowHandler()
    flow.hass = hass
    flow.handler = DOMAIN
    flow.context = {"source": SOURCE_REAUTH, "entry_id": entry.entry_id}

    with patch.object(
        hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload
    ) as mock_reload:
        flow.async_update_reload_and_abort(
            entry,
            data={**entry.data, "token": {**entry.data["token"], "access_token": "x"}},
        )
        await hass.async_block_till_done()

    mock_reload.assert_called_once_with(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED


async def test_new_gear_and_sport_are_added_on_refresh(
    hass: HomeAssistant, strava, entry, caplog
) -> None:
    """New gear gets its sensors and a new sport its button, both only once."""

    def count(domain: str, text: str) -> int:
        return len([s for s in hass.states.async_all(domain) if text in s.entity_id])

    assert count("sensor", "shoes") == 2
    assert count("button", "ride") == 0

    new_shoes = {"id": "g2", "name": "New Shoes", "distance": 10}
    strava.athlete["shoes"].append(new_shoes)
    strava.activities.append({**RUN, "id": 2, "type": "Ride", "sport_type": "Ride"})
    for _ in range(2):
        await hass.data[DOMAIN][entry.entry_id].async_refresh()
        await hass.async_block_till_done()
        assert count("sensor", "shoes") == 4
        assert count("button", "ride") == 1
    assert "does not generate unique IDs" not in caplog.text

    # Editing an activity can bring in a type that is not tracked
    coordinator = hass.data[DOMAIN][entry.entry_id]
    buttons = len(hass.states.async_all("button"))
    first, *others = coordinator.data["activities"]
    coordinator.async_set_updated_data(
        {
            **coordinator.data,
            "activities": [{**first, CONF_ATTR_SPORT_TYPE: "Walk"}, *others],
        }
    )
    await hass.async_block_till_done()
    assert len(hass.states.async_all("button")) == buttons


async def test_failed_refresh_is_retried(
    hass: HomeAssistant, strava, entry, freezer
) -> None:
    """A refresh that fails is repeated without waiting for the next webhook."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    strava.activities[0] = {**RUN, "name": "Evening Run"}
    with patch.object(
        coordinator, "_fetch_summary_stats", side_effect=ClientError("offline")
    ):
        await _refresh_with_expired_token(hass, entry, freezer)
    assert not coordinator.last_update_success
    assert _has_sensor(hass, "Morning Run")

    freezer.tick(timedelta(seconds=CONF_UPDATE_RETRY_BASE_SECONDS + 1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][entry.entry_id] is coordinator
    assert coordinator.last_update_success
    assert _has_sensor(hass, "Evening Run")


async def _advance(hass: HomeAssistant, freezer, seconds: float) -> None:
    """Move the clock forward and run the timers that are due."""
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_retries_back_off_and_stop_after_the_limit(
    hass: HomeAssistant, entry, freezer
) -> None:
    """Each retry waits twice as long, and there are at most ten of them."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert CONF_UPDATE_RETRY_MAX_ATTEMPTS == 10
    with patch.object(
        coordinator, "_fetch_summary_stats", side_effect=ClientError("offline")
    ) as fetch:
        await coordinator.async_refresh()
        for attempt in range(CONF_UPDATE_RETRY_MAX_ATTEMPTS):
            delay = CONF_UPDATE_RETRY_BASE_SECONDS * 2**attempt
            await _advance(hass, freezer, delay - 2)
            assert fetch.call_count == attempt + 1
            await _advance(hass, freezer, 3)
            assert fetch.call_count == attempt + 2

        calls = fetch.call_count
        await _advance(hass, freezer, timedelta(days=2).total_seconds())
        assert fetch.call_count == calls

        # The weekly reset still runs after the retries are used up
        await _advance(hass, freezer, timedelta(days=7).total_seconds())
        assert fetch.call_count == calls + 1


async def test_success_starts_the_backoff_again(
    hass: HomeAssistant, entry, freezer
) -> None:
    """After a good update the next failure is retried after the shortest delay."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    with patch.object(
        coordinator, "_fetch_summary_stats", side_effect=ClientError("offline")
    ):
        await coordinator.async_refresh()
        await _advance(hass, freezer, CONF_UPDATE_RETRY_BASE_SECONDS + 1)
    await coordinator.async_refresh()
    assert coordinator.last_update_success

    with patch.object(
        coordinator, "_fetch_summary_stats", side_effect=ClientError("offline")
    ) as fetch:
        await coordinator.async_refresh()
        await _advance(hass, freezer, CONF_UPDATE_RETRY_BASE_SECONDS + 1)
        assert fetch.call_count == 2


async def test_failure_while_a_retry_waits_does_not_postpone_it(
    hass: HomeAssistant, entry, freezer
) -> None:
    """A webhook that also fails neither uses up a retry nor restarts the wait."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    with patch.object(
        coordinator, "_fetch_summary_stats", side_effect=ClientError("offline")
    ) as fetch:
        await coordinator.async_refresh()
        freezer.tick(timedelta(seconds=CONF_UPDATE_RETRY_BASE_SECONDS - 10))
        await coordinator.async_refresh()
        await _advance(hass, freezer, 11)
        assert fetch.call_count == 3


async def test_rejected_refresh_token_is_not_retried(
    hass: HomeAssistant, entry
) -> None:
    """Only signing in again helps, so no retry is scheduled."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    error = OAuth2TokenRequestReauthError(
        domain=DOMAIN, request_info=Mock(), history=(), status=400
    )
    with patch.object(
        coordinator.oauth_session, "async_ensure_token_valid", side_effect=error
    ):
        await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert coordinator._retry_unsub is None  # pylint: disable=protected-access


async def test_update_that_ends_after_unload_sets_no_timer(
    hass: HomeAssistant, entry
) -> None:
    """A late failure does not schedule a retry for an unloaded entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id]

    async def _unload_and_fail(*_args) -> None:
        await hass.config_entries.async_unload(entry.entry_id)
        raise ClientError("offline")

    with patch.object(
        coordinator, "_fetch_summary_stats", side_effect=_unload_and_fail
    ):
        await coordinator.async_refresh()
    assert coordinator._week_rollover_unsub is None  # pylint: disable=protected-access
    assert coordinator._retry_unsub is None  # pylint: disable=protected-access


async def test_update_that_ends_during_unload_adds_no_entities(
    hass: HomeAssistant, strava, entry
) -> None:
    """New gear and a new sport are left to the next setup."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    strava.athlete["shoes"].append({"id": "g2", "name": "New Shoes", "distance": 10})
    strava.activities.append({**RUN, "id": 2, "type": "Ride", "sport_type": "Ride"})
    unload_platforms = hass.config_entries.async_unload_platforms

    async def _unload_then_update(*args) -> bool:
        result = await unload_platforms(*args)
        await coordinator.async_refresh()
        await asyncio.sleep(0)
        return result

    with patch.object(
        hass.config_entries, "async_unload_platforms", side_effect=_unload_then_update
    ):
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    assert coordinator.data["gear"][-1]["id"] == "g2"
    assert {
        state.state
        for state in hass.states.async_all(["sensor", "button"])
        if "new_shoes" in state.entity_id or "ride" in state.entity_id
    } <= {STATE_UNAVAILABLE}
